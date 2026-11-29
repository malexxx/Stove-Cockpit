"""Sous-routeur 100 % lecture seule « Copilote / Conseils » (squelette Lot 1, aucune écriture Micronova)."""
import asyncio
import json
import time
from typing import Annotated, Any

from fastapi import APIRouter, Path

from analytics import (
    build_pac_hourly_arbitrage_7d,
    calibrate_and_store_thermal_models,
    compare_pellet_batches,
    compute_cumulative_savings,
    compute_kg_since_last_event,
    evaluate_and_persist_predictive_health,
    evaluate_legal_compliance,
    get_cached_health_summary,
    get_cached_thermal_summary,
    get_pellet_batch_state,
    predict_7d_consumption,
    project_stock_runway_bounds,
    rollup_daily_summary,
)
from clients import notification_service, tempo_service, weather_service
from config import get_hopper_capacity_kg
from database import get_active_mode, get_db, get_latest_telemetry, get_registers_dict, get_settings_dict, get_sys_db
from schemas import AdvisorCardActionPayload, AdvisorWhatIfPayload

router = APIRouter(prefix="/api/advisor", tags=["Copilote & Conseils"])

_CardIdPath = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")]

NOBIS_MENU_REFERENCE_CARDS: tuple[dict[str, str], ...] = (
    {
        "topic": "Ventilation frontale & canalisations SX / DX",
        "menu_path": "MENU 00 >> RÉGLAGE VENTILATION / RÉGLAGE CANALISATION",
        "guidance": "0 = convection naturelle (silencieux, limiter à P1-P3), 1-7 = manuel, PS = suit la puissance foyer.",
    },
    {
        "topic": "Programmation hebdomadaire",
        "menu_path": "CHRONOTHERMOSTAT (P1..P4) et chrono canalisation",
        "guidance": "Pas de 10 min ; 2 plages franches en mi-saison, durée min. 60 min, max 3-4 allumages/j.",
    },
    {
        "topic": "Arrêt / redémarrage automatique",
        "menu_path": "PROGRAMMATION UTILISATEUR >> CONFORT CLIMAT",
        "guidance": "Proscrire -2 °C sur sonde 1 °C ; utiliser -3 °C / 7 min (inertie lourde) ou -4 °C / 9 min (inertie moyenne).",
    },
    {
        "topic": "Ajustement combustible / air (dérive > 8 %)",
        "menu_path": "PROGRAMMATION UTILISATEUR >> MÉLANGE G/A (ou MÉLANGE P/W/A)",
        "guidance": "À n'ajuster manuellement que si un lot montre une dérive persistante de k_intrinsic ou une flamme anormale.",
    },
)


def _read_advisor_sys_context() -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    sconn = get_sys_db()
    try:
        hp_r = sconn.execute("SELECT * FROM house_profile WHERE id = 1").fetchone()
        sec_r = sconn.execute("SELECT * FROM secondary_heating_profile WHERE id = 1").fetchone()
        pref_rows = sconn.execute(
            "SELECT category, ui_feed_enabled FROM notification_preferences"
        ).fetchall()
    finally:
        sconn.close()
    hp = dict(hp_r) if hp_r else {}
    sec = dict(sec_r) if sec_r else {"energy_type": "gas"}
    enabled_cats = {str(r["category"]) for r in pref_rows if int(r["ui_feed_enabled"] or 0) == 1}
    return hp, sec, enabled_cats


def _build_predictive_cards(conn: Any, mode: str) -> list[dict[str, Any]]:
    health = get_cached_health_summary()
    if not health or "precursors" not in health:
        health = evaluate_and_persist_predictive_health(conn=conn, mode=mode)
    cards: list[dict[str, Any]] = []
    for prec in health.get("precursors") or []:
        st = str(prec.get("state") or "OK")
        if st == "OK":
            continue
        rul_txt = f" (RUL ~{prec['rul_days']:.0f} j)" if prec.get("rul_days") is not None else ""
        cards.append({
            "card_id": f"pred_{prec['family']}",
            "category": "predictive_warning",
            "priority": 0 if st in ("CRITICAL", "WARNING") else 1,
            "severity": "critical" if st == "CRITICAL" else "warning",
            "title": f"🛡️ [{st}] {prec['title']}{rul_txt}",
            "summary": prec["advice"],
            "menu_path": prec.get("menu_path", "COPILOTE >> SUPERVISION PRÉDICTIVE"),
            "read_only": True,
        })
    return cards


def _build_dynamic_lot2_cards(
    conn: Any,
    hp: dict[str, Any],
    sec: dict[str, Any],
    settings: dict[str, str],
    mode: str = "simulation",
) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = _build_predictive_cards(conn, mode)
    tempo_st = tempo_service.get_cached_state()
    if int(hp.get("tempo_enabled") or 0) == 1 and tempo_st.get("is_red_tomorrow"):
        cards.append({
            "card_id": "tempo_red_eve_checklist",
            "category": "tempo_red_eve",
            "priority": 1,
            "severity": "critical",
            "title": f"🔴 Demain Jour Rouge EDF Tempo ({tempo_st.get('tomorrow_date')})",
            "summary": "Remplissez la trémie (35 kg), videz le cendrier et démarrez l'allumage avant 06h00 (HC 0,1615 €/kWh vs 0,7295 €/kWh en HP).",
            "menu_path": "CHRONOTHERMOSTAT >> 06h00-22h00",
            "read_only": True,
        })

    latest = conn.execute("SELECT pellet_hopper_pct, popup_pellet_empty, cat_service_hours FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
    cap_kg = get_hopper_capacity_kg(settings)
    hop_pct = float(latest["pellet_hopper_pct"]) if (latest and latest["pellet_hopper_pct"] is not None) else 50.0
    cat_h = float(latest["cat_service_hours"]) if (latest and latest["cat_service_hours"] is not None) else 1420.0
    bags_stock = float(settings.get("pellet_bags_stock", "0") or 0.0)
    total_kg = max(0.0, (hop_pct / 100.0) * cap_kg + bags_stock * 15.0)
    daily_rows = [dict(r) for r in conn.execute("SELECT * FROM daily_summary ORDER BY date_iso ASC").fetchall()]
    pred = predict_7d_consumption(daily_rows, weather_service.last_weather)
    runway = project_stock_runway_bounds(total_kg, pred["days"])
    if (latest and int(latest["popup_pellet_empty"] or 0) == 1) or runway["runway_days_p10"] <= 7.0:
        cards.append({
            "card_id": "stock_critical_runway",
            "category": "stock_critical",
            "priority": 1,
            "severity": "warning",
            "title": f"🌾 Autonomie basse : {runway['runway_days_p10']:.0f} à {runway['runway_days_p90']:.0f} j (P50 {runway['runway_days_p50']:.0f} j)",
            "summary": f"Stock estimé à {total_kg:.1f} kg (trémie + palette). Rupture P10 estimée le {runway['rupture_date_p10']}.",
            "menu_path": "ONGLET PELLETS >> STOCK & APPROVISIONNEMENT",
            "read_only": True,
        })

    events = [dict(r) for r in conn.execute("SELECT * FROM maintenance_events ORDER BY ts_utc DESC").fetchall()]
    kg_sweep = compute_kg_since_last_event(conn, "stove", ("sweep",))
    legal = evaluate_legal_compliance(events, hp, sec, kg_sweep, cat_h)
    for ob in legal["obligations"]:
        if ob["status"] in ("DUE_SOON", "OVERDUE", "TONNAGE_WARN"):
            cards.append({
                "card_id": f"legal_{ob['key']}",
                "category": "legal_deadline_30d",
                "priority": 2,
                "severity": "warning",
                "title": f"📋 Échéance réglementaire : {ob['label']}",
                "summary": ob["summary"],
                "menu_path": "COPILOTE >> CARNET LÉGAL UNIFIÉ",
                "read_only": True,
            })
            break

    open_win = get_cached_thermal_summary().get("open_window") or {}
    if open_win.get("detected"):
        cards.append({
            "card_id": "open_window_hint_active",
            "category": "open_window_hint",
            "priority": 1,
            "severity": "warning",
            "title": "🪟 Aération hivernale détectée (fil UI)",
            "summary": str(open_win.get("message") or "Chute de -2 °C détectée : baissez manuellement à P1 pendant 10 min plutôt que d'éteindre."),
            "menu_path": "PILOTAGE DIRECT >> PUISSANCE P1",
            "read_only": True,
        })
    return cards


def _load_advisor_cards_sync() -> dict[str, Any]:
    mode = get_active_mode()
    settings = get_settings_dict()
    now_ts = int(time.time())
    hp, sec, enabled_cats = _read_advisor_sys_context()
    conn = get_db(mode)
    try:
        dismissed_rows = conn.execute(
            """
            SELECT card_id FROM advice_events
            WHERE status = 'dismissed' AND dismiss_until_utc IS NOT NULL AND dismiss_until_utc > ?
            """,
            (now_ts,),
        ).fetchall()
        dismissed_ids = {r["card_id"] for r in dismissed_rows}
        dynamic_cards = _build_dynamic_lot2_cards(conn, hp, sec, settings, mode=mode)
    finally:
        conn.close()

    batch_state = get_pellet_batch_state()
    k_val = float(batch_state.get("k_intrinsic", 1.0))
    if "lot1_calibration_anchor" not in dismissed_ids:
        anchor_msg = (
            "Ancrage réserve 12 % actif — la boucle gravimétrique ajuste automatiquement k_intrinsic."
            if batch_state.get("anchor_active")
            else "En attente du premier passage réserve 12 % (popup_pellet_empty) pour ancrer k_intrinsic."
        )
        dynamic_cards.append({
            "card_id": "lot1_calibration_anchor",
            "category": "economy",
            "priority": 3,
            "severity": "info",
            "title": f"Métrologie IMQ active (k_intrinsic = {k_val:.3f})",
            "summary": anchor_msg,
            "menu_path": "PROGRAMMATION UTILISATEUR >> MÉLANGE G/A",
            "read_only": True,
        })

    visible = [
        c
        for c in dynamic_cards
        if c["card_id"] not in dismissed_ids and (c["category"] == "economy" or not enabled_cats or c["category"] in enabled_cats)
    ]
    visible.sort(key=lambda c: int(c["priority"]) if c.get("priority") is not None else 9)
    return {"status": "ok", "read_only": True, "cards": visible[:5]}


def _record_card_action_sync(card_id: str, status: str, notes: str | None) -> dict[str, Any]:
    mode = get_active_mode()
    now_ts = int(time.time())
    dismiss_until = now_ts + (7 * 86400) if status == "dismissed" else None
    conn = get_db(mode)
    try:
        conn.execute(
            """
            INSERT INTO advice_events (
                ts_utc, card_id, category, status, dismiss_until_utc, notes
            ) VALUES (?, ?, 'advisor', ?, ?, ?)
            """,
            (now_ts, card_id, status, dismiss_until, notes),
        )
        conn.commit()
    finally:
        conn.close()
    if status == "dismissed" and card_id.startswith("pred_"):
        notification_service.acknowledge_alert(card_id, snooze_days=7.0, now_ts=float(now_ts))
    return {
        "status": "ok",
        "card_id": card_id,
        "action": status,
        "dismiss_until_utc": dismiss_until,
    }


def _load_chrono_audit_sync() -> dict[str, Any]:
    mode = get_active_mode()
    regs = get_registers_dict(mode)
    sconn = get_sys_db()
    try:
        hp = sconn.execute("SELECT temp_sensor_mode FROM house_profile WHERE id = 1").fetchone()
        sensor_mode = str(hp["temp_sensor_mode"]) if hp else "round"
    finally:
        sconn.close()

    restart_val = regs.get("comfortclima_restart_set", {}).get("current_val")
    findings: list[dict[str, str]] = []
    if sensor_mode == "round" and restart_val is not None and float(restart_val) <= 2.0:
        findings.append({
            "rule": "comfort_clima_quantization_guard",
            "severity": "warning",
            "message": "Comfort Clima à -2 °C déconseillé sur sonde 1 °C (round) : passer à -3 °C / -4 °C sur la radiocommande.",
        })
    programs = [
        {
            "program": f"P{idx}",
            "start_slot": int(regs.get(f"chrono_p{idx}_start_set", {}).get("current_val", 144)),
            "stop_slot": int(regs.get(f"chrono_p{idx}_stop_set", {}).get("current_val", 144)),
            "days_mask": int(regs.get(f"chrono_p{idx}_days_mask", {}).get("current_val", 0)),
            "power": int(regs.get(f"chrono_p{idx}_power_set", {}).get("current_val", 7)),
            "temp": float(regs.get(f"chrono_p{idx}_temperature_set", {}).get("current_val", 20.0)),
        }
        for idx in range(1, 5)
    ]
    short_slots = [p for p in programs if p["days_mask"] > 0 and 0 < (p["stop_slot"] - p["start_slot"]) < 6]
    if short_slots:
        findings.append({
            "rule": "chrono_short_slot_guard",
            "severity": "warning",
            "message": "Créneau Chrono < 60 min détecté : privilégiez des plages franches >= 60 min.",
        })
    active_per_day = [sum(1 for p in programs if (p["days_mask"] & (1 << d)) and p["stop_slot"] > p["start_slot"]) for d in range(7)]
    if any(cnt > 3 for cnt in active_per_day):
        findings.append({
            "rule": "chrono_excessive_starts",
            "severity": "warning",
            "message": "Plus de 3 plages Chrono actives sur une même journée : risque d'usure bougie.",
        })
    return {
        "status": "ok",
        "read_only": True,
        "temp_sensor_mode": sensor_mode,
        "programs": programs,
        "findings": findings,
    }


def _read_stored_thermal_payload(conn: Any, mode: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    rows = conn.execute("SELECT model_type, params_json FROM thermal_model").fetchall()
    by_type = {str(r["model_type"]): json.loads(r["params_json"]) for r in rows}
    salon = next((v for k, v in by_type.items() if k.startswith("salon")), {})
    sx = next((v for k, v in by_type.items() if k.startswith("zone_sx")), {})
    dx = next((v for k, v in by_type.items() if k.startswith("zone_dx")), {})
    if not salon:
        t15 = conn.execute("SELECT COUNT(*) FROM telemetry_15m").fetchone()[0]
        if int(t15) >= 12:
            res = calibrate_and_store_thermal_models(conn=conn, mode=mode)
            salon = res["salon_model"]
            bal = res["zones_balancing"]
            return salon, bal["sx"], bal["dx"]
    return salon, sx, dx


def _load_zones_sync() -> dict[str, Any]:
    mode = get_active_mode()
    latest = get_latest_telemetry(mode)
    conn = get_db(mode)
    try:
        salon, sx, dx = _read_stored_thermal_payload(conn, mode)
    finally:
        conn.close()

    bal_cached = get_cached_thermal_summary().get("zones_balancing") or {}
    sx_rate = sx.get("rate_c_per_h")
    dx_rate = dx.get("rate_c_per_h")
    ratio = bal_cached.get("delivery_ratio_sx_dx")
    if ratio is None and sx_rate and dx_rate:
        ratio = round(float(sx_rate) / max(0.05, float(dx_rate)), 2)
    rec_offset = int(bal_cached.get("recommended_duct_offset") or 0)
    if ratio is not None and rec_offset == 0 and abs(ratio - 1.0) >= 0.15:
        rec_offset = max(-4, min(4, int(round(4.0 * (ratio - 1.0)))))

    zones = [
        {
            "zone": "Salon",
            "temp_c": latest.get("temp_ambient"),
            "setpoint_c": latest.get("temp_amb_setpoint"),
            "fan_speed": latest.get("vent_front_actual"),
            "tau_h": salon.get("tau_slow_h"),
            "rate_c_per_h": None,
        },
        {
            "zone": "SX",
            "temp_c": latest.get("duct_left_temp"),
            "setpoint_c": latest.get("duct_left_setpoint"),
            "fan_speed": latest.get("duct_left_actual"),
            "tau_h": sx.get("tau_h"),
            "rate_c_per_h": sx_rate,
        },
        {
            "zone": "DX",
            "temp_c": latest.get("duct_right_temp"),
            "setpoint_c": latest.get("duct_right_setpoint"),
            "fan_speed": latest.get("duct_right_actual"),
            "tau_h": dx.get("tau_h"),
            "rate_c_per_h": dx_rate,
        },
    ]
    return {
        "status": "ok",
        "read_only": True,
        "salon_model": salon,
        "zones": zones,
        "delivery_ratio_sx_dx": ratio,
        "recommended_duct_offset": rec_offset,
        "balancing_advice": bal_cached.get("balancing_advice") or "Équilibrage SX/DX prêt.",
        "open_window": get_cached_thermal_summary().get("open_window") or {"detected": False},
        "menu_guides": list(NOBIS_MENU_REFERENCE_CARDS),
    }


def _recalibrate_thermal_sync() -> dict[str, Any]:
    res = calibrate_and_store_thermal_models()
    return {
        "status": "ok",
        "read_only": True,
        "salon_model": res["salon_model"],
        "zones_balancing": res["zones_balancing"],
    }


@router.get("/cards")
async def api_advisor_cards():
    """Retourne les cartes prioritaires du copilote (100 % lecture seule)."""
    return await asyncio.to_thread(_load_advisor_cards_sync)


@router.post("/cards/{card_id}/action")
async def api_advisor_card_action(card_id: _CardIdPath, payload: AdvisorCardActionPayload):
    """Enregistre la validation ou le masquage 7 j d'une carte conseil dans advice_events."""
    return await asyncio.to_thread(_record_card_action_sync, card_id, payload.status, payload.notes)


@router.get("/chrono-audit")
async def api_advisor_chrono_audit():
    """Retourne l'audit des programmes Chrono P1..P4 sans écriture automatique."""
    return await asyncio.to_thread(_load_chrono_audit_sync)


def _simulate_what_if_sync(payload: AdvisorWhatIfPayload) -> dict[str, Any]:
    mode = get_active_mode()
    settings = get_settings_dict()
    batch_state = get_pellet_batch_state()
    k_val = max(0.75, min(1.35, float(batch_state.get("k_intrinsic", 1.0))))
    try:
        bag_price = max(1.0, float(settings.get("pellet_bag_price_eur") or 5.78))
    except (ValueError, TypeError):
        bag_price = 5.78

    t_summary = get_cached_thermal_summary()
    h_eff = float((t_summary.get("salon_model") or {}).get("h_eff_w_k") or 154.0)
    if h_eff <= 20.0:
        conn = get_db(mode)
        try:
            row = conn.execute(
                "SELECT h_eff_w_k FROM thermal_model WHERE h_eff_w_k IS NOT NULL ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            h_eff = float(row["h_eff_w_k"]) if row else 154.0
        finally:
            conn.close()

    f_means = weather_service.last_weather.get("forecast_daily_means") or []
    t_ext = sum(float(x) for x in f_means[:7]) / len(f_means[:7]) if f_means else float(weather_service.last_weather.get("weather_temp_ext") or 7.0)
    t_target = max(15.0, min(25.0, 20.0 + float(payload.setpoint_delta_c)))
    mode_cfg = {
        "chrono": (0.78, 2.0, 91.0, 11.0),
        "p0_continuous": (1.00, 0.4, 96.0, 14.0),
        "comfort_clima": (0.84, 3.2, 87.0, 9.5),
    }
    mode_factor, ign_per_day, base_comfort, active_h = mode_cfg[payload.mode]
    fan_eff = 0.85 if payload.fan_front_speed == 0 else (0.886 if payload.fan_front_speed >= 4 else 0.87)

    heat_w = max(400.0, h_eff * max(2.0, t_target - t_ext) * mode_factor)
    kwh_th_day = (heat_w * 24.0) / 1000.0
    kg_day = ((kwh_th_day / (4.8 * fan_eff)) + ign_per_day * 0.20) * k_val
    pellets_kg_week = round(kg_day * 7.0, 1)
    cost_eur_week = round((pellets_kg_week / 15.0) * bag_price, 2)
    fan_w = 0.0 if payload.fan_front_speed == 0 else (8.0 + 3.0 * min(7, payload.fan_front_speed))
    elec_kwh_day = round((ign_per_day * 0.14 * 0.315) + (active_h * (0.032 + fan_w / 1000.0)) + ((24.0 - active_h) * 0.0025), 2)
    comfort_pct = round(max(55.0, min(99.0, base_comfort - (1.5 if payload.fan_front_speed == 0 else 0.0))), 1)

    return {
        "status": "ok",
        "read_only": True,
        "inputs": payload.model_dump(),
        "gauges": {
            "pellets_kg_week": pellets_kg_week,
            "cost_eur_week": cost_eur_week,
            "ignitions_per_day": round(ign_per_day, 1),
            "elec_kwh_day": elec_kwh_day,
            "comfort_pct": comfort_pct,
        },
    }


@router.post("/what-if")
async def api_advisor_what_if(payload: AdvisorWhatIfPayload):
    """Simulateur thermique interactif « Et si… » 100 % lecture seule."""
    return await asyncio.to_thread(_simulate_what_if_sync, payload)


def _load_energy_legal_sync() -> dict[str, Any]:
    mode = get_active_mode()
    settings = get_settings_dict()
    hp, sec, _ = _read_advisor_sys_context()
    tempo_st = tempo_service.get_cached_state()
    tempo_color = str(tempo_st.get("today_color") or "BLUE")
    batch_state = get_pellet_batch_state()

    conn = get_db(mode)
    try:
        rollup_daily_summary(conn)
        conn.commit()
        savings = compute_cumulative_savings(conn, sec, settings, tempo_color=tempo_color)
        bag_price = float(settings.get("pellet_bag_price_eur") or 5.78)
        batches = compare_pellet_batches(conn, batch_state, default_bag_price=bag_price)
        events = [dict(r) for r in conn.execute("SELECT * FROM maintenance_events ORDER BY ts_utc DESC LIMIT 50").fetchall()]
        kg_sweep = compute_kg_since_last_event(conn, "stove", ("sweep",))
        latest_c = conn.execute("SELECT cat_service_hours FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
        cat_h = float(latest_c["cat_service_hours"]) if (latest_c and latest_c["cat_service_hours"] is not None) else 1420.0
    finally:
        conn.close()

    legal = evaluate_legal_compliance(events, hp, sec, kg_sweep, cat_h)
    pac_timeline = build_pac_hourly_arbitrage_7d(
        weather_service.last_weather.get("hourly") or {},
        sec,
        savings["nobis"]["eur_per_kwh_th"],
        tempo_state=tempo_st,
    )
    return {
        "status": "ok",
        "read_only": True,
        "arbitrage": savings,
        "pac_hourly_7d": pac_timeline,
        "tempo": tempo_st,
        "pellet_batches": batches,
        "legal_compliance": legal,
        "maintenance_events": events,
    }


@router.get("/zones")
async def api_advisor_zones():
    """Retourne la vue multi-zones Salon/SX/DX, l'inertie 2R2C et les fiches chemins menus Nobis A10."""
    return await asyncio.to_thread(_load_zones_sync)


@router.post("/recalibrate-thermal")
async def api_advisor_recalibrate_thermal():
    """Recalibre à la demande les modèles 2R2C Salon et 3 zones SX/DX (100 % lecture seule)."""
    return await asyncio.to_thread(_recalibrate_thermal_sync)


@router.get("/energy-legal")
async def api_advisor_energy_legal():
    """Retourne l'arbitrage énergie secondaire, le comparatif lots et le carnet légal unifié."""
    return await asyncio.to_thread(_load_energy_legal_sync)


def _load_health_sync() -> dict[str, Any]:
    mode = get_active_mode()
    conn = get_db(mode)
    try:
        res = evaluate_and_persist_predictive_health(conn=conn, mode=mode)
        baselines = [dict(r) for r in conn.execute("SELECT * FROM health_baselines ORDER BY metric_name ASC").fetchall()]
    finally:
        conn.close()
    return {
        "status": "ok",
        "read_only": True,
        "overall_state": res.get("overall_state", "OK"),
        "k_aero": res.get("k_aero"),
        "baseline_kaero": res.get("baseline_kaero"),
        "wind_quad_coeff": res.get("wind_quad_coeff"),
        "min_rul_days": res.get("min_rul_days"),
        "rul_kaero_days": res.get("rul_kaero_days"),
        "rul_tfumes_days": res.get("rul_tfumes_days"),
        "siegert": res.get("siegert"),
        "sensor_glitches_24h": res.get("sensor_glitches_24h", 0),
        "calm_days_count": res.get("calm_days_count", 0),
        "storm_days_masked": res.get("storm_days_masked", 0),
        "maintenance_id": res.get("maintenance_id", 0),
        "precursors": res.get("precursors", []),
        "baselines": baselines,
    }


@router.get("/health")
async def api_advisor_health():
    """Retourne la supervision prédictive Lot 4 (K_aero, Siegert, RUL Theil-Sen, 6 familles AL02..AL18)."""
    return await asyncio.to_thread(_load_health_sync)
