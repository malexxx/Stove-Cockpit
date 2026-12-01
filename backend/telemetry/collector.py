"""Orchestrateur du cycle d'acquisition télémétrique, persistance SQLite, SSE, Matter et calibration."""
import asyncio
from datetime import datetime
import logging
import os
from typing import Any

from analytics import (
    enrich_telemetry_record,
    get_cached_forecast_model,
    get_cached_health_summary,
    get_cached_thermal_summary,
    get_pellet_batch_state,
    save_pellet_batch_state,
    update_open_window_from_conn,
    update_realtime_health_from_conn,
)
from clients import agua_client, local_gateway_client, mqtt_bridge, notification_service, weather_service
from config import APP_VERSION, DOCKER_VERSION, MODE_DB_PATHS, TELEMETRY_COLUMNS
from database import (
    db_log,
    get_active_mode,
    get_db,
    get_latest_telemetry,
    get_public_settings_dict,
    get_registers_dict,
    get_settings_dict,
    rollup_telemetry_15m,
)
from matter_service import matter_manager
from src.calibration.nobis_calibration import update_gravimetric_k_intrinsic
from telemetry.decoder import build_offline_record, decode_hardware_buffer
from telemetry.hub import _stove_io_lock, broadcast_sse_event, get_comm_status
from telemetry.simulator import simulate_telemetry_step

logger = logging.getLogger("nobis.telemetry")


def _format_exc_detail(exc: Exception) -> str:
    """Retourne un libellé d'exception non vide (évite les logs sans détail sur TimeoutError/ReadTimeout)."""
    msg = str(exc).strip()
    exc_name = type(exc).__name__
    if msg:
        return f"{exc_name}: {msg}"
    if isinstance(exc, TimeoutError) or "timeout" in exc_name.lower():
        return f"{exc_name} (délai d'attente dépassé)"
    return exc_name


async def _dispatch_post_telemetry_effects(
    comm_mode: str,
    settings: dict[str, str],
    record: dict[str, Any],
    raw_buf: dict[int, float],
) -> None:
    """Exécute les effets de bord non critiques (alertes, SSE, Matter, calibration) hors verrou bus I/O."""
    from services.silence_service import get_silence_status

    consumption_stats = {
        "conso_week_kg": record.get("conso_week_kg", 0.0),
        "conso_month_kg": record.get("conso_month_kg", 0.0),
    }

    await notification_service.evaluate_telemetry_alerts(record, settings)
    await broadcast_sse_event("telemetry", {
        "version": APP_VERSION,
        "docker_version": DOCKER_VERSION,
        "active_mode": comm_mode,
        "active_db_file": os.path.basename(MODE_DB_PATHS.get(comm_mode, MODE_DB_PATHS["simulation"])),
        "stove_name": settings.get("stove_name") or agua_client.stove_name or "Poêle Micronova",
        "capabilities": agua_client.get_capabilities(settings),
        "latest": record,
        "comm_status": get_comm_status(),
        "settings": get_public_settings_dict(),
        "registers": get_registers_dict(comm_mode),
        "consumption_stats": consumption_stats,
        "pellet_quality": record.get("pellet_quality"),
        "exhaust_quality": record.get("exhaust_quality"),
        "silence_mode": get_silence_status(),
    })
    await matter_manager.sync_telemetry(record)
    if mqtt_bridge.is_configured():
        await asyncio.to_thread(mqtt_bridge.publish_realtime_state, record)
        batch_state = get_pellet_batch_state()
        f_model = get_cached_forecast_model()
        t_summary = get_cached_thermal_summary()
        h_summary = get_cached_health_summary()
        salon_m = t_summary.get("salon_model") or {}
        await asyncio.to_thread(
            mqtt_bridge.publish_analytics_state,
            {
                "k_intrinsic": batch_state.get("k_intrinsic", 1.0),
                "k_aero": h_summary.get("k_aero"),
                "rul_days": h_summary.get("min_rul_days"),
                "tau_slow_h": salon_m.get("tau_slow_h"),
                "h_eff_w_k": salon_m.get("h_eff_w_k"),
                "sensor_glitches_24h": h_summary.get("sensor_glitches_24h", 0),
                "forecast_p50_kg": f_model.get("next_day_p50_kg"),
                "runway_days_est": record.get("runway_days_est"),
            },
        )

    h_summary = get_cached_health_summary()
    webhook_url = (settings.get("webhook_url") or "").strip()
    if webhook_url:
        if h_summary.get("unvented_overheat"):
            await notification_service.process_stateful_alert(
                "predictive_warning",
                "pred_AL04_unvented",
                "CRITICAL" if float(record.get("temp_fumes") or 0.0) > 190.0 else "WARNING",
                webhook_url,
                "⚠️ Ventilation frontale coupée + fumées > 175 °C",
                "Tirer les tirettes d'échangeur à froid et vérifier la ventilation frontale (mode PS).",
                comm_mode,
            )
        glitches_24h = int(h_summary.get("sensor_glitches_24h") or 0)
        popups_24h = int(h_summary.get("fault_popups_24h") or 0)
        if glitches_24h >= 3 or popups_24h >= 1:
            g_state = "CRITICAL" if (glitches_24h >= 6 or popups_24h >= 3) else "WARNING"
            await notification_service.process_stateful_alert(
                "predictive_warning",
                "pred_AL18_32768",
                g_state,
                webhook_url,
                "🔌 Défaut sonde / sentinelle 32768 détectée",
                f"{glitches_24h} glitches 32768 et {popups_24h} popups sonde sur 24h.",
                comm_mode,
            )

    open_win = get_cached_thermal_summary().get("open_window") or {}
    webhook_url = (settings.get("webhook_url") or "").strip()
    if open_win.get("detected") and webhook_url:
        await notification_service.send_category_webhook(
            "open_window_hint",
            webhook_url,
            "🪟 Aération hivernale détectée",
            str(open_win.get("message") or "Chute de -2 °C détectée : privilégiez P1 pendant 10 min."),
            f"open_window_{record.get('epoch', 0) // 1800}",
            comm_mode,
        )

    try:
        from src.calibration.calibration_service import get_calibration_service

        calib_srv = get_calibration_service()
        calib_srv.process_telemetry_record(record, raw_buf)
    except Exception as e:
        logger.debug(f"Erreur d'ingestion calibration en tâche de fond : {e}")


async def collect_telemetry_cycle(force_mode: str | None = None) -> dict[str, Any]:
    """Exécute un cycle complet de collecte et décodage de télémétrie en limitant le verrou aux I/O bus."""
    pre_settings = get_settings_dict()
    weather = await weather_service.fetch_current(
        pre_settings.get("weather_lat", ""),
        pre_settings.get("weather_lon", ""),
    )

    try:
        await asyncio.wait_for(_stove_io_lock.acquire(), timeout=5.0)
    except TimeoutError:
        active_m = force_mode or get_active_mode()
        conn = get_db(active_m)
        try:
            last_row = conn.execute("SELECT * FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
            rec = dict(last_row) if last_row else {}
            if rec:
                enrich_telemetry_record(conn, rec)
            return rec
        finally:
            conn.close()

    try:
        try:
            comm_mode, settings, record, raw_buf = await _read_and_store_telemetry_unlocked(
                force_mode=force_mode,
                pre_weather=weather,
            )
        except Exception as e:
            active_m = force_mode or get_active_mode()
            db_log("ERROR", "TELEMETRY", f"Échec inattendu cycle télémétrie : {_format_exc_detail(e)}", active_m)
            raise
    finally:
        _stove_io_lock.release()

    await _dispatch_post_telemetry_effects(comm_mode, settings, record, raw_buf)
    return record


async def _read_and_store_telemetry_unlocked(
    force_mode: str | None = None,
    pre_weather: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any], dict[int, float]]:
    """Lecture du buffer physique/cloud, décodage/simulation et persistance SQLite sous verrou I/O."""
    settings = get_settings_dict()
    comm_mode = force_mode or settings.get("comm_mode", "agua_cloud")
    regs = get_registers_dict(comm_mode)
    weather = pre_weather if pre_weather is not None else await weather_service.fetch_current(
        settings.get("weather_lat", "48.8566"),
        settings.get("weather_lon", "2.3522"),
    )
    prev = get_latest_telemetry(comm_mode)

    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    dt_hours = max(0.005, (int(now.timestamp()) - int(prev.get("epoch", int(now.timestamp()) - 120))) / 3600.0)
    r_val = {k: float(v["current_val"]) for k, v in regs.items()}

    raw_buf: dict[int, float] = {}
    cloud_error: str | None = None

    if comm_mode == "agua_cloud":
        if settings.get("agua_email") and settings.get("agua_password"):
            try:
                raw_buf = await agua_client.read_buffer(settings)
            except Exception as e:
                cloud_error = _format_exc_detail(e)
                db_log("ERROR", "AGUA_CLOUD", f"Échec lecture buffer Agua IOT : {cloud_error}", "agua_cloud")
        else:
            cloud_error = "Identifiants Cloud Nobis Agua IOT non renseignés"
    elif comm_mode == "local_gateway":
        gw_url = settings.get("local_gateway_url", "http://192.168.1.150")
        try:
            raw_buf = await local_gateway_client.read_buffer(gw_url)
        except Exception as e:
            cloud_error = _format_exc_detail(e)
            db_log("ERROR", "LOCAL_GATEWAY", f"Échec lecture passerelle UART : {cloud_error}", "local_gateway")

    if raw_buf:
        from services.silence_service import reconcile_silence_with_hardware

        record = decode_hardware_buffer(
            raw_buf=raw_buf,
            regs=regs,
            r_val=r_val,
            prev=prev,
            settings=settings,
            weather=weather,
            comm_mode=comm_mode,
            now=now,
            now_str=now_str,
            dt_hours=dt_hours,
            register_map=agua_client.raw_registers_map if comm_mode == "agua_cloud" else None,
        )
        reconcile_silence_with_hardware(record, comm_mode)
    elif comm_mode != "simulation":
        record = build_offline_record(
            prev=prev,
            r_val=r_val,
            weather=weather,
            comm_mode=comm_mode,
            now=now,
            now_str=now_str,
            cloud_error=cloud_error,
        )
    else:
        record = simulate_telemetry_step(
            r_val=r_val,
            prev=prev,
            settings=settings,
            weather=weather,
            comm_mode=comm_mode,
            now=now,
            now_str=now_str,
            dt_hours=dt_hours,
        )

    cols = [c for c in TELEMETRY_COLUMNS.keys() if c != "id"]
    placeholders = ", ".join(["?"] * len(cols))
    conn = get_db(comm_mode)
    try:
        conn.execute(
            f"INSERT INTO telemetry ({', '.join(cols)}) VALUES ({placeholders})",
            tuple(record[c] for c in cols),
        )
        bucket_start = (int(record["epoch"]) // 900) * 900
        rollup_telemetry_15m(conn, since_epoch=bucket_start, until_epoch=int(record["epoch"]) + 900)
        conn.commit()
        update_open_window_from_conn(conn, record)
        update_realtime_health_from_conn(conn, record)
        _update_gravimetric_loop(conn, record, prev)
        enrich_telemetry_record(conn, record)
    finally:
        conn.close()

    return comm_mode, settings, record, raw_buf


def _update_gravimetric_loop(conn: Any, record: dict[str, Any], prev: dict[str, Any]) -> None:
    """Met à jour l'accumulateur IMQ et recale k_intrinsic sur front 0 -> 1 de popup_pellet_empty (12 %)."""
    if int(record.get("status_code") if record.get("status_code") is not None else -1) == -1:
        return
    batch_state = get_pellet_batch_state()
    k_cur = float(batch_state.get("k_intrinsic", 1.0))
    step_kg = float(record.get("pellet_step_kg") or 0.0)
    imq_step = round(step_kg / max(0.75, min(1.35, k_cur)), 4)

    changed = False
    if batch_state.get("anchor_active") and imq_step > 0.0:
        batch_state["imq_trim_kg_since_anchor"] = round(
            float(batch_state.get("imq_trim_kg_since_anchor") or 0.0) + imq_step, 4
        )
        changed = True

    cur_empty = int(record.get("popup_pellet_empty") or 0)
    prev_empty = int(prev.get("popup_pellet_empty") or 0) if prev else 0
    if cur_empty == 1 and prev_empty == 0:
        changed = True
        now_ep = int(record.get("epoch") or 0)
        if not batch_state.get("anchor_active"):
            batch_state["anchor_active"] = True
            batch_state["bags_added_kg_since_anchor"] = 0.0
            batch_state["imq_trim_kg_since_anchor"] = 0.0
            batch_state["last_anchor_epoch"] = now_ep
        else:
            bags_kg = float(batch_state.get("bags_added_kg_since_anchor") or 0.0)
            imq_kg = float(batch_state.get("imq_trim_kg_since_anchor") or 0.0)
            new_k, k_obs, updated = update_gravimetric_k_intrinsic(
                bags_kg,
                imq_kg,
                k_cur,
                batch_changed=bool(batch_state.get("batch_changed_since_anchor")),
            )
            if updated:
                conn.execute(
                    """
                    INSERT INTO pellet_refills (
                        ts_utc, kg_added, bags_count, bag_price_eur, batch_id,
                        is_reserve_anchor, cum_imq_since_anchor, computed_k_obs, notes
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        now_ep,
                        bags_kg,
                        round(bags_kg / 15.0, 2),
                        None,
                        int(batch_state.get("batch_id") or 1),
                        imq_kg,
                        k_obs,
                        f"Ancrage réserve 12% -> k={new_k}",
                    ),
                )
                conn.commit()
                batch_state["k_intrinsic"] = new_k
                batch_state["bags_added_kg_since_anchor"] = 0.0
                batch_state["imq_trim_kg_since_anchor"] = 0.0
                batch_state["batch_changed_since_anchor"] = False
                batch_state["last_anchor_epoch"] = now_ep

    if changed:
        save_pellet_batch_state(batch_state)


async def _collect_telemetry_unlocked(force_mode: str | None = None) -> dict[str, Any]:
    """Compatibilité interne : lecture/stockage + effets de bord."""
    comm_mode, settings, record, raw_buf = await _read_and_store_telemetry_unlocked(force_mode=force_mode)
    await _dispatch_post_telemetry_effects(comm_mode, settings, record, raw_buf)
    return record
