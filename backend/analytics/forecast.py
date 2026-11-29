"""Prévisions de consommation (DJU COSTIC, Huber-Ridge bayésien, WCP+ACI), daily_summary et gestion de lot."""
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
import statistics
import threading
import time
from typing import Any

import numpy as np
from scipy.optimize import least_squares

from database import get_active_mode, get_db, get_settings_dict, get_sys_db
from src.calibration.nobis_calibration import compute_useful_power_w

logger = logging.getLogger("nobis.analytics")

BATCH_MIN_EVAL_MINUTES: float = 180.0     # 3 heures cumulées en TRAVAIL stabilisé avant proposition
BATCH_MIN_CYCLES: int = 4                 # Minimum 4 cycles d'allumage distincts
STABILIZATION_WARMUP_S: int = 1200        # Exclusion des 20 premières minutes en TRAVAIL (inertie fonte/vermiculite)
NOBIS_TRIM_MIN: int = -5                  # Limite basse officielle menu MÉLANGE P/A (-5%)
NOBIS_TRIM_MAX: int = 5                   # Limite haute officielle menu MÉLANGE P/A (+5%)

DEFAULT_H_EFF_W_K: float = 163.0
_PRIOR_LAMBDA_DIAG = np.array([2.0, 1.5, 2.5, 10.0, 200.0, 4.0, 2.0, 2.0], dtype=float)
_DECAY_RHO: float = 0.985
_WCP_DECAY: float = 0.95
_ACI_ALPHA_TARGET: float = 0.10
_ACI_GAMMA: float = 0.04

_forecast_cache_lock = threading.RLock()
_forecast_cache: dict[str, Any] = {
    "weights": None,
    "residuals": [],
    "alpha_aci": _ACI_ALPHA_TARGET,
    "n_valid_days": 0,
    "k_intrinsic": 1.0,
    "h_eff_w_k": DEFAULT_H_EFF_W_K,
    "next_day_p50_kg": None,
    "updated_at": 0,
}


def clamp_nobis_trim(val: float) -> int:
    """Force toute valeur de tarage dans la plage officielle Nobis [-5%, +5%]."""
    return max(NOBIS_TRIM_MIN, min(NOBIS_TRIM_MAX, int(round(val))))


def get_pellet_batch_state() -> dict[str, Any]:
    """Récupère l'état du lot de granulés et la boucle gravimétrique depuis settings."""
    defaults: dict[str, Any] = {
        "raz_epoch": 0,
        "raz_timestamp": "Initialisation",
        "pellet_brand": "Lot Standard DINplus / ENplus A1",
        "baseline_rpm_per_pa": None,
        "last_applied_epoch": 0,
        "batch_id": 1,
        "k_intrinsic": 1.0,
        "anchor_active": False,
        "bags_added_kg_since_anchor": 0.0,
        "imq_trim_kg_since_anchor": 0.0,
        "batch_changed_since_anchor": False,
        "last_anchor_epoch": 0,
    }
    raw = get_settings_dict().get("pellet_batch_state")
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return {**defaults, **loaded}
        except Exception as exc:
            logger.debug("pellet_batch_state JSON invalide: %s", exc)
    return defaults


def save_pellet_batch_state(state: dict[str, Any]) -> None:
    """Sauvegarde l'état du lot de granulés dans settings et rafraîchit k_intrinsic en cache."""
    conn = get_sys_db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('pellet_batch_state', ?)",
            (json.dumps(state),),
        )
        conn.commit()
    finally:
        conn.close()
    with _forecast_cache_lock:
        _forecast_cache["k_intrinsic"] = max(0.75, min(1.35, float(state.get("k_intrinsic", 1.0))))


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Calcule un centile (ex: P90 avec pct=0.90) sans dépendance externe."""
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * pct
    f = int(k)
    c = min(len(sorted_vals) - 1, f + 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def compute_costic_dju(t_min: float, t_max: float, base_s: float = 18.0) -> float:
    """Calcule les Degrés-Jours Unifiés selon la méthode professionnelle COSTIC (OPERAT/CCTG)."""
    lo = min(float(t_min), float(t_max))
    hi = max(float(t_min), float(t_max))
    s = float(base_s)
    if lo >= s:
        return 0.0
    if hi <= s:
        return round(s - 0.5 * (lo + hi), 4)
    span = max(1e-6, hi - lo)
    ratio = (s - lo) / span
    return round((s - lo) * (0.08 + 0.42 * ratio), 4)


def compute_chrono_scheduled_hours(regs_or_row: dict[str, Any], isoweekday: int) -> float:
    """Estime la durée journalière programmée H_chrono (heures) sur P1..P4 pour un jour ISO 1..7."""
    if not regs_or_row:
        return 8.0
    if "chrono_week_enable_set" in regs_or_row:
        raw_en = regs_or_row["chrono_week_enable_set"]
        en_val = raw_en.get("current_val", 0) if isinstance(raw_en, dict) else raw_en
    else:
        en_val = regs_or_row.get("chrono_week_enable", 0)
    if int(float(en_val or 0)) != 1:
        return 8.0

    day_bit = 1 << max(0, min(6, int(isoweekday) - 1))
    slots: set[int] = set()
    for idx in range(1, 5):
        mask = _read_reg_num(regs_or_row, f"chrono_p{idx}_days_mask", f"chrono_p{idx}_days", 0)
        if not (int(mask) & day_bit):
            continue
        start_s = int(_read_reg_num(regs_or_row, f"chrono_p{idx}_start_set", f"chrono_p{idx}_start", 144))
        stop_s = int(_read_reg_num(regs_or_row, f"chrono_p{idx}_stop_set", f"chrono_p{idx}_stop", 144))
        if 0 <= start_s < stop_s <= 144:
            slots.update(range(start_s, stop_s))
    return round(len(slots) / 6.0, 2)


def _read_reg_num(src: dict[str, Any], key_a: str, key_b: str, default: float) -> float:
    val = src.get(key_a)
    if isinstance(val, dict):
        return float(val.get("current_val", default) or default)
    if val is not None:
        return float(val)
    alt = src.get(key_b)
    if isinstance(alt, dict):
        return float(alt.get("current_val", default) or default)
    return float(alt) if alt is not None else default


def build_physical_prior_w0(h_eff_w_k: float | None = None) -> np.ndarray:
    """Construit le vecteur prior physique w0 (dérivé de H_eff du modèle thermique si disponible)."""
    h_eff = float(h_eff_w_k) if (h_eff_w_k is not None and h_eff_w_k > 20.0) else DEFAULT_H_EFF_W_K
    beta_dju = (24.0 * h_eff) / (1000.0 * 4.8 * 0.886)
    return np.array(
        [0.0, 0.80 * beta_dju, 0.20 * beta_dju, 0.0, 0.004, -0.06, 0.20, 0.10],
        dtype=float,
    )


def build_feature_row(row: dict[str, Any], prev_dju: float | None = None) -> np.ndarray:
    """Construit le vecteur explicatif x_d en R^8 pour un jour donné."""
    dju = float(row.get("dju_costic") or 0.0)
    dju_prev = dju if prev_dju is None else float(prev_dju)
    v_max = float(row.get("wind_max_kmh") if row.get("wind_max_kmh") is not None else 12.0)
    solar_mj = float(row.get("solar_mj_m2") if row.get("solar_mj_m2") is not None else 0.0)
    date_iso = str(row.get("date_iso") or "")
    is_we = 0.0
    if len(date_iso) >= 10:
        try:
            is_we = 1.0 if datetime.strptime(date_iso[:10], "%Y-%m-%d").isoweekday() >= 6 else 0.0
        except ValueError:
            is_we = 0.0
    h_chrono = float(row.get("chrono_sched_h") if row.get("chrono_sched_h") is not None else 8.0)
    return np.array(
        [1.0, dju, dju_prev, v_max, v_max * dju, solar_mj, is_we, h_chrono],
        dtype=float,
    )


def _load_manual_secondary_overrides() -> dict[str, bool]:
    raw = get_settings_dict().get("manual_secondary_overrides")
    if not raw:
        return {}
    try:
        items = json.loads(raw)
        if isinstance(items, dict):
            return {str(k)[:10]: bool(v) for k, v in items.items()}
        if isinstance(items, list):
            return {str(x)[:10]: True for x in items}
    except (ValueError, TypeError):
        return {}
    return {}


def _save_manual_secondary_overrides(overrides: dict[str, bool]) -> None:
    sconn = get_sys_db()
    try:
        clean = {str(k)[:10]: bool(v) for k, v in sorted(overrides.items())}
        sconn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('manual_secondary_overrides', ?)",
            (json.dumps(clean),),
        )
        sconn.commit()
    finally:
        sconn.close()


def _estimate_step_elec_kwh(status_code: int, power_actual: int, dt_h: float) -> float:
    if status_code in (2, 3, 4):
        return 0.315 * dt_h
    if status_code == 5:
        p_w = 11.07 + 50.19 * (max(0, min(8, power_actual)) / 7.0)
        return (p_w / 1000.0) * dt_h
    return 0.0025 * dt_h


def _aggregate_daily_telemetry_rows(
    date_iso: str,
    rows: list[Any],
    k_intrinsic: float,
    batch_id: int,
    *,
    has_secondary: bool,
    manual_overrides: dict[str, bool],
    existing_override: int,
    existing_tempo: str | None,
    today_iso: str,
) -> tuple[Any, ...]:
    t_exts = [float(r["weather_temp_ext"]) for r in rows if r["weather_temp_ext"] is not None]
    t_min = min(t_exts) if t_exts else 8.0
    t_max = max(t_exts) if t_exts else 12.0
    t_mean = sum(t_exts) / len(t_exts) if t_exts else 10.0
    dju = compute_costic_dju(t_min, t_max, 18.0)

    winds = [float(r["weather_wind_kmh"]) for r in rows if r["weather_wind_kmh"] is not None]
    gusts = [float(r["weather_gusts_kmh"]) for r in rows if r["weather_gusts_kmh"] is not None]
    wind_mean = sum(winds) / len(winds) if winds else 10.0
    wind_max = max(winds + gusts) if (winds or gusts) else wind_mean

    solar_vals = [float(r["weather_solar_wm2"]) for r in rows if r["weather_solar_wm2"] is not None]
    kg_cal, kwh_useful, kwh_elec, active_h, ignitions, glitches = _accumulate_day_energy(rows)
    kg_raw = round(kg_cal / max(0.75, min(1.35, k_intrinsic)), 4)

    solar_mj_m2 = round((sum(solar_vals) / max(1, len(solar_vals))) * 0.0864, 3) if solar_vals else 0.0
    power_hours, med_tfumes, med_kaero = _summarize_power_buckets(rows)
    iso_wd = datetime.strptime(date_iso, "%Y-%m-%d").isoweekday()
    chrono_h = compute_chrono_scheduled_hours(dict(rows[-1]), iso_wd)

    auto_sec = 1 if (has_secondary and date_iso < today_iso and active_h < 2.0 and dju > 8.0) else 0
    if date_iso in manual_overrides:
        sec_override = 1 if manual_overrides[date_iso] else 0
    else:
        sec_override = 1 if (existing_override == 1 or auto_sec == 1) else 0

    return (
        date_iso,
        kg_raw,
        round(kg_cal, 4),
        round(kwh_useful, 3),
        round(kwh_elec, 4),
        round(dju, 4),
        round(t_min, 2),
        round(t_max, 2),
        round(t_mean, 2),
        solar_mj_m2,
        round(wind_max, 2),
        round(wind_mean, 2),
        round(active_h, 3),
        json.dumps(power_hours),
        ignitions,
        None,
        json.dumps(med_tfumes),
        json.dumps(med_kaero),
        glitches,
        chrono_h,
        existing_tempo,
        sec_override,
        batch_id,
    )


def _accumulate_day_energy(rows: list[Any]) -> tuple[float, float, float, float, int, int]:
    kg_cal = 0.0
    kwh_useful = 0.0
    kwh_elec = 0.0
    active_h = 0.0
    ignitions = 0
    glitches = 0
    prev_ep: int | None = None
    prev_st: int = 0
    max_daily_kg = 0.0

    for r in rows:
        ep = int(r["epoch"])
        dt_h = min(0.5, max(1.0 / 3600.0, (ep - prev_ep) / 3600.0)) if prev_ep is not None else 0.25
        prev_ep = ep
        st = int(r["status_code"] or 0)
        pwr = int(r["power_actual"] or 0)
        if st == 5:
            active_h += dt_h
        if st in (2, 3, 4, 5) and prev_st in (0, 7, 8, 9):
            ignitions += 1
        prev_st = st

        step_kg = float(r["pellet_step_kg"] or 0.0)
        if step_kg > 0.0:
            kg_cal += step_kg
        max_daily_kg = max(max_daily_kg, float(r["pellet_daily_kg"] or 0.0))
        u_w = r["useful_power_w"]
        p_w = float(u_w) if u_w is not None else compute_useful_power_w(st, pwr)
        kwh_useful += (p_w / 1000.0) * dt_h
        kwh_elec += _estimate_step_elec_kwh(st, pwr, dt_h)
        if int(r["sensor_glitch_mask"] or 0) > 0:
            glitches += 1

    if kg_cal <= 0.0 < max_daily_kg:
        kg_cal = max_daily_kg
    return kg_cal, kwh_useful, kwh_elec, active_h, ignitions, glitches


def _summarize_power_buckets(rows: list[Any]) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    tf_buckets: dict[int, list[float]] = {}
    ka_buckets: dict[int, list[float]] = {}
    p_counts: Counter[int] = Counter()
    prev_ep: int | None = None
    for r in rows:
        ep = int(r["epoch"])
        dt_h = min(0.5, max(1.0 / 3600.0, (ep - prev_ep) / 3600.0)) if prev_ep is not None else 0.25
        prev_ep = ep
        if int(r["status_code"] or 0) != 5:
            continue
        p = int(r["power_actual"] or 0)
        p_counts[p] += int(round(dt_h * 3600.0))
        tf = r["temp_fumes"]
        tf_valid = tf is not None and float(tf) < 32700.0
        if tf_valid:
            tf_buckets.setdefault(p, []).append(float(tf))
        dep = r["depression_pa"]
        rpm = r["exhaust_rpm"]
        if dep and rpm and tf_valid and float(dep) > 0.1 and (float(tf) + 273.15) > 200.0:
            ka = (float(rpm) ** 2) / (float(dep) * (float(tf) + 273.15))
            ka_buckets.setdefault(p, []).append(ka)

    power_hours = {f"P{k}": round(v / 3600.0, 2) for k, v in sorted(p_counts.items())}
    med_tf = {f"P{k}": round(statistics.median(v), 1) for k, v in sorted(tf_buckets.items()) if v}
    med_ka = {f"P{k}": round(statistics.median(v), 1) for k, v in sorted(ka_buckets.items()) if v}
    return power_hours, med_tf, med_ka


def rollup_daily_summary(
    conn: Any,
    *,
    mark_auto_secondary: bool = True,
    today_iso: str | None = None,
) -> int:
    """Consolide telemetry vers daily_summary (DJU COSTIC, énergie, électricité, secondary_override)."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_summary'"
    ).fetchone()
    if not has_table:
        return 0

    rows = conn.execute(
        """
        SELECT timestamp, epoch, status_code, power_actual, temp_fumes,
               exhaust_rpm, depression_pa, pellet_step_kg, pellet_daily_kg,
               useful_power_w, weather_temp_ext, weather_wind_kmh, weather_gusts_kmh,
               weather_solar_wm2, sensor_glitch_mask, chrono_week_enable,
               chrono_p1_start, chrono_p1_stop, chrono_p1_days,
               chrono_p2_start, chrono_p2_stop, chrono_p2_days,
               chrono_p3_start, chrono_p3_stop, chrono_p3_days,
               chrono_p4_start, chrono_p4_stop, chrono_p4_days
        FROM telemetry
        WHERE status_code != -1
        ORDER BY epoch ASC
        """
    ).fetchall()
    if not rows:
        return 0

    by_day: dict[str, list[Any]] = {}
    for row in rows:
        day_str = str(row["timestamp"] or "")[:10]
        if len(day_str) == 10:
            by_day.setdefault(day_str, []).append(row)

    existing = {
        r["date_iso"]: (int(r["secondary_override"] or 0), r["tempo_color"], r["batch_id"])
        for r in conn.execute("SELECT date_iso, secondary_override, tempo_color, batch_id FROM daily_summary").fetchall()
    }
    has_secondary = _has_secondary_heating() if mark_auto_secondary else False
    manual_overrides = _load_manual_secondary_overrides()
    batch_state = get_pellet_batch_state()
    k_val = float(batch_state.get("k_intrinsic", 1.0))
    batch_id = int(batch_state.get("batch_id") or 1)
    ref_today = today_iso or datetime.now().strftime("%Y-%m-%d")

    payload = [
        _aggregate_daily_telemetry_rows(
            day_str,
            day_rows,
            k_val,
            int(existing[day_str][2]) if (day_str < ref_today and day_str in existing and existing[day_str][2] is not None) else batch_id,
            has_secondary=has_secondary,
            manual_overrides=manual_overrides,
            existing_override=existing.get(day_str, (0, None, None))[0],
            existing_tempo=existing.get(day_str, (0, None, None))[1],
            today_iso=ref_today,
        )
        for day_str, day_rows in sorted(by_day.items())
    ]
    conn.executemany(
        """
        INSERT OR REPLACE INTO daily_summary (
            date_iso, kg_imq_raw, kg_calibrated, kwh_useful, kwh_elec_est,
            dju_costic, t_ext_min, t_ext_max, t_ext_mean, solar_mj_m2,
            wind_max_kmh, wind_mean_kmh, active_hours, power_hours_json,
            ignitions, median_ign_sec, med_tfumes_json, med_kaero_json,
            sensor_glitches_count, chrono_sched_h, tempo_color,
            secondary_override, batch_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    return len(payload)


def _has_secondary_heating() -> bool:
    try:
        sconn = get_sys_db()
        try:
            row = sconn.execute("SELECT energy_type FROM secondary_heating_profile WHERE id = 1").fetchone()
            return bool(row and str(row["energy_type"] or "none") != "none")
        finally:
            sconn.close()
    except Exception:
        return True


def set_manual_secondary_override(conn: Any, date_iso: str, enabled: bool) -> dict[str, Any]:
    """Active ou désactive manuellement le marqueur secondary_override pour une date ISO."""
    overrides = _load_manual_secondary_overrides()
    overrides[date_iso] = bool(enabled)
    _save_manual_secondary_overrides(overrides)

    flag = 1 if enabled else 0
    row = conn.execute("SELECT date_iso FROM daily_summary WHERE date_iso = ?", (date_iso,)).fetchone()
    if row:
        conn.execute("UPDATE daily_summary SET secondary_override = ? WHERE date_iso = ?", (flag, date_iso))
    else:
        conn.execute(
            "INSERT INTO daily_summary (date_iso, secondary_override) VALUES (?, ?)",
            (date_iso, flag),
        )
    conn.commit()
    return {"date_iso": date_iso, "secondary_override": flag}


def build_daily_rows_from_twin_seed(
    seed_rows: list[dict[str, Any]],
    *,
    has_secondary: bool = True,
) -> list[dict[str, Any]]:
    """Agrège des pas 15 min issus d'un seed du jumeau 2R2C vers le format daily_summary."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    for step in seed_rows:
        dt = datetime.fromtimestamp(int(step["bucket_utc"]))
        by_day.setdefault(dt.strftime("%Y-%m-%d"), []).append(step)

    daily: list[dict[str, Any]] = []
    for date_iso, steps in sorted(by_day.items()):
        t_exts = [float(s["t_ext"]) for s in steps]
        t_min, t_max = min(t_exts), max(t_exts)
        dju = compute_costic_dju(t_min, t_max, 18.0)
        winds = [float(s["wind_kmh"]) for s in steps]
        solar_wm2_avg = sum(float(s["solar_wm2"]) for s in steps) / max(1, len(steps))
        solar_mj_m2 = round(solar_wm2_avg * 0.0864, 3)

        kg_cal = sum(float(s["pellet_step_kg"]) for s in steps)
        # Normalisation IMQ brute depuis la masse calibrée du jumeau (saut k_true=1.08 -> 0.92 inclus)
        raw_sum = 0.0
        for s in steps:
            step_kg = float(s["pellet_step_kg"])
            rate = float(s["pellet_rate_kgh"])
            k_eff = 1.0
            if int(s["status_code"]) == 5 and rate > 0.1:
                from src.calibration.nobis_calibration import compute_pellet_rate_kg_h

                nom_rate = compute_pellet_rate_kg_h(5, int(s["power_actual"]), 0.0, 1.0)
                k_eff = max(0.75, min(1.35, rate / max(1e-6, nom_rate)))
            raw_sum += step_kg / k_eff

        active_h = sum(0.25 for s in steps if int(s["status_code"]) == 5)
        sec_override = 1 if (has_secondary and active_h < 2.0 and dju > 8.0) else 0
        daily.append({
            "date_iso": date_iso,
            "kg_imq_raw": round(raw_sum, 4),
            "kg_calibrated": round(kg_cal, 4),
            "dju_costic": round(dju, 4),
            "t_ext_min": round(t_min, 2),
            "t_ext_max": round(t_max, 2),
            "t_ext_mean": round(sum(t_exts) / len(t_exts), 2),
            "solar_mj_m2": solar_mj_m2,
            "wind_max_kmh": round(max(winds), 2),
            "wind_mean_kmh": round(sum(winds) / len(winds), 2),
            "active_hours": round(active_h, 2),
            "chrono_sched_h": 9.5 if t_min < 0.0 else 8.0,
            "secondary_override": sec_override,
        })
    return daily


def _extract_training_matrices(
    daily_rows: list[dict[str, Any]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    xs: list[np.ndarray] = []
    ys: list[float] = []
    ages: list[int] = []
    total = len(daily_rows)
    prev_dju: float | None = None

    for idx, row in enumerate(daily_rows):
        dju_cur = float(row.get("dju_costic") or 0.0)
        sec_flag = int(row.get("secondary_override") or 0)
        y_raw = row.get("kg_imq_raw")
        if sec_flag == 0 and y_raw is not None and float(y_raw) >= 0.0:
            xs.append(build_feature_row(row, prev_dju))
            ys.append(float(y_raw))
            ages.append(total - 1 - idx)
        prev_dju = dju_cur

    if not xs:
        return np.empty((0, 8), dtype=float), np.empty(0, dtype=float), np.empty(0, dtype=float)
    weights = np.power(_DECAY_RHO, np.asarray(ages, dtype=float))
    return np.vstack(xs), np.asarray(ys, dtype=float), weights


def fit_bayesian_huber_ridge(
    daily_rows: list[dict[str, Any]],
    *,
    h_eff_w_k: float | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Estime les 8 coefficients Huber-Ridge bayésiens centrés sur le prior physique w0."""
    w0 = build_physical_prior_w0(h_eff_w_k)
    X, y, time_w = _extract_training_matrices(daily_rows)
    n_valid = int(len(y))
    if n_valid < 3:
        return w0, {"method": "physical_prior", "n_valid_days": n_valid, "maturity": "Prior physique"}

    sqrt_wt = np.sqrt(time_w)
    sqrt_lam = np.sqrt(_PRIOR_LAMBDA_DIAG)

    def _residuals(w: np.ndarray) -> np.ndarray:
        data_res = sqrt_wt * (X @ w - y)
        prior_res = sqrt_lam * (w - w0)
        return np.concatenate([data_res, prior_res])

    try:
        res = least_squares(
            _residuals,
            w0,
            loss="huber",
            f_scale=1.35,
            max_nfev=200,
        )
        w_hat = np.asarray(res.x, dtype=float)
        method = "scipy_huber_ridge"
    except Exception:
        w_t = X.T * time_w
        lhs = w_t @ X + np.diag(_PRIOR_LAMBDA_DIAG)
        rhs = w_t @ y + (_PRIOR_LAMBDA_DIAG * w0)
        w_hat = np.linalg.solve(lhs, rhs)
        method = "numpy_ridge_fallback"

    maturity = f"Apprentissage J+{n_valid}" if n_valid < 14 else "Personnalisé"
    return w_hat, {"method": method, "n_valid_days": n_valid, "maturity": maturity}


def _weighted_conformal_quantile(residuals: list[float], alpha: float) -> float:
    """Quantile conforme pondéré de Barber et al. (2023) sur les m <= 60 derniers résidus absolus."""
    recent = [max(0.0, float(r)) for r in residuals[-60:]]
    m = len(recent)
    if m == 0:
        return 1.5
    weights = np.array([_WCP_DECAY ** (m - 1 - i) for i in range(m)], dtype=float)
    total_w = float(np.sum(weights)) + 1.0
    target_prob = max(0.01, min(0.99, 1.0 - alpha))

    order = np.argsort(np.asarray(recent, dtype=float))
    sorted_r = np.asarray(recent, dtype=float)[order]
    sorted_w = weights[order]
    cum_prob = np.cumsum(sorted_w) / total_w
    idx = int(np.searchsorted(cum_prob, target_prob, side="left"))
    if idx >= m:
        return round(float(max(sorted_r[-1] * 1.15, 0.25)), 3)
    return round(float(max(sorted_r[idx], 0.25)), 3)


def compute_wcp_aci_intervals(
    historical_residuals: list[float],
    point_preds: list[float],
    *,
    alpha_init: float = _ACI_ALPHA_TARGET,
) -> tuple[list[tuple[float, float, float]], float]:
    """Calcule [P10, P50, P90] par Quantile Conforme Pondéré (WCP) + ACI de Gibbs & Candès."""
    n_res = len(historical_residuals)
    alpha_t = float(alpha_init)
    running: list[float] = []
    for err in historical_residuals:
        abs_e = max(0.0, float(err))
        if len(running) >= 10:
            q_prev = _weighted_conformal_quantile(running, alpha_t)
            miss = 1.0 if abs_e > q_prev else 0.0
            alpha_t = max(0.01, min(0.50, alpha_t + _ACI_GAMMA * (_ACI_ALPHA_TARGET - miss)))
        running.append(abs_e)

    bounds: list[tuple[float, float, float]] = []
    for raw_p50 in point_preds:
        p50 = round(max(0.0, float(raw_p50)), 2)
        if n_res < 10:
            half = max(1.5, 0.25 * p50) if p50 > 0.0 else 0.0
        else:
            half = _weighted_conformal_quantile(historical_residuals, alpha_t) if p50 > 0.0 else 0.0
        p10 = round(max(0.0, p50 - half), 2)
        p90 = round(max(p50, p50 + half), 2)
        bounds.append((p10, p50, p90))
    return bounds, round(alpha_t, 4)


def run_walk_forward_backtest(
    daily_rows: list[dict[str, Any]],
    *,
    start_day: int = 14,
    h_eff_w_k: float | None = None,
) -> dict[str, Any]:
    """Évalue la précision walk-forward (MAE, couverture empirique et résidus historiques) sur un historique."""
    preds: list[dict[str, Any]] = []
    abs_residuals: list[float] = []
    alpha_t = _ACI_ALPHA_TARGET
    covered = 0

    for idx in range(1, len(daily_rows)):
        row = daily_rows[idx]
        if int(row.get("secondary_override") or 0) == 1 or row.get("kg_calibrated") is None:
            continue
        hist = daily_rows[:idx]
        weights, _ = fit_bayesian_huber_ridge(hist, h_eff_w_k=h_eff_w_k)
        prev_dju = float(daily_rows[idx - 1].get("dju_costic") or 0.0)
        x_d = build_feature_row(row, prev_dju)
        k_ratio = float(row["kg_calibrated"]) / max(1e-6, float(row.get("kg_imq_raw") or row["kg_calibrated"] or 1.0))
        k_ratio = max(0.75, min(1.35, k_ratio)) if float(row["kg_calibrated"]) > 0.0 else 1.0

        y_true = float(row["kg_calibrated"])
        y_hat = max(0.0, float(x_d @ weights) * k_ratio)
        half = (
            max(1.5, 0.25 * y_hat)
            if len(abs_residuals) < 10
            else _weighted_conformal_quantile(abs_residuals, alpha_t)
        )
        p10 = max(0.0, y_hat - half)
        p90 = max(y_hat, y_hat + half)
        abs_err = abs(y_true - y_hat)

        if idx >= start_day:
            is_cov = p10 <= y_true <= p90
            covered += 1 if is_cov else 0
            preds.append({
                "day_idx": idx,
                "date_iso": row.get("date_iso"),
                "y_true": y_true,
                "y_hat": round(y_hat, 3),
                "abs_err": round(abs_err, 3),
                "covered": is_cov,
            })

        if len(abs_residuals) >= 10:
            miss = 1.0 if abs_err > half else 0.0
            alpha_t = max(0.01, min(0.50, alpha_t + _ACI_GAMMA * (_ACI_ALPHA_TARGET - miss)))
        abs_residuals.append(abs_err)

    mae = statistics.mean(p["abs_err"] for p in preds) if preds else 0.0
    cov_rate = (covered / len(preds)) if preds else 0.9
    return {
        "mae_kg": round(float(mae), 3),
        "coverage": round(float(cov_rate), 4),
        "alpha_aci": round(float(alpha_t), 4),
        "residuals": abs_residuals,
        "predictions": preds,
    }


def _collect_historical_residuals(daily_rows: list[dict[str, Any]], h_eff_w_k: float | None = None) -> list[float]:
    if len(daily_rows) < 6:
        return []
    bt = run_walk_forward_backtest(daily_rows[-90:], start_day=3, h_eff_w_k=h_eff_w_k)
    return list(bt["residuals"])


def _read_model_h_eff(conn: Any) -> float | None:
    try:
        has_tm = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thermal_model'").fetchone()
        if not has_tm:
            return None
        row = conn.execute(
            "SELECT h_eff_w_k FROM thermal_model WHERE h_eff_w_k IS NOT NULL ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        return float(row["h_eff_w_k"]) if row else None
    except Exception:
        return None


def _extract_forecast_day_inputs(weather: dict[str, Any], chrono_h: float = 8.0) -> list[dict[str, Any]]:
    means = weather.get("forecast_daily_means") or []
    mins = weather.get("forecast_daily_mins") or []
    maxs = weather.get("forecast_daily_maxs") or []
    dates = weather.get("forecast_daily_dates") or []
    daily = weather.get("daily") or {}
    raw_winds = daily.get("wind_speed_10m_max") or []
    raw_gusts = daily.get("wind_gusts_10m_max") or []
    raw_solar = daily.get("shortwave_radiation_sum") or []

    count = max(len(means), min(len(mins), len(maxs)))
    if count == 0:
        t_cur = float(weather.get("weather_temp_ext") or 10.0)
        dju = compute_costic_dju(t_cur - 3.5, t_cur + 3.5, 18.0)
        return [{
            "date_iso": datetime.now().strftime("%Y-%m-%d"),
            "dju_costic": dju,
            "wind_max_kmh": float(weather.get("weather_gusts_kmh") or weather.get("weather_wind_kmh") or 12.0),
            "solar_mj_m2": 0.0,
            "chrono_sched_h": chrono_h,
            "t_mean": t_cur,
        }]

    start_off = len(raw_winds) - count if len(raw_winds) >= count else 0
    days: list[dict[str, Any]] = []
    today = datetime.now().date()
    for i in range(count):
        t_mean = float(means[i]) if i < len(means) else 0.5 * (float(mins[i]) + float(maxs[i]))
        t_min = float(mins[i]) if i < len(mins) else t_mean - 3.5
        t_max = float(maxs[i]) if i < len(maxs) else t_mean + 3.5
        d_iso = str(dates[i])[:10] if i < len(dates) and dates[i] else (today + timedelta(days=i)).strftime("%Y-%m-%d")
        w_idx = start_off + i
        w_spd = float(raw_winds[w_idx]) if 0 <= w_idx < len(raw_winds) and raw_winds[w_idx] is not None else float(weather.get("weather_wind_kmh") or 12.0)
        g_spd = float(raw_gusts[w_idx]) if 0 <= w_idx < len(raw_gusts) and raw_gusts[w_idx] is not None else w_spd
        s_mj = float(raw_solar[w_idx]) if 0 <= w_idx < len(raw_solar) and raw_solar[w_idx] is not None else 4.0
        days.append({
            "date_iso": d_iso,
            "dju_costic": compute_costic_dju(t_min, t_max, 18.0),
            "wind_max_kmh": max(w_spd, g_spd),
            "solar_mj_m2": s_mj,
            "chrono_sched_h": chrono_h,
            "t_mean": round(t_mean, 1),
        })
    return days


def project_stock_runway_bounds(
    total_kg_avail: float,
    forecast_days: list[dict[str, Any]],
    *,
    ref_date: datetime | None = None,
) -> dict[str, Any]:
    """Projette l'autonomie et les dates de rupture de palette [P10, P50, P90]."""
    now_dt = ref_date or datetime.now()
    if total_kg_avail <= 0.0:
        today_iso = now_dt.strftime("%Y-%m-%d")
        return {
            "runway_days_p10": 0.0,
            "runway_days_p50": 0.0,
            "runway_days_p90": 0.0,
            "rupture_date_p10": today_iso,
            "rupture_date_p50": today_iso,
            "rupture_date_p90": today_iso,
            "off_season_buy_hint": now_dt.month in (5, 6, 7),
        }

    def _consume_scenario(col_key: str) -> float:
        rem = float(total_kg_avail)
        acc = 0.0
        rates = [max(0.2, float(d.get(col_key) or 0.0)) for d in forecast_days] or [4.0]
        for c_day in rates:
            if rem >= c_day:
                rem -= c_day
                acc += 1.0
            else:
                acc += rem / c_day
                rem = 0.0
                break
        if rem > 0.0:
            avg_c = max(0.5, sum(rates) / len(rates))
            acc += rem / avg_c
        return round(max(0.1, acc), 1)

    d_p10 = _consume_scenario("p90_kg")
    d_p50 = max(d_p10, _consume_scenario("p50_kg"))
    d_p90 = max(d_p50, _consume_scenario("p10_kg"))
    r_p50_dt = now_dt + timedelta(days=int(round(d_p50)))
    off_season = now_dt.month in (5, 6, 7) or (r_p50_dt.month <= 4 and d_p50 <= 45)
    return {
        "runway_days_p10": d_p10,
        "runway_days_p50": d_p50,
        "runway_days_p90": d_p90,
        "rupture_date_p10": (now_dt + timedelta(days=int(round(d_p10)))).strftime("%Y-%m-%d"),
        "rupture_date_p50": r_p50_dt.strftime("%Y-%m-%d"),
        "rupture_date_p90": (now_dt + timedelta(days=int(round(d_p90)))).strftime("%Y-%m-%d"),
        "off_season_buy_hint": off_season,
    }


def predict_7d_consumption(
    daily_rows: list[dict[str, Any]],
    weather: dict[str, Any],
    *,
    k_intrinsic: float = 1.0,
    h_eff_w_k: float | None = None,
    chrono_sched_h: float = 8.0,
) -> dict[str, Any]:
    """Entraîne Huber-Ridge bayésien + WCP/ACI et prédit les 7 prochains jours."""
    weights, fit_meta = fit_bayesian_huber_ridge(daily_rows, h_eff_w_k=h_eff_w_k)
    residuals = _collect_historical_residuals(daily_rows, h_eff_w_k=h_eff_w_k)
    f_inputs = _extract_forecast_day_inputs(weather, chrono_h=chrono_sched_h)[:7]

    prev_dju = float(daily_rows[-1].get("dju_costic") or f_inputs[0]["dju_costic"]) if daily_rows else f_inputs[0]["dju_costic"]
    eff_k = max(0.75, min(1.35, float(k_intrinsic)))
    raw_preds: list[float] = []
    for day in f_inputs:
        x_d = build_feature_row(day, prev_dju)
        pred = 0.0 if (day["dju_costic"] <= 0.0 and day["t_mean"] >= 20.0) else max(0.0, float(x_d @ weights) * eff_k)
        raw_preds.append(pred)
        prev_dju = day["dju_costic"]

    bounds, alpha_aci = compute_wcp_aci_intervals(residuals, raw_preds)
    days_out: list[dict[str, Any]] = []
    for day, (p10, p50, p90) in zip(f_inputs, bounds, strict=True):
        days_out.append({
            **day,
            "p10_kg": p10,
            "p50_kg": p50,
            "p90_kg": p90,
        })

    return {
        "weights": [round(float(w), 5) for w in weights],
        "method": fit_meta["method"],
        "n_valid_days": fit_meta["n_valid_days"],
        "maturity": fit_meta["maturity"],
        "alpha_aci": alpha_aci,
        "k_intrinsic": round(eff_k, 4),
        "days": days_out,
        "residuals": residuals,
    }


def refresh_forecast_cache(conn: Any | None = None, mode: str | None = None) -> dict[str, Any]:
    """Rafraîchit le cache mémoire prévisionnel depuis daily_summary sans ralentir /api/latest."""
    own_conn = conn is None
    active_m = mode or get_active_mode()
    db_conn = conn if conn is not None else get_db(active_m)
    try:
        rows = [
            dict(r)
            for r in db_conn.execute("SELECT * FROM daily_summary ORDER BY date_iso ASC").fetchall()
        ]
        h_eff = _read_model_h_eff(db_conn)
    finally:
        if own_conn:
            db_conn.close()

    batch_state = get_pellet_batch_state()
    k_val = max(0.75, min(1.35, float(batch_state.get("k_intrinsic", 1.0))))
    weights, meta = fit_bayesian_huber_ridge(rows, h_eff_w_k=h_eff)
    residuals = _collect_historical_residuals(rows, h_eff_w_k=h_eff)

    with _forecast_cache_lock:
        _forecast_cache.update({
            "weights": weights,
            "residuals": residuals,
            "n_valid_days": meta["n_valid_days"],
            "k_intrinsic": k_val,
            "h_eff_w_k": h_eff if h_eff is not None else DEFAULT_H_EFF_W_K,
            "updated_at": int(time.time()),
        })
        return dict(_forecast_cache)


def get_cached_forecast_model() -> dict[str, Any]:
    """Retourne le modèle prévisionnel en cache mémoire (sans accès SQLite)."""
    with _forecast_cache_lock:
        return dict(_forecast_cache)


def update_cached_next_day_p50(p50_kg: float | None) -> None:
    """Met à jour la prévision P50 du lendemain en cache pour publication MQTT analytics."""
    with _forecast_cache_lock:
        _forecast_cache["next_day_p50_kg"] = round(float(p50_kg), 2) if p50_kg is not None else None


def calculate_forecast_runway(total_kg_avail: float, weather: dict[str, Any]) -> float:
    """Calcule l'autonomie en jours P50 via DJU COSTIC et Huber-Ridge bayésien (0 connexion SQLite)."""
    if total_kg_avail <= 0.0:
        return 0.0

    with _forecast_cache_lock:
        cached_w = _forecast_cache.get("weights")
        weights = cached_w if isinstance(cached_w, np.ndarray) else build_physical_prior_w0(_forecast_cache.get("h_eff_w_k"))
        k_val = float(_forecast_cache.get("k_intrinsic", 1.0))

    f_inputs = _extract_forecast_day_inputs(weather)
    prev_dju = f_inputs[0]["dju_costic"]
    forecast_days: list[dict[str, Any]] = []
    for day in f_inputs:
        x_d = build_feature_row(day, prev_dju)
        p50 = max(0.0, float(x_d @ weights) * k_val)
        if day["dju_costic"] <= 0.0 and day["t_mean"] >= 20.0:
            p50 = 0.0
        forecast_days.append({"p10_kg": p50, "p50_kg": p50, "p90_kg": p50})
        prev_dju = day["dju_costic"]

    proj = project_stock_runway_bounds(total_kg_avail, forecast_days)
    if forecast_days:
        update_cached_next_day_p50(forecast_days[0]["p50_kg"])
    return round(float(proj["runway_days_p50"]), 1)
