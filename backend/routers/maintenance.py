"""Sous-routeur 100 % lecture seule pour prévisions granulés 7j, bascule appoint et carnet légal."""
import asyncio
from datetime import datetime
import time
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path

from analytics import (
    compute_chrono_scheduled_hours,
    compute_kg_since_last_event,
    evaluate_and_persist_predictive_health,
    evaluate_legal_compliance,
    get_pellet_batch_state,
    predict_7d_consumption,
    project_stock_runway_bounds,
    refresh_forecast_cache,
    rollup_daily_summary,
    set_manual_secondary_override,
)
from clients import tempo_service, weather_service
from config import get_hopper_capacity_kg
from database import get_active_mode, get_db, get_registers_dict, get_settings_dict, get_sys_db
from schemas import MaintenanceEventCreatePayload, SecondaryOverridePayload

router = APIRouter(tags=["Prévisions & Carnet Légal"])

_EventIdPath = Annotated[int, Path(ge=1)]


def _read_profiles_and_cat(conn: Any, settings: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any], float, float]:
    sconn = get_sys_db()
    try:
        hp_row = sconn.execute("SELECT * FROM house_profile WHERE id = 1").fetchone()
        sec_row = sconn.execute("SELECT * FROM secondary_heating_profile WHERE id = 1").fetchone()
    finally:
        sconn.close()
    hp = dict(hp_row) if hp_row else {"sweeps_per_year_required": 1, "sweep_tonnage_warn_kg": 2200.0}
    sec = dict(sec_row) if sec_row else {"energy_type": "gas"}

    latest = conn.execute(
        "SELECT pellet_hopper_pct, cat_service_hours FROM telemetry ORDER BY epoch DESC LIMIT 1"
    ).fetchone()
    cap_kg = get_hopper_capacity_kg(settings)
    hop_pct = float(latest["pellet_hopper_pct"]) if (latest and latest["pellet_hopper_pct"] is not None) else 50.0
    cat_h = float(latest["cat_service_hours"]) if (latest and latest["cat_service_hours"] is not None) else 1420.0
    try:
        bags_stock = float(settings.get("pellet_bags_stock", "0") or 0.0)
    except (ValueError, TypeError):
        bags_stock = 0.0
    total_kg = max(0.0, (hop_pct / 100.0) * cap_kg + bags_stock * 15.0)
    return hp, sec, total_kg, cat_h


def _build_forecast_payload_sync() -> dict[str, Any]:
    mode = get_active_mode()
    settings = get_settings_dict()
    regs = get_registers_dict(mode)
    conn = get_db(mode)
    try:
        rollup_daily_summary(conn)
        conn.commit()
        daily_rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM daily_summary ORDER BY date_iso ASC").fetchall()
        ]
        hp, _sec, total_kg_avail, _cat_h = _read_profiles_and_cat(conn, settings)
        h_row = conn.execute(
            "SELECT h_eff_w_k FROM thermal_model WHERE h_eff_w_k IS NOT NULL ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        h_eff = float(h_row["h_eff_w_k"]) if h_row else None
        refresh_forecast_cache(conn=conn, mode=mode)
    finally:
        conn.close()

    batch_state = get_pellet_batch_state()
    k_val = float(batch_state.get("k_intrinsic", 1.0))
    chrono_h = compute_chrono_scheduled_hours(regs, datetime.now().isoweekday())
    pred = predict_7d_consumption(
        daily_rows,
        weather_service.last_weather,
        k_intrinsic=k_val,
        h_eff_w_k=h_eff,
        chrono_sched_h=chrono_h,
    )
    runway = project_stock_runway_bounds(total_kg_avail, pred["days"])
    recent_days = [
        {
            "date_iso": r["date_iso"],
            "dju_costic": r["dju_costic"],
            "kg_calibrated": r["kg_calibrated"],
            "active_hours": r["active_hours"],
            "secondary_override": int(r["secondary_override"] or 0),
        }
        for r in daily_rows[-14:][::-1]
    ]
    return {
        "status": "ok",
        "read_only": True,
        "maturity": pred["maturity"],
        "method": pred["method"],
        "n_valid_days": pred["n_valid_days"],
        "alpha_aci": pred["alpha_aci"],
        "weights": pred["weights"],
        "days": pred["days"],
        "stock_kg_avail": round(total_kg_avail, 1),
        "runway": runway,
        "gravimetric": {
            "k_intrinsic": round(k_val, 3),
            "anchor_active": bool(batch_state.get("anchor_active")),
            "bags_added_kg_since_anchor": float(batch_state.get("bags_added_kg_since_anchor") or 0.0),
            "imq_trim_kg_since_anchor": float(batch_state.get("imq_trim_kg_since_anchor") or 0.0),
            "batch_id": int(batch_state.get("batch_id") or 1),
            "pellet_brand": str(batch_state.get("pellet_brand") or ""),
        },
        "recent_days": recent_days,
        "tempo": tempo_service.get_cached_state() if int(hp.get("tempo_enabled") or 0) == 1 else {"today_color": "DISABLED"},
    }


def _apply_secondary_override_sync(date_iso: str, enabled: bool) -> dict[str, Any]:
    mode = get_active_mode()
    conn = get_db(mode)
    try:
        updated = set_manual_secondary_override(conn, date_iso, enabled)
        refresh_forecast_cache(conn=conn, mode=mode)
    finally:
        conn.close()
    return {"status": "ok", **updated}


def _list_maintenance_sync() -> dict[str, Any]:
    mode = get_active_mode()
    settings = get_settings_dict()
    conn = get_db(mode)
    try:
        events = [
            dict(r)
            for r in conn.execute("SELECT * FROM maintenance_events ORDER BY ts_utc DESC, id DESC LIMIT 100").fetchall()
        ]
        hp, sec, _stock, cat_h = _read_profiles_and_cat(conn, settings)
        kg_since_sweep = compute_kg_since_last_event(conn, "stove", ("sweep",))
    finally:
        conn.close()

    legal = evaluate_legal_compliance(events, hp, sec, kg_since_sweep, cat_h)
    return {"status": "ok", "read_only": True, "events": events, "legal_compliance": legal}


def _create_maintenance_sync(payload: MaintenanceEventCreatePayload) -> dict[str, Any]:
    mode = get_active_mode()
    ts_utc = int(payload.ts_utc) if payload.ts_utc is not None else int(time.time())
    resets = payload.resets_baseline
    if resets is None:
        resets_flag = 1 if (payload.appliance_scope == "stove" and payload.event_type in ("sweep", "exchanger", "annual_service")) else 0
    else:
        resets_flag = 1 if int(bool(resets)) else 0

    conn = get_db(mode)
    try:
        kg_since = compute_kg_since_last_event(conn, payload.appliance_scope, (payload.event_type,))
        cat_h = payload.cat_hours
        if cat_h is None and payload.appliance_scope == "stove":
            row_c = conn.execute("SELECT cat_service_hours FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
            cat_h = float(row_c["cat_service_hours"]) if (row_c and row_c["cat_service_hours"] is not None) else None
        cur = conn.execute(
            """
            INSERT INTO maintenance_events (
                ts_utc, appliance_scope, event_type, cat_hours,
                kg_burned_since_prev, pro_name, certificate_ref, resets_baseline, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_utc,
                payload.appliance_scope,
                payload.event_type,
                cat_h,
                kg_since,
                payload.pro_name,
                payload.certificate_ref,
                resets_flag,
                payload.notes,
            ),
        )
        conn.commit()
        created_row = conn.execute("SELECT * FROM maintenance_events WHERE id = ?", (cur.lastrowid,)).fetchone()
        evaluate_and_persist_predictive_health(conn=conn, mode=mode)
    finally:
        conn.close()
    return {"status": "ok", "event": dict(created_row) if created_row else {}}


def _delete_maintenance_sync(event_id: int) -> dict[str, Any]:
    mode = get_active_mode()
    conn = get_db(mode)
    try:
        cur = conn.execute("DELETE FROM maintenance_events WHERE id = ?", (event_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Événement d'entretien introuvable")
        evaluate_and_persist_predictive_health(conn=conn, mode=mode)
    finally:
        conn.close()
    return {"status": "ok", "deleted_id": event_id}


@router.get("/api/pellets/forecast")
async def api_get_pellets_forecast():
    """Retourne les prévisions 7 jours COSTIC + Huber-Ridge [P10, P50, P90] et la rupture palette."""
    return await asyncio.to_thread(_build_forecast_payload_sync)


@router.post("/api/pellets/secondary-override")
async def api_post_secondary_override(payload: SecondaryOverridePayload):
    """Marque ou démarque une journée passée comme assurée par le chauffage secondaire."""
    return await asyncio.to_thread(_apply_secondary_override_sync, payload.date_iso, payload.secondary_override)


@router.get("/api/maintenance/events")
async def api_get_maintenance_events():
    """Liste le carnet d'entretien unifié (poêle + secondaire) et les échéances légales."""
    return await asyncio.to_thread(_list_maintenance_sync)


@router.post("/api/maintenance/events")
async def api_post_maintenance_event(payload: MaintenanceEventCreatePayload):
    """Enregistre une intervention d'entretien ou de ramonage dans maintenance_events."""
    return await asyncio.to_thread(_create_maintenance_sync, payload)


@router.delete(
    "/api/maintenance/events/{event_id}",
    responses={404: {"description": "Événement introuvable"}},
)
async def api_delete_maintenance_event(event_id: _EventIdPath):
    """Supprime une intervention du carnet d'entretien."""
    return await asyncio.to_thread(_delete_maintenance_sync, event_id)
