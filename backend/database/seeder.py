"""Seeder simulation 30j + 6 jeux de validation déterministes sur jumeau 2R2C 1 °C (round)."""
from datetime import datetime, timedelta
import json
import math
import random
from typing import Any

from config import HOPPER_CAPACITY_KG, STOVE_STATES, TELEMETRY_COLUMNS
from database.connection import get_db, rollup_telemetry_15m
from database.logs import db_log


def _build_seed_row(
    dt: datetime,
    state: int,
    p_actual: int,
    twin_out: dict[str, Any],
    ext_temp: float,
    humidity: float,
    wind_kmh: float,
    solar_wm2: float,
    daily_kg: float,
    v_sx: int,
    v_dx: int,
) -> dict[str, Any]:
    vent_front_act = min(8, max(2, p_actual + 1)) if state == 5 and p_actual > 0 else 0
    raw_buf = {
        "0": twin_out["temp_probe_k"],
        "2": twin_out["temp_fumes"],
        "8": state,
        "11": p_actual,
        "16": vent_front_act,
        "22": 64,
        "28": int(round(twin_out["duct_right_temp"] * 2)),
        "29": int(round(twin_out["duct_left_temp"] * 2)),
        "31": v_dx,
        "32": v_sx,
        "34": 0,
        "37": int(round(twin_out["depression_pa"] * 10.0)),
        "40": 0,
        "47": int(round(twin_out["exhaust_rpm"] / 10.0)),
        "70": 0,
        "71": 0,
        "103": twin_out["temp_ambient"],
        "105": 18479,
        "107": 2,
        "115": 64 if twin_out["popup_pellet_empty"] else 0,
        "232": 85 if state == 5 else 170,
        "33120": max(1, p_actual),
        "33122": 20,
        "33124": 20,
        "33126": 20,
        "33128": 1,
        "33132": 8,
        "33134": v_dx,
        "33136": v_sx,
        "33154": 0,
        "33162": 0,
        "34048": dt.hour,
        "34049": dt.minute,
        "34050": dt.day,
        "34051": dt.month,
        "34052": dt.year - 2000,
        "34053": dt.isoweekday(),
    }
    cols = [c for c in TELEMETRY_COLUMNS if c != "id"]
    row: dict[str, Any] = {c: None for c in cols}
    row.update({
        "timestamp": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "epoch": int(dt.timestamp()),
        "comm_mode": "simulation",
        "status_code": state,
        "status_label": STOVE_STATES.get(state, "TRAVAIL"),
        "status_managed": 85 if state == 5 else 170,
        "alarm_code": 0,
        "alarm_label": "Aucune (____)",
        "blackout_popup": 0,
        "popup_flags": 64 if twin_out["popup_pellet_empty"] else 0,
        "popup_door_open": 0,
        "popup_pellet_empty": twin_out["popup_pellet_empty"],
        "popup_pellet_open": 0,
        "popup_pa_fault": 0,
        "popup_tcj_fault": 0,
        "popup_tck_fault": 0,
        "temp_ambient": twin_out["temp_ambient"],
        "temp_amb_setpoint": 20.0,
        "temp_fumes": twin_out["temp_fumes"],
        "temp_probe_k": twin_out["temp_probe_k"],
        "exhaust_rpm": twin_out["exhaust_rpm"],
        "depression_pa": twin_out["depression_pa"],
        "glow_plug_on": 0,
        "power_level": 4,
        "power_actual": p_actual,
        "fun_auto_set": 1,
        "standby_enabled": 0,
        "fun_pwf_set": 0,
        "set_silece_set": 0,
        "fan_front_speed": 8,
        "vent_front_actual": vent_front_act,
        "duct_left_temp": twin_out["duct_left_temp"],
        "duct_left_setpoint": 20.0,
        "duct_left_speed": v_sx,
        "duct_left_actual": v_sx,
        "duct_right_temp": twin_out["duct_right_temp"],
        "duct_right_setpoint": 20.0,
        "duct_right_speed": v_dx,
        "duct_right_actual": v_dx,
        "thermostat_flags": 64,
        "thermostat_main": 0,
        "thermostat_dx": 0,
        "thermostat_sx": 0,
        "enable_mask_105": 18479,
        "enable_mask_107": 2,
        "chrono_week_enable": 0,
        "chrono_p1_start": 48,
        "chrono_p1_stop": 63,
        "chrono_p1_days": 127,
        "chrono_p1_power": 7,
        "chrono_p1_temp": 19.0,
        "chrono_p2_start": 126,
        "chrono_p2_stop": 138,
        "chrono_p2_days": 127,
        "chrono_p2_power": 7,
        "chrono_p2_temp": 19.0,
        "chrono_p3_start": 144,
        "chrono_p3_stop": 144,
        "chrono_p3_days": 0,
        "chrono_p3_power": 7,
        "chrono_p3_temp": 20.0,
        "chrono_p4_start": 144,
        "chrono_p4_stop": 144,
        "chrono_p4_days": 0,
        "chrono_p4_power": 7,
        "chrono_p4_temp": 20.0,
        "stove_clock_str": dt.strftime("%H:%M %d/%m/%Y"),
        "pellet_rate_kgh": twin_out["pellet_rate_kgh"],
        "pellet_step_kg": twin_out["pellet_step_kg"],
        "useful_power_w": twin_out["useful_power_w"],
        "pellet_hopper_pct": twin_out["pellet_hopper_pct"],
        "pellet_daily_kg": round(daily_kg, 3),
        "trim_pellet_pct": 0,
        "trim_exhaust_pct": 0,
        "cat_service_hours": 1420.0,
        "total_work_hours": 2840.0,
        "ignitions_count": 612,
        "weather_temp_ext": ext_temp,
        "weather_humidity": humidity,
        "weather_wind_kmh": wind_kmh,
        "weather_gusts_kmh": round(wind_kmh * 1.45, 1),
        "weather_solar_wm2": solar_wm2,
        "weather_solar_tilted_wm2": round(solar_wm2 * 0.72, 1),
        "sensor_glitch_mask": 0,
        "runway_days_est": 15.0,
        "flame_delta_avg": 0.0,
        "dep_delta_avg": 0.0,
        "raw_buffer_json": json.dumps(raw_buf),
    })
    return row


def seed_simulation_db_if_empty() -> None:
    """Peuple la base simulation avec 30 jours d'historique 2R2C + telemetry_15m si vide."""
    from telemetry.digital_twin import DigitalTwin2R2C

    conn = get_db("simulation")
    try:
        count = conn.execute("SELECT COUNT(*) as c FROM telemetry").fetchone()["c"]
        if count > 0:
            return

        now = datetime.now()
        timestamps: list[datetime] = []
        t_cursor = now - timedelta(days=30)
        cutoff_high_res = now - timedelta(hours=24)
        while t_cursor < cutoff_high_res:
            timestamps.append(t_cursor)
            t_cursor += timedelta(minutes=15)
        while t_cursor <= now:
            timestamps.append(t_cursor)
            t_cursor += timedelta(minutes=2)

        twin = DigitalTwin2R2C(sensor_mode="round", t_sec_setback_c=17.0)
        daily_kg = 0.0
        last_day = timestamps[0].day
        prev_state = 0
        cols = [c for c in TELEMETRY_COLUMNS if c != "id"]
        placeholders = ", ".join(["?"] * len(cols))
        batch_rows: list[tuple[Any, ...]] = []

        for dt in timestamps:
            if dt.day != last_day:
                daily_kg = 0.0
                last_day = dt.day
            hour_dec = dt.hour + dt.minute / 60.0
            day_offset = (now - dt).total_seconds() / 86400.0
            ext_temp = round(7.5 + 4.0 * math.sin((hour_dec - 9.0) * math.pi / 12.0) + 2.5 * math.sin(day_offset * 0.4), 1)
            humidity = round(max(45.0, min(96.0, 78.0 - 15.0 * math.sin((hour_dec - 9.0) * math.pi / 12.0))), 1)
            wind_kmh = round(max(4.0, 14.0 + 6.0 * math.sin(day_offset * 0.8)), 1)
            solar_wm2 = round(max(0.0, 320.0 * math.sin((hour_dec - 7.0) * math.pi / 10.0)), 1) if 7.0 <= hour_dec <= 17.0 else 0.0

            active_heat = (6.5 <= hour_dec <= 9.5) or (17.5 <= hour_dec <= 22.5)
            state = 5 if active_heat else 0
            p_actual = 4 if active_heat else 0
            dt_s = 900.0 if dt < cutoff_high_res else 120.0
            ign_pulse = state == 5 and prev_state != 5
            prev_state = state

            if twin.hopper_kg <= 4.2:
                twin.hopper_kg = 34.0
            twin_out = twin.step(
                status_code=state,
                power_actual=p_actual,
                t_ext=ext_temp,
                wind_kmh=wind_kmh,
                solar_wm2=solar_wm2,
                v_sx=4 if active_heat else 0,
                v_dx=4 if active_heat else 0,
                dt_s=dt_s,
                ignition_pulse=ign_pulse,
            )
            daily_kg += twin_out["pellet_step_kg"]
            row_dict = _build_seed_row(
                dt, state, p_actual, twin_out, ext_temp, humidity, wind_kmh, solar_wm2, daily_kg,
                4 if active_heat else 0, 4 if active_heat else 0,
            )
            batch_rows.append(tuple(row_dict[c] for c in cols))

        conn.executemany(f"INSERT INTO telemetry ({', '.join(cols)}) VALUES ({placeholders})", batch_rows)
        demo_registers = {
            "power_level": 4.0,
            "fun_auto_set": 1.0,
            "temp_amb_setpoint": 20.0,
            "fan_front_speed": 8.0,
            "duct_left_setpoint": 20.0,
            "duct_right_setpoint": 20.0,
            "chrono_p1_start_set": 48.0,
            "chrono_p1_stop_set": 63.0,
            "chrono_p1_days_mask": 127.0,
            "chrono_p1_power_set": 5.0,
            "chrono_p1_temperature_set": 20.0,
            "chrono_p1_tcanr_set": 20.0,
            "chrono_p1_tcanl_set": 20.0,
            "chrono_p2_start_set": 111.0,
            "chrono_p2_stop_set": 135.0,
            "chrono_p2_days_mask": 127.0,
            "chrono_p2_power_set": 5.0,
            "chrono_p2_temperature_set": 20.0,
            "chrono_p2_tcanr_set": 20.0,
            "chrono_p2_tcanl_set": 20.0,
            "cat_service_hours": 1420.0,
        }
        now_iso = now.isoformat(timespec="seconds")
        for rk, rval in demo_registers.items():
            conn.execute(
                "UPDATE registers_catalog SET current_val = ?, updated_at = ? WHERE reg_key = ?",
                (rval, now_iso, rk),
            )
        rollup_telemetry_15m(conn, since_epoch=0, until_epoch=int(now.timestamp()) + 900)
        from analytics.forecast import rollup_daily_summary

        rollup_daily_summary(conn)
        conn.commit()
    finally:
        conn.close()
    db_log(
        "INFO",
        "SEEDER",
        f"Base simulation initialisée avec {len(batch_rows)} points 2R2C (réservoir {int(HOPPER_CAPACITY_KG)} kg).",
        "simulation",
    )


def _compute_twin_schedule_and_power(
    twin: Any,
    day_idx: int,
    step_idx: int,
    hour_dec: float,
    t_ext: float,
    midseason_cycling: bool,
    secondary_setback: bool,
) -> tuple[bool, int]:
    """Détermine l'état actif et le palier de puissance P0..P7 régulant autour de 20 °C."""
    if secondary_setback and day_idx in (8, 9, 21, 22, 34, 35):
        return (False, 0)
    morning_ok = (5.5 <= hour_dec <= 10.5) if t_ext < 0.0 else (6.0 <= hour_dec <= 9.0)
    evening_ok = (16.0 <= hour_dec <= 22.5) if t_ext < 0.0 else (17.0 <= hour_dec <= 22.0)
    active = morning_ok or evening_ok
    if midseason_cycling and active and (step_idx % 4 == 0):
        active = False
    if not active:
        return (False, 0)
    if float(twin.t_air) >= 20.5:
        return (True, 0)
    need = (20.2 - t_ext) * 0.20 + max(0.0, 20.0 - float(twin.t_air)) * 1.4
    return (True, max(1, min(7, int(round(need)))))


def _run_twin_scenario(
    *,
    days: int,
    seed: int,
    base_t_ext: float,
    cold_wave: bool = False,
    fouling_storm: bool = False,
    imbalance_zones: bool = False,
    midseason_cycling: bool = False,
    secondary_setback: bool = False,
) -> list[dict[str, Any]]:
    from telemetry.digital_twin import DigitalTwin2R2C, FaultInjector

    rng = random.Random(seed)
    twin = DigitalTwin2R2C(
        sensor_mode="round",
        t_sec_setback_c=17.5 if secondary_setback else None,
    )
    start_dt = datetime(2026, 11, 1, 0, 0, 0)
    steps = days * 96
    rows: list[dict[str, Any]] = []
    prev_state = 0

    for step_idx in range(steps):
        day_idx = step_idx // 96
        hour_dec = (step_idx % 96) / 4.0
        dt = start_dt + timedelta(minutes=15 * step_idx)

        t_ext = base_t_ext + 3.5 * math.sin((hour_dec - 8.5) * math.pi / 12.0) + rng.uniform(-0.3, 0.3)
        if cold_wave and 75 <= day_idx <= 92:
            t_ext -= 11.0
        wind = max(3.0, 12.0 + 7.0 * math.sin(day_idx * 0.45) + rng.uniform(-1.0, 1.0))
        storm = 58.0 if (fouling_storm and day_idx in (20, 42, 65) and 6.0 <= hour_dec <= 22.0) else 0.0
        solar = max(0.0, 360.0 * math.sin((hour_dec - 7.0) * math.pi / 10.0)) if 7.0 <= hour_dec <= 17.0 else 0.0

        active, p_actual = _compute_twin_schedule_and_power(
            twin, day_idx, step_idx, hour_dec, t_ext, midseason_cycling, secondary_setback
        )
        state = 5 if active else 0
        v_sx = (5 if imbalance_zones else 4) if active else 0
        v_dx = (5 if imbalance_zones else 4) if active else 0

        flt = FaultInjector(
            fouling_kaero_gain=(0.012 * day_idx) if fouling_storm else 0.0,
            fouling_tfumes_delta_c=(0.7 * day_idx) if fouling_storm else 0.0,
            storm_gust_kmh=storm,
            k_true_override=0.92 if (days >= 100 and day_idx >= 60) else 1.08 if days >= 100 else None,
        )
        if twin.hopper_kg <= 4.2:
            twin.hopper_kg = 34.2
        out = twin.step(
            status_code=state,
            power_actual=p_actual,
            t_ext=round(t_ext, 1),
            wind_kmh=round(wind, 1),
            solar_wm2=round(solar, 1),
            v_sx=v_sx,
            v_dx=v_dx,
            dt_s=900.0,
            ignition_pulse=(state == 5 and prev_state != 5),
            faults=flt,
        )
        prev_state = state
        rows.append({
            "bucket_utc": int(dt.timestamp()),
            "day_idx": day_idx,
            "t_ext": round(t_ext, 1),
            "wind_kmh": round(max(wind, storm), 1),
            "solar_wm2": round(solar, 1),
            "status_code": state,
            "power_actual": p_actual,
            "v_sx": v_sx,
            "v_dx": v_dx,
            **out,
        })
    return rows


def seed_winter_180d(seed: int = 42) -> list[dict[str, Any]]:
    """Jeu déterministe 180 j incluant vague de froid J75-J92 et saut de densité de lot."""
    return _run_twin_scenario(days=180, seed=seed, base_t_ext=5.5, cold_wave=True)


def seed_fouling_storm_80d(seed: int = 43) -> list[dict[str, Any]]:
    """Jeu déterministe 80 j incluant encrassement progressif et 3 tempêtes coaxiales."""
    return _run_twin_scenario(days=80, seed=seed, base_t_ext=6.5, fouling_storm=True)


def seed_3zone_imbalance_45d(seed: int = 44) -> list[dict[str, Any]]:
    """Jeu déterministe 45 j avec déséquilibre canalisations SX vs DX."""
    return _run_twin_scenario(days=45, seed=seed, base_t_ext=7.0, imbalance_zones=True)


def seed_cold_start_5d(seed: int = 45) -> list[dict[str, Any]]:
    """Jeu déterministe 5 j de démarrage à froid."""
    return _run_twin_scenario(days=5, seed=seed, base_t_ext=4.0)


def seed_midseason_cycling_1c(seed: int = 46) -> list[dict[str, Any]]:
    """Jeu déterministe mi-saison (11 °C) illustrant le cyclage sur sondes 1 °C."""
    return _run_twin_scenario(days=30, seed=seed, base_t_ext=11.0, midseason_cycling=True)


def seed_secondary_setback_45d(seed: int = 47) -> list[dict[str, Any]]:
    """Jeu déterministe 45 j avec réduit nocturne du chauffage secondaire à 17,5 °C."""
    return _run_twin_scenario(days=45, seed=seed, base_t_ext=3.0, secondary_setback=True)
