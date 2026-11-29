"""Carnet d'entretien légal unifié (Décrets 2023-641, 2009-649, 2020-912) et comparatif de lots granulés."""
from datetime import datetime
import time
from typing import Any

from analytics.energy_arbitrage import DEFAULT_NOBIS_SEASONAL_ETA, DEFAULT_PELLET_PCI_KWH_KG

HIBERNATION_CHECKLIST: tuple[str, ...] = (
    "Vider intégralement la trémie à granulés en fin de saison pour éviter le gonflement par l'humidité.",
    "Nettoyer à fond le brasier, la chambre de combustion et les tubes d'échangeur (prévention corrosion estivale).",
    "Laisser la porte du foyer légèrement entrebâillée (ou placer un absorbeur) pendant l'arrêt estival.",
    "Planifier le ramonage mécanique et l'entretien annuel obligatoire (attestation conservée 2 ans).",
)


def _find_latest_event(
    events: list[dict[str, Any]],
    scope: str,
    event_types: tuple[str, ...],
) -> dict[str, Any] | None:
    matching = [
        ev
        for ev in events
        if str(ev.get("appliance_scope")) == scope and str(ev.get("event_type")) in event_types
    ]
    if not matching:
        return None
    return max(matching, key=lambda ev: int(ev.get("ts_utc") or 0))


def _build_deadline_entry(
    *,
    key: str,
    label: str,
    decree_ref: str,
    interval_days: int,
    last_event: dict[str, Any] | None,
    now_ts: int,
    extra_warning: bool = False,
    extra_warning_reason: str = "",
) -> dict[str, Any]:
    if last_event is None:
        return {
            "key": key,
            "label": label,
            "decree_ref": decree_ref,
            "status": "TONNAGE_WARN" if extra_warning else "UNRECORDED",
            "last_ts_utc": None,
            "last_date_iso": None,
            "days_remaining": None,
            "extra_warning": extra_warning,
            "summary": extra_warning_reason or f"{label} non encore enregistré dans le carnet.",
        }
    last_ts = int(last_event["ts_utc"])
    elapsed_days = max(0.0, (now_ts - last_ts) / 86400.0)
    days_rem = int(round(interval_days - elapsed_days))
    if days_rem < 0:
        status = "OVERDUE"
    elif extra_warning:
        status = "TONNAGE_WARN"
    elif days_rem <= 30:
        status = "DUE_SOON"
    else:
        status = "OK"

    return {
        "key": key,
        "label": label,
        "decree_ref": decree_ref,
        "status": status,
        "last_ts_utc": last_ts,
        "last_date_iso": datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d"),
        "days_remaining": days_rem,
        "extra_warning": extra_warning,
        "summary": extra_warning_reason or f"Dernière intervention le {datetime.fromtimestamp(last_ts).strftime('%d/%m/%Y')} ({days_rem} j restants).",
    }


def _evaluate_secondary_obligation(
    events: list[dict[str, Any]],
    sec_profile: dict[str, Any],
    now_ts: int,
) -> dict[str, Any]:
    energy = str(sec_profile.get("energy_type") or "none").lower()
    if energy in ("electric", "none", ""):
        return {
            "key": "secondary_service",
            "label": "Entretien chauffage secondaire",
            "decree_ref": "Code de l'environnement",
            "status": "not_applicable",
            "last_ts_utc": None,
            "last_date_iso": None,
            "days_remaining": None,
            "summary": "Hors champ d'entretien légal obligatoire (chauffage électrique direct / aucun appoint).",
        }
    if energy == "pac":
        return _build_deadline_entry(
            key="secondary_service",
            label="Entretien PAC (tous les 2 ans + attestation capacité fluide)",
            decree_ref="Décret n° 2020-912, art. R. 224-44 à R. 224-44-4 & R. 543-76",
            interval_days=730,
            last_event=_find_latest_event(events, "secondary", ("pac_service", "annual_service")),
            now_ts=now_ts,
        )
    fuel_lbl = "chaudière gaz" if energy == "gas" else "chaudière fioul"
    return _build_deadline_entry(
        key="secondary_service",
        label=f"Entretien annuel {fuel_lbl} & ramonage conduit",
        decree_ref="Décret n° 2009-649, Code env. art. R. 224-41-4 à R. 224-41-9",
        interval_days=365,
        last_event=_find_latest_event(events, "secondary", ("annual_service", "sweep")),
        now_ts=now_ts,
    )


def evaluate_legal_compliance(
    events: list[dict[str, Any]],
    house_profile: dict[str, Any],
    sec_profile: dict[str, Any],
    total_kg_since_last_sweep: float,
    cat_service_hours: float,
    *,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Évalue toutes les échéances réglementaires (poêle + chauffage secondaire)."""
    ref_ts = int(now_ts) if now_ts is not None else int(time.time())
    sweeps_req = max(1, min(4, int(house_profile.get("sweeps_per_year_required") or 1)))
    tonnage_warn_kg = float(house_profile.get("sweep_tonnage_warn_kg") or 2200.0)
    tonnage_reached = float(total_kg_since_last_sweep) >= tonnage_warn_kg
    tonnage_reason = (
        f"Seuil de pré-alerte ramonage atteint ({total_kg_since_last_sweep:.0f} kg brûlés >= {tonnage_warn_kg:.0f} kg, seuil filière 2,5 t/an)."
        if tonnage_reached
        else ""
    )

    stove_sweep = _build_deadline_entry(
        key="stove_sweep",
        label=f"Ramonage mécanique conduit ({sweeps_req}/an)",
        decree_ref="Décret n° 2023-641, CSP art. R. 1331-14 à R. 1331-26 (attestation 15 j, amende 450 €)",
        interval_days=365 // sweeps_req,
        last_event=_find_latest_event(events, "stove", ("sweep",)),
        now_ts=ref_ts,
        extra_warning=tonnage_reached,
        extra_warning_reason=tonnage_reason,
    )

    cat_warn = float(cat_service_hours) <= 150.0
    stove_service = _build_deadline_entry(
        key="stove_service",
        label="Entretien annuel poêle Nobis A10 (tous les 12 mois)",
        decree_ref="Décret n° 2023-641 (attestation conservée 2 ans)",
        interval_days=365,
        last_event=_find_latest_event(events, "stove", ("annual_service",)),
        now_ts=ref_ts,
        extra_warning=cat_warn,
        extra_warning_reason=(
            f"Compteur CAT bas ({cat_service_hours:.0f} h restantes avant maintenance atelier)."
            if cat_warn
            else ""
        ),
    )

    sec_service = _evaluate_secondary_obligation(events, sec_profile, ref_ts)
    obligations = [stove_sweep, stove_service, sec_service]
    alerts_due = [
        ob
        for ob in obligations
        if ob["status"] in ("DUE_SOON", "OVERDUE", "TONNAGE_WARN")
    ]
    month = datetime.fromtimestamp(ref_ts).month
    return {
        "obligations": obligations,
        "alerts_due_count": len(alerts_due),
        "total_kg_since_last_sweep": round(float(total_kg_since_last_sweep), 1),
        "sweep_tonnage_warn_kg": tonnage_warn_kg,
        "cat_service_hours": round(float(cat_service_hours), 1),
        "hibernation_season": month in (4, 5, 6, 7, 8, 9),
        "hibernation_checklist": list(HIBERNATION_CHECKLIST),
    }


def compute_kg_since_last_event(conn: Any, scope: str, event_types: tuple[str, ...]) -> float:
    """Somme les kg brûlés depuis la dernière intervention correspondante (ou depuis le début)."""
    placeholders = ", ".join("?" for _ in event_types)
    ev = conn.execute(
        f"""
        SELECT ts_utc FROM maintenance_events
        WHERE appliance_scope = ? AND event_type IN ({placeholders})
        ORDER BY ts_utc DESC LIMIT 1
        """,
        (scope, *event_types),
    ).fetchone()
    if ev:
        since_date = datetime.fromtimestamp(int(ev["ts_utc"])).strftime("%Y-%m-%d")
        row = conn.execute(
            "SELECT COALESCE(SUM(kg_calibrated), 0.0) FROM daily_summary WHERE date_iso > ?",
            (since_date,),
        ).fetchone()
    else:
        row = conn.execute("SELECT COALESCE(SUM(kg_calibrated), 0.0) FROM daily_summary").fetchone()
    return round(float(row[0]) if row else 0.0, 2)


def compare_pellet_batches(
    conn: Any,
    batch_state: dict[str, Any],
    default_bag_price: float = 5.78,
) -> list[dict[str, Any]]:
    """Classe les lots de granulés sur k_intrinsic, coût normalisé kg/DJU COSTIC et c€/kWh utile."""
    refill_rows = conn.execute(
        """
        SELECT COALESCE(batch_id, 1) AS bid,
               COALESCE(SUM(CASE WHEN is_reserve_anchor = 0 THEN kg_added ELSE 0.0 END), 0.0) AS kg_logged,
               COALESCE(SUM(CASE WHEN is_reserve_anchor = 0 THEN bags_count ELSE 0.0 END), 0.0) AS bags_logged,
               AVG(bag_price_eur) AS avg_price,
               AVG(CASE WHEN is_reserve_anchor = 1 THEN computed_k_obs END) AS avg_k_obs
        FROM pellet_refills
        GROUP BY COALESCE(batch_id, 1)
        """
    ).fetchall()
    day_rows = conn.execute(
        """
        SELECT COALESCE(batch_id, 1) AS bid,
               COUNT(*) AS days_count,
               COALESCE(SUM(kg_calibrated), 0.0) AS kg_burned,
               COALESCE(SUM(dju_costic), 0.0) AS dju_sum,
               COALESCE(SUM(kwh_useful), 0.0) AS kwh_useful_sum
        FROM daily_summary
        WHERE COALESCE(secondary_override, 0) = 0
        GROUP BY COALESCE(batch_id, 1)
        """
    ).fetchall()

    ref_by_id = {int(r["bid"]): dict(r) for r in refill_rows}
    day_by_id = {int(d["bid"]): dict(d) for d in day_rows}
    cur_bid = int(batch_state.get("batch_id") or 1)
    all_ids = sorted(set(ref_by_id) | set(day_by_id) | {cur_bid})

    batches: list[dict[str, Any]] = []
    for bid in all_ids:
        r_info = ref_by_id.get(bid, {})
        d_info = day_by_id.get(bid, {})
        bag_p = float(r_info.get("avg_price") or default_bag_price)
        k_val = (
            float(batch_state.get("k_intrinsic", 1.0))
            if bid == cur_bid
            else float(r_info.get("avg_k_obs") or 1.0)
        )
        dju_sum = float(d_info.get("dju_sum") or 0.0)
        kg_burned = float(d_info.get("kg_burned") or 0.0)
        kwh_useful = float(d_info.get("kwh_useful_sum") or 0.0)
        kg_per_dju = round(kg_burned / dju_sum, 3) if dju_sum > 1.0 else None
        if kwh_useful > 1.0 and kg_burned > 0.0:
            cents_kwh = round(((kg_burned / 15.0) * bag_p / kwh_useful) * 100.0, 2)
        else:
            cents_kwh = round((bag_p / (15.0 * DEFAULT_PELLET_PCI_KWH_KG * DEFAULT_NOBIS_SEASONAL_ETA)) * 100.0, 2)
        batches.append({
            "batch_id": bid,
            "is_current": bid == cur_bid,
            "label": str(batch_state.get("pellet_brand")) if bid == cur_bid else f"Lot #{bid}",
            "k_intrinsic": round(k_val, 3),
            "bag_price_eur": round(bag_p, 2),
            "bags_logged": round(float(r_info.get("bags_logged") or 0.0), 1),
            "days_count": int(d_info.get("days_count") or 0),
            "kg_per_dju_costic": kg_per_dju,
            "cents_per_kwh_useful": cents_kwh,
        })
    return sorted(batches, key=lambda b: (not b["is_current"], -b["batch_id"]))
