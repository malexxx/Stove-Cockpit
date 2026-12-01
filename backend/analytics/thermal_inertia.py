"""Moteur physique d'inertie thermique 2R2C, masque fonte/T_sec, équilibrage 3 zones et détection fenêtre ouverte."""
import json
import logging
import math
import statistics
import threading
import time
from typing import Any

import numpy as np
from scipy.optimize import least_squares, lsq_linear

from database import get_active_mode, get_db, get_sys_db

logger = logging.getLogger("nobis.thermal")

CAST_IRON_TAU_S: float = 35.6 * 60.0
CAST_IRON_SHARE: float = 0.22
F_CONV: float = 0.85
F_SOL_A: float = 0.35
DEFAULT_DT_H: float = 0.25

_2R2C_NAMES: tuple[str, ...] = (
    "c_air_wh_k",
    "c_mass_wh_k",
    "h_ae_w_k",
    "h_am_w_k",
    "h_me_w_k",
    "h_wind_w_k_kmh",
    "a_eff_m2",
)
_2R2C_X0 = np.array([850.0, 5500.0, 62.0, 190.0, 92.0, 1.40, 3.20], dtype=float)
_2R2C_LB = np.log(np.array([200.0, 1200.0, 15.0, 30.0, 15.0, 0.05, 0.20], dtype=float))
_2R2C_UB = np.log(np.array([6000.0, 45000.0, 400.0, 1200.0, 400.0, 12.0, 25.0], dtype=float))

_thermal_cache_lock = threading.RLock()
_thermal_cache: dict[str, Any] = {
    "salon_model": None,
    "zones_balancing": None,
    "open_window": {
        "detected": False,
        "drop_c": 0.0,
        "duration_s": 0,
        "contrast_c": 0.0,
        "residual_2r2c_c": None,
        "timestamp": None,
        "epoch": None,
        "message": "",
    },
    "updated_at": 0,
}


def _pick_num(row: Any, *keys: str, default: float | None = None) -> float | None:
    is_dict = isinstance(row, dict)
    for k in keys:
        if is_dict:
            val = row.get(k)
        else:
            val = row[k] if k in row.keys() else None
        if val is not None:
            return float(val)
    return default


def _coerce_bucket(row: Any, q_offset: float) -> dict[str, Any]:
    t_amb = _pick_num(row, "t_amb_med", "temp_ambient")
    t_sx = _pick_num(row, "t_sx_med", "duct_left_temp")
    t_dx = _pick_num(row, "t_dx_med", "duct_right_temp")
    return {
        "bucket_utc": int(_pick_num(row, "bucket_utc", "epoch", default=0) or 0),
        "t_amb": (t_amb + q_offset) if t_amb is not None else None,
        "t_sx": (t_sx + q_offset) if t_sx is not None else None,
        "t_dx": (t_dx + q_offset) if t_dx is not None else None,
        "t_ext": float(_pick_num(row, "t_ext_mean", "t_ext", "weather_temp_ext", default=8.0) or 8.0),
        "wind": max(0.0, float(_pick_num(row, "wind_mean", "wind_kmh", "weather_wind_kmh", default=10.0) or 10.0)),
        "solar": max(0.0, float(_pick_num(row, "solar_tilted_mean", "solar_mean", "solar_wm2", "weather_solar_wm2", default=0.0) or 0.0)),
        "p_comb": max(0.0, float(_pick_num(row, "p_comb_mean", "useful_power_w", default=0.0) or 0.0)),
        "v_sx": float(_pick_num(row, "v_sx_mean", "v_sx", "duct_left_actual", default=0.0) or 0.0),
        "v_dx": float(_pick_num(row, "v_dx_mean", "v_dx", "duct_right_actual", default=0.0) or 0.0),
        "status": int(_pick_num(row, "status_mode", "status_code", default=0) or 0),
        "t_fumes": _pick_num(row, "t_fumes_med", "temp_fumes"),
        "t_probe_k": _pick_num(row, "t_probe_k_med", "temp_probe_k"),
        "t_air_true": _pick_num(row, "t_air_true"),
    }


def normalize_15m_buckets(
    rows: list[Any],
    *,
    sensor_mode: str = "round",
    quant_offset_c: float = 0.0,
) -> list[dict[str, Any]]:
    """Normalise les tranches 15 min (SQLite telemetry_15m ou seeds jumeau) avec correction sonde floor."""
    eff_offset = float(quant_offset_c or 0.0)
    if str(sensor_mode).lower() == "floor" and abs(eff_offset) < 1e-6:
        eff_offset = 0.5
    buckets = [_coerce_bucket(r, eff_offset) for r in rows]
    buckets.sort(key=lambda b: b["bucket_utc"])
    return buckets


def _filter_cast_iron_power(p_comb_w: list[float], dt_s: float = 900.0) -> list[float]:
    """Applique le filtre passe-bas 35,6 min (22 % masse fonte) sur la puissance de combustion."""
    alpha = min(1.0, max(1e-4, float(dt_s) / CAST_IRON_TAU_S))
    p_buf = 0.0
    p_deliv: list[float] = []
    for p_raw in p_comb_w:
        p_buf += alpha * (CAST_IRON_SHARE * p_raw - p_buf)
        p_deliv.append((1.0 - CAST_IRON_SHARE) * p_raw + p_buf)
    return p_deliv


def _mark_cast_iron_free(buckets: list[dict[str, Any]]) -> list[bool]:
    """Identifie les pas libres de rayonnement résiduel fonte (>= 120 min après arrêt, Tfumes<55, Tk<65)."""
    free: list[bool] = []
    last_active_ts: int | None = None
    for idx, b in enumerate(buckets):
        st = int(b["status"])
        ts = int(b["bucket_utc"]) or (idx * 900)
        if st != 0:
            last_active_ts = ts
            free.append(False)
            continue
        elapsed_ok = (last_active_ts is not None) and ((ts - last_active_ts) >= 7200)
        tf_ok = b["t_fumes"] is None or float(b["t_fumes"]) < 55.0
        tk_ok = b["t_probe_k"] is None or float(b["t_probe_k"]) < 65.0
        free.append(bool(elapsed_ok and tf_ok and tk_ok and b["t_amb"] is not None))
    return free


def _is_sustained_rebound(
    buckets: list[dict[str, Any]],
    seg_indices: list[int],
    k_idx: int,
    prev_t: float,
) -> bool:
    """Distigue une vraie relance d'appoint nocturne d'un outlier isolé sur un seul pas."""
    if k_idx + 1 >= len(seg_indices):
        return False
    t_next = float(buckets[seg_indices[k_idx + 1]]["t_amb"])
    return (t_next - prev_t) >= 0.8


def _flag_segment_abnormal_plateaus(
    buckets: list[dict[str, Any]],
    seg_indices: list[int],
    sec_mask: list[bool],
) -> int:
    if len(seg_indices) < 2:
        return 0
    flagged = False
    plateau_run = 1
    prev_t = float(buckets[seg_indices[0]]["t_amb"])
    detected = 0

    for k_idx in range(1, len(seg_indices)):
        pos = seg_indices[k_idx]
        b = buckets[pos]
        t_cur = float(b["t_amb"])
        cold_night = (float(b["solar"]) <= 5.0) and ((t_cur - float(b["t_ext"])) >= 10.0)
        if not cold_night:
            plateau_run = 1
            prev_t = t_cur
            continue
        if (t_cur - prev_t) >= 1.0:
            if _is_sustained_rebound(buckets, seg_indices, k_idx, prev_t):
                flagged = True
            else:
                continue  # Ignore un spike isolé d'un seul pas sans modifier prev_t
        elif abs(t_cur - prev_t) < 0.05:
            plateau_run += 1
            if plateau_run >= 13:
                flagged = True
        else:
            plateau_run = 1
        prev_t = t_cur
        if flagged and not sec_mask[pos]:
            sec_mask[pos] = True
            detected = 1
    return detected


def compute_thermal_masks(
    buckets: list[dict[str, Any]],
    *,
    t_sec_setback_c: float | None = 17.0,
    has_secondary: bool = True,
    coverage_scope: str = "shared",
) -> dict[str, Any]:
    """Calcule les masques anti-biais : masque fonte 210 kg, verrou T_sec et détecteur plateau anormal."""
    cast_free = _mark_cast_iron_free(buckets)
    n = len(buckets)
    sec_mask = [False] * n
    use_setback = has_secondary and (t_sec_setback_c is not None) and coverage_scope in ("shared", "whole_house")

    if use_setback:
        thr = float(t_sec_setback_c) + 1.0
        for i, b in enumerate(buckets):
            if int(b["status"]) == 0 and b["t_amb"] is not None and float(b["t_amb"]) <= thr:
                sec_mask[i] = True

    abnormal_count = 0
    seg: list[int] = []
    for i, is_free in enumerate(cast_free):
        if is_free:
            seg.append(i)
        elif seg:
            abnormal_count += _flag_segment_abnormal_plateaus(buckets, seg, sec_mask)
            seg = []
    if seg:
        abnormal_count += _flag_segment_abnormal_plateaus(buckets, seg, sec_mask)

    return {
        "cast_iron_free": cast_free,
        "secondary_active_mask": sec_mask,
        "abnormal_plateaus_count": abnormal_count,
    }


def _find_falling_edges(temps: list[float]) -> list[tuple[float, float]]:
    """Détecte les fronts descendants k -> k-1 (indice médian entre dernier k et premier k-1)."""
    edges: list[tuple[float, float]] = []
    i = 0
    n = len(temps)
    while i < n - 1:
        k_val = round(temps[i])
        if round(temps[i + 1]) <= k_val - 1:
            j = i
            while j >= 0 and round(temps[j]) == k_val:
                j -= 1
            last_k = i
            first_km1 = i + 1
            idx_med = 0.5 * (last_k + first_km1)
            edges.append((idx_med, float(k_val) - 0.5))
        i += 1
    return edges


def _estimate_segment_tau(buckets: list[dict[str, Any]], seg: list[int]) -> float | None:
    if len(seg) < 14:
        return None
    temps = [float(buckets[i]["t_amb"]) for i in seg]
    if (max(temps) - min(temps)) < 2.0:
        return None

    edges = _find_falling_edges(temps)
    if len(edges) >= 2 and (edges[0][1] - edges[-1][1]) >= 1.0:
        i0 = max(0, int(round(edges[0][0])))
        i1 = min(len(seg) - 1, int(round(edges[-1][0])))
        d_temp = edges[0][1] - edges[-1][1]
    else:
        i0, i1 = 0, len(seg) - 1
        d_temp = temps[0] - temps[-1]

    if d_temp < 1.0 or i1 <= i0:
        return None
    integral_dt = sum(
        (float(buckets[seg[k]]["t_amb"]) - float(buckets[seg[k]]["t_ext"])) * DEFAULT_DT_H
        for k in range(i0, i1)
    )
    if integral_dt <= 0.0:
        return None
    tau = integral_dt / d_temp
    return tau if 4.0 <= tau <= 150.0 else None


def estimate_night_cooling_tau(
    buckets: list[dict[str, Any]],
    masks: dict[str, Any],
) -> tuple[float | None, int]:
    """Estimateur rapide de tau_slow par intégrale entre fronts descendants nocturnes valides."""
    cast_free = masks["cast_iron_free"]
    sec_mask = masks["secondary_active_mask"]
    taus: list[float] = []
    seg: list[int] = []

    for i, b in enumerate(buckets):
        valid = bool(cast_free[i] and (not sec_mask[i]) and float(b["wind"]) <= 18.0 and b["t_amb"] is not None)
        if valid:
            seg.append(i)
        elif seg:
            tau = _estimate_segment_tau(buckets, seg)
            if tau is not None:
                taus.append(tau)
            seg = []
    if seg:
        tau = _estimate_segment_tau(buckets, seg)
        if tau is not None:
            taus.append(tau)

    if not taus:
        return (None, 0)
    return (round(float(statistics.median(taus)), 2), len(taus))


def fit_1r1c_integral(
    buckets: list[dict[str, Any]],
    masks: dict[str, Any],
    *,
    tau_prior_h: float | None = None,
) -> dict[str, Any]:
    """Identifie le modèle 1R1C intégral de démarrage (J+3 à J+14) via fenêtres de 120 min."""
    p_deliv = _filter_cast_iron_power([float(b["p_comb"]) for b in buckets])
    sec_mask = masks["secondary_active_mask"]
    rows_x: list[list[float]] = []
    rows_y: list[float] = []
    win = 8

    for start in range(0, len(buckets) - win, 4):
        end = start + win
        sl = buckets[start : end + 1]
        if any(b["t_amb"] is None for b in sl) or any(sec_mask[k] for k in range(start, end + 1)):
            continue
        dt_t = float(sl[-1]["t_amb"]) - float(sl[0]["t_amb"])
        int_p = sum(p_deliv[k] * DEFAULT_DT_H for k in range(start, end))
        int_loss = sum((float(buckets[k]["t_amb"]) - float(buckets[k]["t_ext"])) * DEFAULT_DT_H for k in range(start, end))
        int_sol = sum(float(buckets[k]["solar"]) * DEFAULT_DT_H for k in range(start, end))
        rows_x.append([int_p, -int_loss, int_sol])
        rows_y.append(dt_t)

    if len(rows_y) < 12:
        h_def = 150.0
        c_def = round((tau_prior_h or 40.0) * h_def, 1)
        return {
            "model_type": "salon_prior",
            "h_eff_w_k": h_def,
            "c_total_wh_k": c_def,
            "a_eff_m2": 3.0,
            "tau_slow_h": round(c_def / h_def, 2),
        }

    X = np.asarray(rows_x, dtype=float)
    y = np.asarray(rows_y, dtype=float)
    sol = lsq_linear(X, y, bounds=([1.0 / 35000.0, 1e-4, 0.0], [1.0 / 800.0, 0.2, 0.02]))
    a1, a2, a3 = [max(1e-7, float(v)) for v in sol.x]
    c_tot = max(1200.0, min(35000.0, 1.0 / a1))
    h_eff = max(35.0, min(400.0, a2 * c_tot))
    a_eff = max(0.2, min(20.0, a3 * c_tot))
    tau_slow = c_tot / h_eff
    if tau_prior_h is not None:
        tau_slow = 0.5 * tau_slow + 0.5 * float(tau_prior_h)
        c_tot = tau_slow * h_eff
    return {
        "model_type": "salon_1R1C",
        "h_eff_w_k": round(h_eff, 2),
        "c_total_wh_k": round(c_tot, 1),
        "a_eff_m2": round(a_eff, 2),
        "tau_slow_h": round(tau_slow, 2),
    }


def simulate_2r2c_trajectory(
    buckets: list[dict[str, Any]],
    p_deliv_w: list[float],
    params: np.ndarray,
    *,
    secondary_mask: list[bool] | None = None,
) -> list[float]:
    """Intègre les équations 2R2C par Euler implicite 2x2 au pas de 15 min."""
    c_a, c_m, h_ae, h_am, h_me, h_w, a_eff = [float(x) for x in params]
    ca_dt = c_a / DEFAULT_DT_H
    cm_dt = c_m / DEFAULT_DT_H
    t0 = float(buckets[0]["t_amb"] if buckets[0]["t_amb"] is not None else 20.0)
    t_a = t0
    t_m = t_a - 0.3
    a22 = cm_dt + h_am + h_me
    preds = [t_a]

    for k in range(1, len(buckets)):
        b = buckets[k]
        p_w = p_deliv_w[k]
        t_ext = float(b["t_ext"])
        sol = float(b["solar"])
        h_ae_tot = h_ae + h_w * float(b["wind"])
        a11 = ca_dt + h_ae_tot + h_am
        b1 = ca_dt * t_a + F_CONV * p_w + h_ae_tot * t_ext + F_SOL_A * a_eff * sol
        b2 = cm_dt * t_m + (1.0 - F_CONV) * p_w + h_me * t_ext + (1.0 - F_SOL_A) * a_eff * sol
        det = a11 * a22 - (h_am * h_am)
        t_a = (b1 * a22 + h_am * b2) / det
        t_m = (a11 * b2 + h_am * b1) / det
        if secondary_mask and secondary_mask[k] and b["t_amb"] is not None:
            t_a = max(t_a, float(b["t_amb"]))
        preds.append(t_a)
    return preds


def classify_building_inertia(tau_slow_h: float) -> dict[str, str]:
    """Classe le bâti selon les repères Th-Bat / RE2020."""
    tau = float(tau_slow_h)
    if tau < 15.0:
        return {"code": "very_light", "label": "Très légère (< 15 h)"}
    if tau < 25.0:
        return {"code": "light", "label": "Légère (15–25 h)"}
    if tau <= 55.0:
        return {"code": "medium", "label": "Moyenne (25–55 h)"}
    return {"code": "heavy", "label": "Lourde / Très lourde (> 55 h)"}


def estimate_preheat_minutes_table(params: dict[str, float]) -> dict[str, int]:
    """Calcule la durée de préchauffage matinal (17,5 -> 20,0 °C à 5,5 kW + 12 min allumage)."""
    ca = float(params["c_air_wh_k"])
    cm = float(params["c_mass_wh_k"])
    h_ae = float(params["h_ae_w_k"])
    h_am = float(params["h_am_w_k"])
    h_me = float(params["h_me_w_k"])
    a22 = (cm / (1.0 / 60.0)) + h_am + h_me
    results: dict[str, int] = {}

    for t_ext in (-5, 0, 5, 10):
        t_a = 17.5
        t_m = 17.2
        mins = 0
        while t_a < 20.0 and mins < 360:
            ca_dt = ca / (1.0 / 60.0)
            cm_dt = cm / (1.0 / 60.0)
            a11 = ca_dt + h_ae + h_am
            b1 = ca_dt * t_a + F_CONV * 5500.0 + h_ae * t_ext
            b2 = cm_dt * t_m + (1.0 - F_CONV) * 5500.0 + h_me * t_ext
            det = a11 * a22 - h_am * h_am
            t_a = (b1 * a22 + h_am * b2) / det
            t_m = (a11 * b2 + h_am * b1) / det
            mins += 1
        results[str(t_ext)] = mins + 12
    return results


def estimate_cold_wall_rebound_c(params: dict[str, float], t_ext: float = 2.0) -> dict[str, float]:
    """Calcule le recul par parois froides à +10 min et +20 min après coupure à 20 °C."""
    ca = float(params["c_air_wh_k"])
    cm = float(params["c_mass_wh_k"])
    h_ae = float(params["h_ae_w_k"])
    h_am = float(params["h_am_w_k"])
    h_me = float(params["h_me_w_k"])
    dt_h = 5.0 / 60.0
    ca_dt = ca / dt_h
    cm_dt = cm / dt_h
    a11 = ca_dt + h_ae + h_am
    a22 = cm_dt + h_am + h_me
    det = a11 * a22 - h_am * h_am

    t_a, t_m = 20.0, 18.0
    drops: dict[str, float] = {}
    for step_m in (5, 10, 15, 20):
        b1 = ca_dt * t_a + h_ae * t_ext
        b2 = cm_dt * t_m + h_me * t_ext
        t_a = (b1 * a22 + h_am * b2) / det
        t_m = (a11 * b2 + h_am * b1) / det
        if step_m == 10:
            drops["drop_10m_c"] = round(t_a - 20.0, 2)
        elif step_m == 20:
            drops["drop_20m_c"] = round(t_a - 20.0, 2)
    return drops


def _compute_eigen_taus(params_vals: np.ndarray, mean_wind: float) -> tuple[float, float, float]:
    c_a, c_m, h_ae, h_am, h_me, h_w, _a_eff = [float(v) for v in params_vals]
    h_ae_m = h_ae + h_w * mean_wind
    mat = np.array(
        [
            [(h_ae_m + h_am) / c_a, -h_am / c_a],
            [-h_am / c_m, (h_am + h_me) / c_m],
        ],
        dtype=float,
    )
    eigvals = np.linalg.eigvals(mat).real
    lam_min = max(1e-4, float(np.min(eigvals)))
    lam_max = max(lam_min + 1e-4, float(np.max(eigvals)))
    tau_fast = round(1.0 / lam_max, 2)
    tau_slow = round(1.0 / lam_min, 2)
    h_eff = round(h_ae_m + (h_am * h_me) / (h_am + h_me), 2)
    return tau_fast, tau_slow, h_eff


def _compute_param_se(jac: np.ndarray, residuals: np.ndarray, vals: np.ndarray) -> dict[str, float]:
    dof = max(1, len(residuals) - len(vals))
    s2 = float(np.sum(residuals ** 2)) / dof
    jtj = jac.T @ jac + np.eye(len(vals)) * 1e-4
    try:
        cov_log = np.linalg.inv(jtj) * s2
        se_log = np.sqrt(np.maximum(0.0, np.diag(cov_log)))
    except np.linalg.LinAlgError:
        se_log = np.zeros(len(vals))
    return {
        name: round(float(val * se), 3)
        for name, val, se in zip(_2R2C_NAMES, vals, se_log, strict=True)
    }


def fit_2r2c_model(
    buckets: list[dict[str, Any]],
    masks: dict[str, Any],
    *,
    sensor_mode: str = "round",
    quant_offset_c: float = 0.0,
) -> dict[str, Any]:
    """Identifie les 7 constantes physiques 2R2C sur 45 j glissants via least_squares(soft_l1)."""
    window = buckets[-4320:]
    sec_mask = masks["secondary_active_mask"][-4320:]
    p_deliv = _filter_cast_iron_power([float(b["p_comb"]) for b in window])
    t_obs = np.array([float(b["t_amb"] if b["t_amb"] is not None else 20.0) for b in window], dtype=float)
    valid_mask = np.array([(b["t_amb"] is not None) and (not sec_mask[i]) for i, b in enumerate(window)], dtype=bool)
    x0_log = np.clip(np.log(_2R2C_X0), _2R2C_LB + 1e-3, _2R2C_UB - 1e-3)

    def _residual_fn(theta_log: np.ndarray) -> np.ndarray:
        vals = np.exp(theta_log)
        preds = np.asarray(simulate_2r2c_trajectory(window, p_deliv, vals, secondary_mask=sec_mask), dtype=float)
        res = preds - t_obs
        res[~valid_mask] = 0.0
        return res

    opt = least_squares(
        _residual_fn,
        x0_log,
        bounds=(_2R2C_LB, _2R2C_UB),
        loss="soft_l1",
        f_scale=0.5,
        diff_step=1e-4,
        max_nfev=90,
    )
    vals = np.exp(opt.x)
    preds = np.asarray(simulate_2r2c_trajectory(window, p_deliv, vals, secondary_mask=sec_mask), dtype=float)
    valid_errs = preds[valid_mask] - t_obs[valid_mask]
    mse_obs = float(np.mean(valid_errs ** 2)) if len(valid_errs) else 0.0
    rmse_obs = math.sqrt(mse_obs)
    q_step = 0.1 if str(sensor_mode).lower() == "fine" else 1.0
    rmse_sheppard = math.sqrt(max(0.02 ** 2, mse_obs - (q_step ** 2) / 12.0))

    true_vals = [b["t_air_true"] for b in window]
    rmse_true: float | None = None
    if all(v is not None for v in true_vals):
        t_true = np.asarray(true_vals, dtype=float)
        rmse_true = round(float(math.sqrt(np.mean((preds[valid_mask] - t_true[valid_mask]) ** 2))), 3)

    mean_wind = float(np.mean([float(b["wind"]) for b in window])) if window else 10.0
    tau_fast, tau_slow, h_eff = _compute_eigen_taus(vals, mean_wind)
    params_dict = {name: round(float(v), 3) for name, v in zip(_2R2C_NAMES, vals, strict=True)}
    se_dict = _compute_param_se(opt.jac, opt.fun, vals)
    inertia = classify_building_inertia(tau_slow)

    return {
        "model_type": "salon_2R2C",
        "params": params_dict,
        "param_se": se_dict,
        "tau_fast_h": tau_fast,
        "tau_slow_h": tau_slow,
        "h_eff_w_k": h_eff,
        "h_wind": params_dict["h_wind_w_k_kmh"],
        "a_eff_m2": params_dict["a_eff_m2"],
        "rmse_c": round(rmse_sheppard, 3),
        "rmse_obs_c": round(rmse_obs, 3),
        "rmse_true_c": rmse_true,
        "sample_days": max(1, len(window) // 96),
        "sensor_resolution_c": q_step,
        "temp_quant_offset_c": round(float(quant_offset_c), 2),
        "inertia_class": inertia["code"],
        "inertia_label": inertia["label"],
        "preheat_table_min": estimate_preheat_minutes_table(params_dict),
        "cold_wall_rebound": estimate_cold_wall_rebound_c(params_dict),
    }


def identify_salon_thermal_model(
    buckets: list[dict[str, Any]],
    *,
    sensor_mode: str = "round",
    quant_offset_c: float = 0.0,
    t_sec_setback_c: float | None = 17.0,
    has_secondary: bool = True,
    coverage_scope: str = "shared",
) -> dict[str, Any]:
    """Sélectionne automatiquement prior (< 3j), 1R1C intégral (J+3..J+14) ou 2R2C (>= 14j)."""
    masks = compute_thermal_masks(
        buckets,
        t_sec_setback_c=t_sec_setback_c,
        has_secondary=has_secondary,
        coverage_scope=coverage_scope,
    )
    tau_night, valid_nights = estimate_night_cooling_tau(buckets, masks)
    n_days = len(buckets) / 96.0
    if n_days >= 14.0 and len(buckets) >= 96 * 14:
        model = fit_2r2c_model(
            buckets,
            masks,
            sensor_mode=sensor_mode,
            quant_offset_c=quant_offset_c,
        )
    else:
        raw_1r1c = fit_1r1c_integral(buckets, masks, tau_prior_h=tau_night)
        model = dict(raw_1r1c)
        inertia = classify_building_inertia(float(model["tau_slow_h"]))
        model.update({
            "params": dict(raw_1r1c),
            "param_se": {},
            "tau_fast_h": None,
            "h_wind": 1.4,
            "rmse_c": None,
            "sample_days": int(round(n_days)),
            "sensor_resolution_c": 0.1 if sensor_mode == "fine" else 1.0,
            "temp_quant_offset_c": round(float(quant_offset_c), 2),
            "inertia_class": inertia["code"],
            "inertia_label": inertia["label"],
        })
    model["tau_night_h"] = tau_night
    model["valid_nights_count"] = valid_nights
    model["abnormal_plateaus_count"] = masks["abnormal_plateaus_count"]
    return model


def _fit_single_zone_1r1c(
    buckets: list[dict[str, Any]],
    t_key: str,
    v_key: str,
) -> dict[str, Any]:
    """Identifie (tau_h, rate_c_per_h) pour SX ou DX sur fenêtres intégrales de 120 min (pas 60 min)."""
    win = 8
    rows_x: list[list[float]] = []
    rows_y: list[float] = []
    window = buckets[-4320:]

    for start in range(0, len(window) - win, 4):
        end = start + win
        sl = window[start : end + 1]
        if any(b[t_key] is None or b["t_amb"] is None for b in sl):
            continue
        dt_t = float(sl[-1][t_key]) - float(sl[0][t_key])
        int_fan_p = 0.0
        int_loss = 0.0
        int_coup = 0.0
        for k in range(start + 1, end + 1):
            b = window[k]
            vz = float(b[v_key])
            if vz >= 8.0:
                vz = max(1.0, min(7.0, float(b["p_comb"]) / 1350.0)) if b["p_comb"] > 500 else 0.0
            p_norm = max(0.0, min(1.5, float(b["p_comb"]) / 9500.0))
            int_fan_p += (max(0.0, vz) / 7.0) * p_norm * DEFAULT_DT_H
            int_loss += (float(b[t_key]) - float(b["t_ext"])) * DEFAULT_DT_H
            int_coup += (float(b["t_amb"]) - float(b[t_key])) * DEFAULT_DT_H
        rows_x.append([int_fan_p, -int_loss, int_coup])
        rows_y.append(dt_t)

    if len(rows_y) < 12:
        return {"tau_h": None, "rate_c_per_h": None, "samples": len(rows_y)}

    X = np.asarray(rows_x, dtype=float)
    y = np.asarray(rows_y, dtype=float)
    sol = lsq_linear(X, y, bounds=([0.05, 0.005, 0.0], [4.0, 0.25, 0.10]))
    th1, th2, th3 = [float(x) for x in sol.x]
    tau_h = round(1.0 / max(0.008, th2 + th3), 1)
    rate_nom = round(th1 * (5.0 / 7.0) * (6000.0 / 9500.0), 2)
    return {"tau_h": tau_h, "rate_c_per_h": rate_nom, "samples": len(rows_y)}


def evaluate_3zone_balancing(buckets: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare Salon, SX et DX et calcule l'écart de crans recommandé entre les deux gaines."""
    sx = _fit_single_zone_1r1c(buckets, "t_sx", "v_sx")
    dx = _fit_single_zone_1r1c(buckets, "t_dx", "v_dx")
    ratio: float | None = None
    offset = 0
    advice = "Données multi-zones insuffisantes pour conseiller un équilibrage SX/DX."

    if sx["rate_c_per_h"] and dx["rate_c_per_h"]:
        ratio = round(float(sx["rate_c_per_h"]) / max(0.05, float(dx["rate_c_per_h"])), 2)
        if abs(ratio - 1.0) >= 0.15:
            offset = max(-4, min(4, int(round(4.0 * (ratio - 1.0)))))
            if offset > 0:
                advice = f"DX chauffe {ratio:.2f}x moins vite que SX : +{offset} cran(s) conseillé(s) sur la canalisation DX."
            else:
                advice = f"SX chauffe plus lentement que DX (ratio {ratio:.2f}) : +{abs(offset)} cran(s) conseillé(s) sur SX."
        else:
            advice = f"Équilibrage SX/DX homogène (ratio {ratio:.2f}, aucun ajustement de cran requis)."

    return {
        "sx": sx,
        "dx": dx,
        "delivery_ratio_sx_dx": ratio,
        "recommended_duct_offset": offset,
        "balancing_advice": advice,
    }


def _clean_window_frames(frames: list[Any]) -> list[dict[str, Any]]:
    clean: list[dict[str, Any]] = []
    for f in frames:
        d = dict(f) if not isinstance(f, dict) else f
        ep = int(d.get("epoch") or 0)
        st = int(d.get("status_code") or 0)
        t_amb = d.get("temp_ambient")
        glitch = int(d.get("sensor_glitch_mask") or 0)
        if ep > 0 and t_amb is not None and (glitch & 1) == 0:
            clean.append({
                "epoch": ep,
                "timestamp": d.get("timestamp"),
                "status_code": st,
                "t_amb": float(t_amb),
                "t_ext": float(d.get("weather_temp_ext") if d.get("weather_temp_ext") is not None else 10.0),
            })
    return clean


def detect_open_window_event(
    frames: list[Any],
    *,
    predicted_t_air: float | None = None,
) -> dict[str, Any]:
    """Détecte une fenêtre ouverte en chauffe (-2 °C en <=15 min maintenu >=2 min, contraste >=10 °C)."""
    clean = _clean_window_frames(frames)

    empty_res = {
        "detected": False,
        "drop_c": 0.0,
        "duration_s": 0,
        "contrast_c": 0.0,
        "residual_2r2c_c": None,
        "timestamp": clean[-1]["timestamp"] if clean else None,
        "epoch": clean[-1]["epoch"] if clean else None,
        "message": "",
    }
    if len(clean) < 2 or clean[-1]["status_code"] != 5:
        return empty_res

    now_ep = clean[-1]["epoch"]
    t_now = clean[-1]["t_amb"]
    t_ext = clean[-1]["t_ext"]
    win_15m = [x for x in clean if (now_ep - 900) <= x["epoch"] <= now_ep and x["status_code"] == 5]
    if len(win_15m) < 2:
        return empty_res

    peak_item = max(win_15m[:-1], key=lambda x: x["t_amb"])
    t_peak = peak_item["t_amb"]
    contrast = round(t_peak - t_ext, 1)
    drop_c = round(t_now - t_peak, 2)
    if contrast < 10.0 or drop_c > -2.0:
        return empty_res

    threshold = t_peak - 2.0
    after_peak = [x for x in win_15m if x["epoch"] > peak_item["epoch"]]
    sustained_items: list[dict[str, Any]] = []
    for item in reversed(after_peak):
        if item["t_amb"] <= threshold:
            sustained_items.append(item)
        else:
            break
    duration_s = (now_ep - sustained_items[-1]["epoch"]) if sustained_items else 0
    if duration_s < 120:
        return empty_res

    res_2r2c: float | None = None
    if predicted_t_air is not None:
        res_2r2c = round(t_now - float(predicted_t_air), 2)
        if res_2r2c > -1.5:
            return empty_res

    return {
        "detected": True,
        "drop_c": drop_c,
        "duration_s": int(duration_s),
        "contrast_c": contrast,
        "residual_2r2c_c": res_2r2c,
        "timestamp": clean[-1]["timestamp"],
        "epoch": now_ep,
        "message": (
            f"Aération hivernale détectée ({drop_c:+.1f} °C maintenu {duration_s // 60} min, ΔT ext {contrast:.0f} °C) : "
            "baissez manuellement à P1 pendant 10 minutes plutôt que d'éteindre le poêle."
        ),
    }


def _persist_thermal_models_db(conn: Any, salon: dict[str, Any], zones: dict[str, Any], now_ts: int) -> None:
    entries = [
        ("salon", salon),
        ("zone_sx", zones["sx"]),
        ("zone_dx", zones["dx"]),
    ]
    for m_type, payload in entries:
        conn.execute("DELETE FROM thermal_model WHERE model_type LIKE ?", (f"{m_type}%",))
        model_label = salon["model_type"] if m_type == "salon" else f"{m_type}_1R1C"
        conn.execute(
            """
            INSERT INTO thermal_model (
                model_type, params_json, param_se_json, tau_fast_h, tau_slow_h,
                h_eff_w_k, h_wind, a_eff_m2, rmse_c, sample_days,
                sensor_resolution_c, temp_quant_offset_c, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                model_label,
                json.dumps(payload),
                json.dumps(salon.get("param_se") if m_type == "salon" else {}),
                salon.get("tau_fast_h") if m_type == "salon" else None,
                salon.get("tau_slow_h") if m_type == "salon" else payload.get("tau_h"),
                salon.get("h_eff_w_k") if m_type == "salon" else None,
                salon.get("h_wind") if m_type == "salon" else None,
                salon.get("a_eff_m2") if m_type == "salon" else None,
                salon.get("rmse_c") if m_type == "salon" else None,
                salon.get("sample_days", 0),
                salon.get("sensor_resolution_c", 1.0),
                salon.get("temp_quant_offset_c", 0.0),
                now_ts,
            ),
        )
    conn.commit()


def calibrate_and_store_thermal_models(conn: Any | None = None, mode: str | None = None) -> dict[str, Any]:
    """Identifie le modèle 2R2C Salon + 3 zones SX/DX sur 45 j de telemetry_15m et stocke dans thermal_model."""
    sconn = get_sys_db()
    try:
        hp_r = sconn.execute("SELECT temp_sensor_mode, temp_quant_offset_c FROM house_profile WHERE id = 1").fetchone()
        sec_r = sconn.execute("SELECT energy_type, coverage_scope, setback_temp_c FROM secondary_heating_profile WHERE id = 1").fetchone()
    finally:
        sconn.close()

    sensor_mode = str(hp_r["temp_sensor_mode"]) if hp_r else "round"
    q_offset = float(hp_r["temp_quant_offset_c"] or 0.0) if hp_r else 0.0
    has_sec = bool(sec_r and str(sec_r["energy_type"] or "none") != "none")
    cov_scope = str(sec_r["coverage_scope"]) if sec_r else "shared"
    t_sec = float(sec_r["setback_temp_c"]) if (sec_r and sec_r["setback_temp_c"] is not None) else 17.0

    own_conn = conn is None
    active_m = mode or get_active_mode()
    db_conn = conn if conn is not None else get_db(active_m)
    try:
        rows = db_conn.execute(
            "SELECT * FROM telemetry_15m ORDER BY bucket_utc DESC LIMIT 4320"
        ).fetchall()
        buckets = normalize_15m_buckets(list(reversed(rows)), sensor_mode=sensor_mode, quant_offset_c=q_offset)
        salon = identify_salon_thermal_model(
            buckets,
            sensor_mode=sensor_mode,
            quant_offset_c=q_offset,
            t_sec_setback_c=t_sec,
            has_secondary=has_sec,
            coverage_scope=cov_scope,
        )
        zones = evaluate_3zone_balancing(buckets)
        now_ts = int(time.time())
        _persist_thermal_models_db(db_conn, salon, zones, now_ts)
        from analytics.forecast import refresh_forecast_cache

        refresh_forecast_cache(conn=db_conn, mode=active_m)
    finally:
        if own_conn:
            db_conn.close()

    with _thermal_cache_lock:
        _thermal_cache["salon_model"] = salon
        _thermal_cache["zones_balancing"] = zones
        _thermal_cache["updated_at"] = int(time.time())
    return {"salon_model": salon, "zones_balancing": zones}


def update_open_window_from_conn(conn: Any, latest_record: dict[str, Any]) -> dict[str, Any]:
    """Évalue l'alerte fenêtre ouverte à partir des 20 dernières minutes de telemetry (sans écriture poêle)."""
    now_ep = int(latest_record.get("epoch") or time.time())
    rows = conn.execute(
        """
        SELECT epoch, timestamp, status_code, temp_ambient, weather_temp_ext, sensor_glitch_mask
        FROM telemetry
        WHERE epoch >= ? AND epoch <= ?
        ORDER BY epoch ASC
        """,
        (now_ep - 1200, now_ep),
    ).fetchall()
    res = detect_open_window_event(rows)
    with _thermal_cache_lock:
        _thermal_cache["open_window"] = res
    return res


def get_cached_thermal_summary() -> dict[str, Any]:
    """Retourne le résumé thermique et d'équilibrage 3 zones en cache mémoire (0 connexion SQLite)."""
    with _thermal_cache_lock:
        return {
            "salon_model": _thermal_cache.get("salon_model"),
            "zones_balancing": _thermal_cache.get("zones_balancing"),
            "open_window": dict(_thermal_cache.get("open_window") or {}),
            "updated_at": _thermal_cache.get("updated_at", 0),
        }
