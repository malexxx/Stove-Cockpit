"""Exécution transactionnelle d'écritures unitaires/batch sur registres et RAZ lot de granulés."""
import asyncio
from datetime import datetime
import time
from typing import Any

from fastapi import HTTPException

from analytics import BATCH_MIN_EVAL_MINUTES, get_pellet_batch_state, save_pellet_batch_state
from clients import agua_client, local_gateway_client
from database import db_log, get_active_mode, get_db, get_registers_dict, get_settings_dict
from telemetry.collector import (
    _dispatch_post_telemetry_effects,
    _read_and_store_telemetry_unlocked,
    collect_telemetry_cycle,
)
from telemetry.hub import _stove_io_lock


def _build_single_normalized_cmd(
    cmd: dict[str, Any],
    regs: dict[str, Any],
    comm_mode: str,
) -> tuple[dict[str, Any], tuple[int, float, str | None] | None]:
    rk = str(cmd.get("reg_key") or "").strip()
    if not rk:
        raise HTTPException(status_code=400, detail="Paramètre reg_key requis pour chaque commande")
    try:
        val = float(cmd.get("value", 0))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Valeur numérique invalide pour {rk}") from exc

    custom_offset = cmd.get("offset")
    if rk == "status_code" and val in (6, 9):
        val = 85.0 if val == 6 else 170.0

    in_catalog = rk in regs
    if in_catalog:
        meta = regs[rk]
        offset = int(meta["offset"])
        label = meta["label"]
        old_val = float(meta["current_val"])
        if val < meta["min_val"] or val > meta["max_val"]:
            raise HTTPException(
                status_code=400,
                detail=f"Valeur hors limites pour {rk} [{meta['min_val']} .. {meta['max_val']}]",
            )
    else:
        try:
            offset = int(custom_offset or 0)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="Offset invalide") from exc
        label = f"Offset Brut #{offset}"
        old_val = 0.0

    is_trim = offset in (70, 71) or rk in ("trim_pellet_pct", "trim_exhaust_pct")
    has_cloud_meta = comm_mode == "agua_cloud" and agua_client._find_register_meta(offset, rk)[1]
    is_standby = (offset in (33130, 33148) or rk == "standby_set") and not has_cloud_meta
    is_comfort_setting = rk in ("comfortclima_time_set", "comfortclima_restart_set")
    is_comfort_unavail = is_comfort_setting and comm_mode == "agua_cloud" and not has_cloud_meta
    is_eeprom = offset >= 32768 or offset in (70, 71)
    unchanged_skip = bool(in_catalog and is_eeprom and abs(val - old_val) < 1e-6)

    entry = {
        "reg_key": rk,
        "offset": offset,
        "label": label,
        "old_val": old_val,
        "new_val": val,
        "in_catalog": in_catalog,
        "is_trim": is_trim,
        "is_standby": is_standby,
        "is_comfort_setting_unavailable": is_comfort_unavail,
        "unchanged_skip": unchanged_skip,
    }
    skip_cloud = comm_mode == "agua_cloud" and (is_trim or is_standby or is_comfort_unavail)
    cloud_item = None if (unchanged_skip or skip_cloud) else (offset, val, rk)
    return entry, cloud_item


def _normalize_batch_commands(
    commands: list[dict[str, Any]],
    regs: dict[str, Any],
    comm_mode: str,
) -> tuple[list[dict[str, Any]], list[tuple[int, float, str | None]]]:
    """Valide les bornes min/max, applique read-before-write EEPROM et prépare les écritures."""
    normalized_cmds: list[dict[str, Any]] = []
    cloud_items_spec: list[tuple[int, float, str | None]] = []
    for cmd in commands:
        entry, cloud_item = _build_single_normalized_cmd(cmd, regs, comm_mode)
        normalized_cmds.append(entry)
        if cloud_item is not None:
            cloud_items_spec.append(cloud_item)
    return normalized_cmds, cloud_items_spec


async def _dispatch_batch_to_transport(
    comm_mode: str,
    settings: dict[str, str],
    normalized_cmds: list[dict[str, Any]],
    cloud_items_spec: list[tuple[int, float, str | None]],
) -> str:
    """Transmet la transaction d'écriture sans retry automatique EEPROM."""
    if all(c.get("unchanged_skip") for c in normalized_cmds):
        return "Ignoré (read-before-write : valeur EEPROM déjà identique)"

    if comm_mode == "agua_cloud":
        if not cloud_items_spec:
            return "Mémorisé localement (à valider sur radiocommande: MENU ▸ PROG. UTILISATEUR ▸ MÉLANGE G/A ou COMFORT CLIMA)"
        if not settings.get("agua_email") or not settings.get("agua_password"):
            db_log(
                "WARNING",
                "WRITE_CMD",
                f"Identifiants Agua IOT absents : écriture locale appliquée ({len(normalized_cmds)} reg.).",
                comm_mode,
            )
            return "Appliqué en base locale (identifiants Cloud absents)"
        try:
            w_res = await agua_client.write_registers_batch(settings, cloud_items_spec)
            return f"Écriture Agua IOT via {w_res.get('endpoint', '/deviceRequestWriting')}"
        except Exception as e:
            first = normalized_cmds[0]
            db_log(
                "ERROR",
                "WRITE_CMD",
                f"Échec écriture Cloud {first['label']} (#{first['offset']}) : {str(e)}",
                comm_mode,
            )
            raise HTTPException(status_code=502, detail=f"Erreur Cloud Agua IOT : {str(e)}") from e

    active_cmds = [c for c in normalized_cmds if not c.get("unchanged_skip")]
    if comm_mode == "local_gateway" and active_cmds:
        gw_url = settings.get("local_gateway_url", "http://192.168.1.150")
        try:
            await local_gateway_client.write_registers(gw_url, active_cmds)
        except Exception as e:
            db_log("ERROR", "WRITE_CMD", f"Échec écriture UART : {str(e)}", comm_mode)
            raise HTTPException(status_code=502, detail=f"Erreur passerelle UART : {str(e)}") from e

    return f"Écriture {comm_mode}"


def count_eeprom_writes_today(conn: Any) -> int:
    """Compte les écritures EEPROM réelles effectuées aujourd'hui dans command_audit."""
    today_prefix = datetime.now().strftime("%Y-%m-%d") + "%"
    row = conn.execute(
        """
        SELECT COUNT(*) FROM command_audit
        WHERE status = 'SUCCESS'
          AND timestamp LIKE ?
          AND (offset >= 32768 OR offset IN (70, 71))
        """,
        (today_prefix,),
    ).fetchone()
    return int(row[0]) if row else 0


def _resolve_command_audit_meta(
    comm_mode: str,
    cmd: dict[str, Any],
    details_str: str,
) -> tuple[str, str]:
    """Détermine le statut et le texte d'audit d'une commande normalisée."""
    if cmd.get("unchanged_skip"):
        return "SKIPPED_IDENTICAL", "Ignoré (read-before-write : valeur EEPROM identique)"
    if comm_mode == "agua_cloud":
        if cmd.get("is_trim"):
            return "SUCCESS", "Mémorisé localement (à valider sur radiocommande: MENU ▸ PROG. UTILISATEUR ▸ MÉLANGE G/A)"
        if cmd.get("is_standby"):
            return "SUCCESS", "Mémorisé localement (à régler sur radiocommande: MENU ▸ UTILISATEUR ▸ COMFORT CLIMA)"
        if cmd.get("is_comfort_setting_unavailable"):
            return "SUCCESS", "Mémorisé localement : ce registre Comfort Clima n'est pas exposé par la cartographie Agua IOT."
    return "SUCCESS", details_str


def _log_single_command(comm_mode: str, c: dict[str, Any], details_str: str) -> None:
    """Émet une entrée de journalisation métier pour une commande exécutée."""
    if comm_mode == "agua_cloud" and c.get("is_trim"):
        msg = (
            f"{c['label']} [Offset {c['offset']}] : mémorisé à {c['new_val']:+g}%. "
            "Validez sur votre radiocommande physique (MENU ▸ PROGRAMMATION UTILISATEUR ▸ MÉLANGE G/A) "
            "car les offsets 70/71 ne figurent pas dans la table Cloud Agua IOT."
        )
        db_log("COMMAND", "PILOTAGE", msg, comm_mode)
    elif comm_mode == "agua_cloud" and c.get("is_standby"):
        msg = (
            f"{c['label']} [Offset {c['offset']}] : consigne mémorisée à {c['new_val']}. "
            "La fonction Comfort Clima est régie en local par la radiocommande Nobis "
            "(MENU ▸ UTILISATEUR ▸ COMFORT CLIMA) et n'est pas modifiable à distance via l'API Cloud Agua IOT."
        )
        db_log("COMMAND", "PILOTAGE", msg, comm_mode)
    elif comm_mode == "agua_cloud" and c.get("is_comfort_setting_unavailable"):
        db_log(
            "WARNING",
            "PILOTAGE",
            f"{c['label']} [Offset {c['offset']}] mémorisé localement : ce registre Comfort Clima n'est pas exposé par la cartographie Agua IOT.",
            comm_mode,
        )
    else:
        db_log("COMMAND", "PILOTAGE", f"{c['label']} [Offset {c['offset']}] : {c['old_val']} -> {c['new_val']} ({details_str})", comm_mode)


def _persist_and_log_batch(
    comm_mode: str,
    normalized_cmds: list[dict[str, Any]],
    details_str: str,
) -> None:
    """Met à jour registers_catalog, journalise command_audit et écrit les logs métier."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db(comm_mode)
    try:
        for c in normalized_cmds:
            if c["in_catalog"]:
                conn.execute(
                    "UPDATE registers_catalog SET current_val = ?, updated_at = ? WHERE reg_key = ?",
                    (c["new_val"], now_str, c["reg_key"]),
                )
            audit_status, c_details = _resolve_command_audit_meta(comm_mode, c, details_str)
            conn.execute(
                """
                INSERT INTO command_audit (timestamp, reg_key, offset, label, old_value, new_value, comm_mode, status, details)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now_str, c["reg_key"], c["offset"], c["label"], c["old_val"], c["new_val"], comm_mode, audit_status, c_details),
            )
        conn.commit()
    finally:
        conn.close()

    for c in normalized_cmds:
        _log_single_command(comm_mode, c, details_str)


async def execute_registers_batch_write(
    commands: list[dict[str, Any]],
    skip_poll: bool = True,
) -> dict[str, Any]:
    """
    Exécute une transaction groupée (batch) d'écritures de registres :
    - Validation des bornes min/max.
    - Dispatch vers le client approprié (Agua Cloud RWMSmaster, Passerelle locale UART ou Simulation).
    - Traçabilité dans command_audit.
    """
    if not commands:
        raise HTTPException(status_code=400, detail="Liste de commandes vide")

    try:
        await asyncio.wait_for(_stove_io_lock.acquire(), timeout=5.0)
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="Le bus de communication poêle est actuellement occupé. Veuillez réessayer.",
        ) from exc
    post_dispatch: tuple[str, dict[str, str], dict[str, Any], dict[int, float]] | None = None
    try:
        settings = get_settings_dict()
        comm_mode = get_active_mode()
        regs = get_registers_dict(comm_mode)

        normalized_cmds, cloud_items_spec = _normalize_batch_commands(commands, regs, comm_mode)
        details_str = await _dispatch_batch_to_transport(comm_mode, settings, normalized_cmds, cloud_items_spec)
        _persist_and_log_batch(comm_mode, normalized_cmds, details_str)

        latest: dict[str, Any] = {}
        if not skip_poll:
            post_dispatch = await _read_and_store_telemetry_unlocked(force_mode=comm_mode)
            latest = post_dispatch[2]

        first = normalized_cmds[0]
        result = {
            "status": "ok",
            "count": len(normalized_cmds),
            "skipped_unchanged": sum(1 for c in normalized_cmds if c.get("unchanged_skip")),
            "reg_key": first["reg_key"],
            "old_value": first["old_val"],
            "new_value": first["new_val"],
            "latest": latest,
        }
    finally:
        _stove_io_lock.release()

    if post_dispatch is not None:
        await _dispatch_post_telemetry_effects(*post_dispatch)
    return result


async def execute_register_write(
    reg_key: str,
    new_value: float,
    custom_offset: int | None = None,
    skip_poll: bool = True,
) -> dict[str, Any]:
    """Écriture unitaire d'un registre en déléguant à la transaction batch unifiée."""
    return await execute_registers_batch_write(
        [{"reg_key": reg_key, "value": new_value, "offset": custom_offset}],
        skip_poll=skip_poll,
    )


async def reset_pellet_batch_calibration(pellet_brand: str = "Nouveau Lot Certifié A1") -> dict[str, Any]:
    """Réinitialise l'évaluation algorithmique Mélange P/A et remet les tarages à 0%."""
    active_mode = get_active_mode()
    now_ts = int(time.time())
    now_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    clean_brand = (pellet_brand or "Nouveau Lot Certifié A1").strip()[:60]

    prev_state = get_pellet_batch_state()
    new_state = {
        "raz_epoch": now_ts,
        "raz_timestamp": now_str,
        "pellet_brand": clean_brand,
        "baseline_rpm_per_pa": None,
        "last_applied_epoch": now_ts,
        "batch_id": int(prev_state.get("batch_id") or 1) + 1,
        "k_intrinsic": float(prev_state.get("k_intrinsic", 1.0)),
        "anchor_active": bool(prev_state.get("anchor_active", False)),
        "bags_added_kg_since_anchor": float(prev_state.get("bags_added_kg_since_anchor") or 0.0),
        "imq_trim_kg_since_anchor": float(prev_state.get("imq_trim_kg_since_anchor") or 0.0),
        "batch_changed_since_anchor": True,
        "last_anchor_epoch": int(prev_state.get("last_anchor_epoch") or 0),
    }
    save_pellet_batch_state(new_state)

    await execute_registers_batch_write(
        [
            {"reg_key": "trim_pellet_pct", "value": 0.0, "offset": 70},
            {"reg_key": "trim_exhaust_pct", "value": 0.0, "offset": 71},
        ],
        skip_poll=True,
    )

    db_log(
        "COMMAND",
        "PELLET_RAZ",
        f"RAZ Algorithme Mélange P/A exécuté pour le lot « {clean_brand} » : tarages remis à 0% et fenêtre de {int(BATCH_MIN_EVAL_MINUTES)} min réinitialisée.",
        active_mode,
    )
    latest = await collect_telemetry_cycle(active_mode)
    return {
        "status": "ok",
        "pellet_batch_state": new_state,
        "latest": latest,
    }
