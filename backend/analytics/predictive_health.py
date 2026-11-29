"""Supervision prédictive Lot 4 : compensation vent coaxiale, Phase I, EWMA/CUSUM, RUL Theil-Sen et matrice AL02..AL18."""
from datetime import datetime
import math
import statistics
import threading
import time
from typing import Any

from scipy.stats import theilslopes

from analytics.stability import (
    compute_kaero,
    compute_siegert_and_exchange,
    filter_stationary_work_samples,
)
from database import get_active_mode, get_db

_HEALTH_CACHE_LOCK = threading.RLock()
_HEALTH_CACHE: dict[str, Any] = {}

STATE_RANK = {"OK": 0, "WATCH": 1, "WARNING": 2, "CRITICAL": 3}

PRECURSOR_GUIDANCE: dict[str, dict[str, str]] = {
    "AL02": {
        "title": "Précurseur AL02 — Allumage lent / bougie / brasier",
        "advice": "Nettoyer les trous du brasier, vérifier position bougie et sécheresse granulés.",
        "menu_path": "ENTRETIEN FOYER >> BRASIER & BOUGIE",
    },
    "AL03_AL07_AL09": {
        "title": "Précurseur AL03 / AL07-09 — Alimentation granulés & fines",
        "advice": "Aspirer les fines au fond de la trémie (tous les 2-3 sacs), vérifier l'absence de corps étranger.",
        "menu_path": "TRÉMIE >> NETTOYAGE FINES",
    },
    "AL04": {
        "title": "Précurseur AL04 — Échange thermique & température fumées",
        "advice": "Tirer les tirettes d'échangeur 3 à 5 fois à froid, contrôler le ventilateur tangentiel.",
        "menu_path": "MENU 00 >> RÉGLAGE VENTILATION / TIRETTES ÉCHANGEUR",
    },
    "AL05_AL06_AL28": {
        "title": "Précurseur AL05 / AL06 / AL28 — Extracteur & encodeur",
        "advice": "Dépoussiérer la volute d'extraction, vérifier roulements et câble encodeur.",
        "menu_path": "DIAGNOSTIC >> EXTRACTEUR FUMÉES (TR/MIN)",
    },
    "AL11_AL13": {
        "title": "Précurseur AL11 / AL13 — Conduit coaxial 80/130 & dépression",
        "advice": "Nettoyer T de visite coaxial, brasier et conduit ; test de la feuille A4 sur le joint de porte.",
        "menu_path": "CONDUIT COAXIAL 80/130 >> T DE VISITE & JOINT DE PORTE",
    },
    "AL18_32768": {
        "title": "Précurseur AL18 — Défauts sondes & sentinelle 32768",
        "advice": "Contrôler la connectique sonde (spray contact) et le tube silicone pressostat.",
        "menu_path": "DIAGNOSTIC >> SONDE K / PRESSOSTAT PA",
    },
}


def get_cached_health_summary() -> dict[str, Any]:
    """Retourne un instantané en mémoire de la santé prédictive sans ouvrir SQLite."""
    with _HEALTH_CACHE_LOCK:
        return dict(_HEALTH_CACHE)


def _set_cached_health_summary(summary: dict[str, Any]) -> None:
    with _HEALTH_CACHE_LOCK:
        _HEALTH_CACHE.clear()
        _HEALTH_CACHE.update(summary)


def _row_epoch(row: dict[str, Any]) -> int:
    ep = row.get("epoch")
    if ep is None:
        ep = row.get("bucket_start_utc")
    if ep is None:
        ep = row.get("bucket_utc")
    try:
        return int(ep) if ep is not None else 0
    except (TypeError, ValueError):
        return 0


def is_storm_sample(wind_kmh: float | None, gusts_kmh: float | None = None) -> bool:
    """Masque tempête coaxiale : vent moyen > 40 km/h ou rafales > 55 km/h."""
    w = float(wind_kmh or 0.0)
    g = float(gusts_kmh or 0.0)
    return w > 40.0 or g > 55.0


def _day_bucket_key(sample: dict[str, Any]) -> str:
    if sample.get("day_idx") is not None:
        return f"D{int(sample['day_idx']):05d}"
    return datetime.fromtimestamp(int(sample["epoch"])).strftime("%Y-%m-%d")


def aggregate_daily_health_series(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrège par jour les échantillons stationnaires en isolant les journées 100 % tempête."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for s in samples:
        buckets.setdefault(_day_bucket_key(s), []).append(s)

    daily: list[dict[str, Any]] = []
    for idx, key in enumerate(sorted(buckets.keys())):
        pts = buckets[key]
        calm = [p for p in pts if not is_storm_sample(p.get("wind_kmh"), p.get("gusts_kmh"))]
        used = calm if calm else pts
        daily.append({
            "day_seq": idx,
            "date_iso": key,
            "storm_masked": len(calm) == 0,
            "sample_count": len(used),
            "k_aero_raw": round(float(statistics.median(p["k_aero"] for p in used)), 2),
            "delta_t_fumes_c": round(float(statistics.median(p["delta_t_fumes_c"] for p in used)), 2),
            "r_ech": round(float(statistics.median(p["r_ech"] for p in used)), 4),
            "wind_kmh": round(float(statistics.median(p["wind_kmh"] for p in used)), 1),
            "wind_sq": round(float(statistics.median((float(p["wind_kmh"]) ** 2) for p in used)), 1),
            "power_med": int(round(float(statistics.median(p["power_actual"] for p in used)))),
        })
    return daily


def fit_wind_quad_coeff(daily_pts: list[dict[str, Any]]) -> float:
    """Estime c_w >= 0 sur les différences inter-jours calmes pour compenser K_aero - c_w * v^2."""
    calm = [d for d in daily_pts if not d.get("storm_masked")]
    if len(calm) < 3:
        return 0.0
    dw2: list[float] = []
    dk: list[float] = []
    for i in range(1, len(calm)):
        diff_w2 = float(calm[i]["wind_sq"]) - float(calm[i - 1]["wind_sq"])
        diff_k = float(calm[i]["k_aero_raw"]) - float(calm[i - 1]["k_aero_raw"])
        if abs(diff_w2) >= 25.0:
            dw2.append(diff_w2)
            dk.append(diff_k)
    if len(dw2) >= 4:
        slope, _, _, _ = theilslopes(dk, dw2)
        if math.isfinite(float(slope)):
            return round(max(0.0, min(2.5, float(slope))), 4)
    w2_vals = [float(d["wind_sq"]) for d in calm]
    k_vals = [float(d["k_aero_raw"]) for d in calm]
    if max(w2_vals) - min(w2_vals) >= 100.0 and len(calm) <= 10:
        slope, _, _, _ = theilslopes(k_vals, w2_vals)
        if math.isfinite(float(slope)):
            return round(max(0.0, min(2.5, float(slope))), 4)
    return 0.0


def apply_wind_compensation(daily_pts: list[dict[str, Any]], coeff_cw: float) -> list[dict[str, Any]]:
    """Applique K_aero,corr = K_aero - c_w * v^2 sur chaque journée."""
    out: list[dict[str, Any]] = []
    for d in daily_pts:
        corr = round(max(100.0, float(d["k_aero_raw"]) - coeff_cw * float(d["wind_sq"])), 2)
        item = dict(d)
        item["k_aero_corr"] = corr
        out.append(item)
    return out


def compute_phase1_baseline(
    calm_values: list[float],
    prior_median: float | None = None,
    min_sigma: float = 2.0,
    rel_min_sigma: float = 0.0,
) -> tuple[float, float]:
    """Calcule la baseline bayésienne Phase I (med + prior n=3) et sigma robuste par MAD."""
    vals = [float(v) for v in calm_values[:8]]
    n = len(vals)
    if n == 0:
        mu = float(prior_median if prior_median is not None else 0.0)
        return round(mu, 2), round(max(min_sigma, abs(mu) * rel_min_sigma), 2)
    med = float(statistics.median(vals))
    prior = float(prior_median) if prior_median is not None else (2450.0 if med > 1200.0 else 590.0)
    mu_0 = ((n * med) + (3.0 * prior)) / (n + 3.0)
    mad = float(statistics.median(abs(v - med) for v in vals))
    sigma = max(float(min_sigma), float(rel_min_sigma) * abs(mu_0), 1.4826 * mad)
    return round(mu_0, 2), round(sigma, 2)


def _classify_drift_day(
    val: float,
    mu_0: float,
    ewma_z: float,
    cusum_s: float,
    watch_lim: float,
    warn_lim: float,
    crit_lim: float,
    is_relative_pct: bool,
) -> tuple[str, bool]:
    delta = ((val - mu_0) / max(1.0, abs(mu_0))) if is_relative_pct else (val - mu_0)
    stat_hit = ewma_z > 1.05 or cusum_s > 5.5
    if delta >= crit_lim:
        return "CRITICAL", True
    if delta >= warn_lim:
        return "WARNING", True
    if delta >= watch_lim or (stat_hit and delta >= watch_lim * 0.5):
        return "WATCH", True
    return "OK", False


def evaluate_drift_control_chart(
    daily_points: list[dict[str, Any]],
    metric_key: str,
    mu_0: float,
    sigma_0: float,
    watch_limit: float,
    warn_limit: float,
    crit_limit: float,
    is_relative_pct: bool = False,
) -> dict[str, Any]:
    """Double carte EWMA (lambda=0.20, L=3.15) + CUSUM (k=0.5s, h=5.5s) avec hystérésis 2 j."""
    lam = 0.20
    ewma_z = 0.0
    cusum_s = 0.0
    consec = 0
    alert_state = "OK"
    sig = max(0.5, float(sigma_0))
    history_states: list[str] = []

    for pt in daily_points:
        if pt.get("storm_masked"):
            history_states.append(alert_state)
            continue
        val = float(pt[metric_key])
        z_t = (val - mu_0) / sig
        ewma_z = lam * z_t + (1.0 - lam) * ewma_z
        cusum_s = max(0.0, cusum_s + (z_t - 0.5))
        cand_state, triggered = _classify_drift_day(
            val, mu_0, ewma_z, cusum_s, watch_limit, warn_limit, crit_limit, is_relative_pct
        )
        if triggered:
            consec += 1
            if consec >= 2:
                alert_state = cand_state
        else:
            consec = 0
            alert_state = "OK"
        history_states.append(alert_state)

    return {
        "ewma_z": round(ewma_z, 3),
        "cusum_s": round(cusum_s, 3),
        "consec_exceed": consec,
        "alert_state": alert_state,
        "history_states": history_states,
    }


def project_rul_theilsen(
    valid_day_xy: list[tuple[float, float]],
    alarm_threshold: float,
) -> dict[str, Any]:
    """Projette la durée de vie restante (RUL en jours) via pente robuste de Theil-Sen sur 18 j."""
    pts = valid_day_xy[-18:]
    if len(pts) < 5:
        return {"rul_days": None, "slope_per_day": 0.0, "y_hat_last": None}
    xs = [float(x) for x, _ in pts]
    ys = [float(y) for _, y in pts]
    slope, intercept, _, _ = theilslopes(ys, xs)
    m = float(slope) if math.isfinite(float(slope)) else 0.0
    b = float(intercept) if math.isfinite(float(intercept)) else float(ys[-1])
    y_hat = b + m * xs[-1]
    if m <= 1e-6:
        return {"rul_days": None, "slope_per_day": round(m, 4), "y_hat_last": round(y_hat, 2)}
    rul = min(365.0, max(0.0, (float(alarm_threshold) - y_hat) / m))
    return {"rul_days": round(rul, 1), "slope_per_day": round(m, 4), "y_hat_last": round(y_hat, 2)}


def _extract_ignition_durations(rows: list[dict[str, Any]]) -> list[float]:
    durations: list[float] = []
    ign_start: int | None = None
    for row in rows:
        explicit = row.get("ignition_duration_s")
        if explicit is not None and float(explicit) > 0:
            durations.append(float(explicit))
            continue
        st = int(row.get("status_code") or 0)
        ep = _row_epoch(row)
        if st in (1, 2, 3, 4) and ign_start is None:
            ign_start = ep
        elif st == 5 and ign_start is not None:
            dur = ep - ign_start
            if 60 <= dur <= 3600:
                durations.append(float(dur))
            ign_start = None
        elif st in (0, 6, 7, 8, 9, 10):
            ign_start = None
    return durations


def _eval_al02_ignition(rows: list[dict[str, Any]]) -> dict[str, Any]:
    durs = _extract_ignition_durations(rows)
    if not durs:
        return {"family": "AL02", "state": "OK", "ewma_s": None, "baseline_s": 420.0, "slow_recent": 0, **PRECURSOR_GUIDANCE["AL02"]}
    baseline = float(statistics.median(durs[:8])) if len(durs) >= 3 else 420.0
    baseline = max(180.0, baseline)
    ewma_d = durs[0]
    for d in durs[1:]:
        ewma_d = 0.30 * d + 0.70 * ewma_d
    slow_recent = sum(1 for d in durs[-3:] if d > 660.0)
    ratio = ewma_d / baseline
    state = "OK"
    if len(durs) >= 3 and (slow_recent >= 3 or ratio > 1.35):
        state = "WARNING"
    elif ratio > 1.20 or any(d > 660.0 for d in durs[-3:]):
        state = "WATCH"
    return {
        "family": "AL02",
        "state": state,
        "ewma_s": round(ewma_d, 1),
        "baseline_s": round(baseline, 1),
        "slow_recent": slow_recent,
        **PRECURSOR_GUIDANCE["AL02"],
    }


def _eval_al03_feed(rows: list[dict[str, Any]], min_k_obs: float | None = None) -> dict[str, Any]:
    deltas: list[float] = []
    micro_ext = 0
    prev_st = None
    for r in rows[-96:]:
        st = int(r.get("status_code") or 0)
        pwr = int(r.get("power_actual") or 0)
        tk = r.get("temp_probe_k")
        if prev_st == 5 and st in (6, 7, 8, 10) and int(r.get("popup_door_open") or 0) == 0:
            micro_ext += 1
        prev_st = st
        if st == 5 and 1 <= pwr <= 7 and tk is not None and float(tk) < 32700.0:
            expected_k = 380.0 + (30.0 * pwr)
            deltas.append(float(tk) - expected_k)

    cusum_neg = 0.0
    for d in deltas:
        z = (-d) / 15.0
        cusum_neg = max(0.0, cusum_neg + (z - 0.5))
    med_delta = float(statistics.median(deltas[-12:])) if deltas else 0.0
    state = "OK"
    if (cusum_neg >= 5.5 and med_delta <= -45.0) or (min_k_obs is not None and min_k_obs < 0.80):
        state = "WARNING"
    elif (cusum_neg >= 3.0 and med_delta <= -25.0) or micro_ext >= 2 or (min_k_obs is not None and min_k_obs < 0.88):
        state = "WATCH"
    return {
        "family": "AL03_AL07_AL09",
        "state": state,
        "flame_delta_c": round(med_delta, 1),
        "cusum_neg": round(cusum_neg, 2),
        "micro_extinctions": micro_ext,
        "min_k_obs": min_k_obs,
        **PRECURSOR_GUIDANCE["AL03_AL07_AL09"],
    }


def _max_stage_rpm_jitter(rpms_by_pwr: dict[int, list[float]]) -> float:
    stds = [float(statistics.stdev(vals)) for vals in rpms_by_pwr.values() if len(vals) >= 5]
    return max(stds, default=0.0)


def _eval_al05_extractor(rows: list[dict[str, Any]]) -> dict[str, Any]:
    recent = [r for r in rows if int(r.get("status_code") or 0) == 5]
    if not recent:
        return {"family": "AL05_AL06_AL28", "state": "OK", "dropouts_24h": 0, "jitter_max_rpm": 0.0, **PRECURSOR_GUIDANCE["AL05_AL06_AL28"]}
    cutoff = _row_epoch(recent[-1]) - 86400
    win24 = [r for r in recent if _row_epoch(r) >= cutoff]

    dropouts = 0
    rpms_by_pwr: dict[int, list[float]] = {}
    prev_rpm, prev_pwr, prev_ep = None, None, 0
    for r in win24:
        rpm = float(r.get("exhaust_rpm") or 0.0)
        pwr = int(r.get("power_actual") or 0)
        ep = _row_epoch(r)
        is_jump = prev_rpm is not None and prev_pwr == pwr and (ep - prev_ep) <= 960 and abs(rpm - prev_rpm) > 150.0
        if rpm <= 0.0 or is_jump:
            dropouts += 1
        if rpm > 0.0 and 1 <= pwr <= 7:
            rpms_by_pwr.setdefault(pwr, []).append(rpm)
        prev_rpm, prev_pwr, prev_ep = rpm, pwr, ep

    max_std = _max_stage_rpm_jitter(rpms_by_pwr)
    state = "CRITICAL" if (dropouts >= 6 or max_std >= 80.0) else (
        "WARNING" if (dropouts >= 3 or max_std >= 55.0) else (
            "WATCH" if (dropouts >= 1 or max_std >= 25.0) else "OK"
        )
    )
    return {
        "family": "AL05_AL06_AL28",
        "state": state,
        "dropouts_24h": dropouts,
        "jitter_max_rpm": round(max_std, 1),
        **PRECURSOR_GUIDANCE["AL05_AL06_AL28"],
    }


def _eval_al18_glitches(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"family": "AL18_32768", "state": "OK", "glitches_24h": 0, "fault_popups_24h": 0, **PRECURSOR_GUIDANCE["AL18_32768"]}
    max_ep = max(_row_epoch(r) for r in rows)
    win24 = [r for r in rows if _row_epoch(r) >= max_ep - 86400]
    glitches = 0
    fault_popups = 0
    prev_tf: float | None = None
    prev_ep = 0
    prev_pwr: int | None = None

    for r in win24:
        ep = _row_epoch(r)
        tf = r.get("temp_fumes")
        tk = r.get("temp_probe_k")
        mask = int(r.get("sensor_glitch_mask") or 0)
        has_32768 = mask != 0 or (tf is not None and float(tf) >= 32700.0) or (tk is not None and float(tk) >= 32700.0)
        jump = (
            prev_tf is not None
            and tf is not None
            and float(tf) < 32700.0
            and prev_pwr == int(r.get("power_actual") or 0)
            and 0 < (ep - prev_ep) <= 180
            and abs(float(tf) - prev_tf) / max(0.5, (ep - prev_ep) / 60.0) > 40.0
        )
        if has_32768 or jump:
            glitches += 1
        if int(r.get("popup_pa_fault") or 0) or int(r.get("popup_tcj_fault") or 0) or int(r.get("popup_tck_fault") or 0):
            fault_popups += 1
        if tf is not None and float(tf) < 32700.0:
            prev_tf, prev_ep, prev_pwr = float(tf), ep, int(r.get("power_actual") or 0)

    state = "OK"
    if glitches >= 6 or fault_popups >= 3:
        state = "CRITICAL"
    elif glitches >= 3 or fault_popups >= 1:
        state = "WARNING"
    elif glitches >= 1:
        state = "WATCH"
    return {
        "family": "AL18_32768",
        "state": state,
        "glitches_24h": glitches,
        "fault_popups_24h": fault_popups,
        **PRECURSOR_GUIDANCE["AL18_32768"],
    }


def _check_unvented_overheat(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "OK"
    max_ep = max(_row_epoch(r) for r in rows)
    win24 = [r for r in rows if _row_epoch(r) >= max_ep - 86400]
    worst = "OK"
    for r in win24:
        if int(r.get("status_code") or 0) != 5 or int(r.get("power_actual") or 0) < 1:
            continue
        tf = r.get("temp_fumes")
        if tf is None or float(tf) >= 32700.0:
            continue
        if int(r.get("vent_front_actual") or 0) == 0 and float(tf) > 175.0:
            worst = "CRITICAL" if float(tf) > 190.0 else ("WARNING" if worst != "CRITICAL" else worst)
    return worst


def _check_gasket_vmc_drop(daily_corr: list[dict[str, Any]], samples: list[dict[str, Any]], mu_ka: float) -> bool:
    if not samples:
        return False
    cutoff = max(int(s["epoch"]) for s in samples) - 86400
    calm_p1 = [
        s for s in samples
        if int(s["epoch"]) >= cutoff
        and s["power_actual"] == 1
        and not is_storm_sample(s.get("wind_kmh"), s.get("gusts_kmh"))
    ]
    if not calm_p1:
        return False
    med_dep = float(statistics.median(s["depression_pa"] for s in calm_p1))
    last_ka = float(daily_corr[-1]["k_aero_corr"]) if daily_corr else mu_ka
    return med_dep < 1.75 and last_ka < (0.95 * max(100.0, mu_ka))


def evaluate_predictive_precursors(
    raw_rows: list[dict[str, Any]],
    *,
    min_k_obs: float | None = None,
    annual_ref_kg: float = 2000.0,
    bag_price_eur: float = 5.78,
) -> dict[str, Any]:
    """Évalue la suite prédictive Lot 4 sur une série de trames (100 % lecture seule)."""
    samples = filter_stationary_work_samples(raw_rows)
    daily_raw = aggregate_daily_health_series(samples)
    cw = fit_wind_quad_coeff(daily_raw)
    daily_corr = apply_wind_compensation(daily_raw, cw)

    calm_days = [d for d in daily_corr if not d["storm_masked"]]
    phase1_ka = [d["k_aero_corr"] for d in calm_days[:8] if d["wind_kmh"] <= 35.0] or [d["k_aero_corr"] for d in calm_days[:8]]
    phase1_tf = [d["delta_t_fumes_c"] for d in calm_days[:8] if d["wind_kmh"] <= 35.0] or [d["delta_t_fumes_c"] for d in calm_days[:8]]

    mu_ka, sig_ka = compute_phase1_baseline(phase1_ka, prior_median=None, min_sigma=25.0, rel_min_sigma=0.025)
    mu_tf, sig_tf = compute_phase1_baseline(phase1_tf, prior_median=0.0, min_sigma=2.0, rel_min_sigma=0.0)

    ka_chart = evaluate_drift_control_chart(
        daily_corr, "k_aero_corr", mu_ka, sig_ka, 0.30, 0.55, 0.75, is_relative_pct=True
    )
    tf_chart = evaluate_drift_control_chart(
        daily_corr, "delta_t_fumes_c", mu_tf, sig_tf, 20.0, 35.0, 45.0, is_relative_pct=False
    )

    valid_ka_xy = [(float(d["day_seq"]), float(d["k_aero_corr"])) for d in calm_days]
    valid_tf_xy = [(float(d["day_seq"]), float(d["delta_t_fumes_c"])) for d in calm_days]
    rul_ka = project_rul_theilsen(valid_ka_xy, mu_ka * 1.75)
    rul_tf = project_rul_theilsen(valid_tf_xy, mu_tf + 45.0)

    al11_state = ka_chart["alert_state"]
    gasket_drop = _check_gasket_vmc_drop(daily_corr, samples, mu_ka)
    if gasket_drop and STATE_RANK[al11_state] < STATE_RANK["WARNING"]:
        al11_state = "WARNING"

    unvent_state = _check_unvented_overheat(raw_rows)
    al04_state = tf_chart["alert_state"]
    if STATE_RANK[unvent_state] > STATE_RANK[al04_state]:
        al04_state = unvent_state

    last_sample = samples[-1] if samples else None
    siegert = (
        compute_siegert_and_exchange(
            last_sample["temp_fumes"],
            last_sample["temp_probe_k"],
            last_sample["temp_ambient"],
            last_sample["power_actual"],
            annual_ref_kg=annual_ref_kg,
            bag_price_eur=bag_price_eur,
        )
        if last_sample
        else None
    )

    precursors = [
        _eval_al02_ignition(raw_rows),
        _eval_al03_feed(raw_rows, min_k_obs=min_k_obs),
        {
            "family": "AL04",
            "state": al04_state,
            "delta_t_fumes_c": daily_corr[-1]["delta_t_fumes_c"] if daily_corr else None,
            "r_ech": daily_corr[-1]["r_ech"] if daily_corr else None,
            "unvented_overheat": unvent_state != "OK",
            "ewma_z": tf_chart["ewma_z"],
            "cusum_s": tf_chart["cusum_s"],
            "consec_exceed": tf_chart["consec_exceed"],
            "rul_days": rul_tf["rul_days"],
            **PRECURSOR_GUIDANCE["AL04"],
        },
        _eval_al05_extractor(raw_rows),
        {
            "family": "AL11_AL13",
            "state": al11_state,
            "k_aero_corr": daily_corr[-1]["k_aero_corr"] if daily_corr else None,
            "baseline_kaero": mu_ka,
            "wind_quad_coeff": cw,
            "gasket_drop_detected": gasket_drop,
            "ewma_z": ka_chart["ewma_z"],
            "cusum_s": ka_chart["cusum_s"],
            "consec_exceed": ka_chart["consec_exceed"],
            "rul_days": rul_ka["rul_days"],
            **PRECURSOR_GUIDANCE["AL11_AL13"],
        },
        _eval_al18_glitches(raw_rows),
    ]

    overall = max(precursors, key=lambda p: STATE_RANK[p["state"]])["state"]
    ruls = [r for r in (rul_ka["rul_days"], rul_tf["rul_days"]) if r is not None]
    min_rul = min(ruls) if ruls else None

    return {
        "overall_state": overall,
        "k_aero": daily_corr[-1]["k_aero_corr"] if daily_corr else (compute_kaero(
            raw_rows[-1].get("exhaust_rpm") if raw_rows else None,
            raw_rows[-1].get("depression_pa") if raw_rows else None,
            raw_rows[-1].get("temp_fumes") if raw_rows else None,
        ) if raw_rows else None),
        "baseline_kaero": mu_ka,
        "sigma_kaero": sig_ka,
        "baseline_delta_t_fumes": mu_tf,
        "sigma_delta_t_fumes": sig_tf,
        "wind_quad_coeff": cw,
        "min_rul_days": min_rul,
        "rul_kaero_days": rul_ka["rul_days"],
        "rul_tfumes_days": rul_tf["rul_days"],
        "siegert": siegert,
        "sensor_glitches_24h": next(p["glitches_24h"] for p in precursors if p["family"] == "AL18_32768"),
        "calm_days_count": len(calm_days),
        "storm_days_masked": sum(1 for d in daily_corr if d["storm_masked"]),
        "precursors": precursors,
        "daily_series": daily_corr,
    }


def _latest_baseline_reset_event(conn: Any) -> tuple[int, int]:
    row = conn.execute(
        """
        SELECT id, ts_utc FROM maintenance_events
        WHERE appliance_scope = 'stove' AND resets_baseline = 1
        ORDER BY ts_utc DESC, id DESC LIMIT 1
        """
    ).fetchone()
    if not row:
        return 0, 0
    return int(row["id"]), int(row["ts_utc"])


def _persist_health_baselines(
    conn: Any,
    res: dict[str, Any],
    maint_id: int,
    since_ts: int,
) -> None:
    al11 = next(p for p in res["precursors"] if p["family"] == "AL11_AL13")
    al04 = next(p for p in res["precursors"] if p["family"] == "AL04")
    al18 = next(p for p in res["precursors"] if p["family"] == "AL18_32768")
    b_date = datetime.fromtimestamp(since_ts if since_ts > 0 else time.time()).strftime("%Y-%m-%d")

    entries = [
        ("k_aero", 0, res["baseline_kaero"], res["sigma_kaero"], res["wind_quad_coeff"], al11["ewma_z"], al11["cusum_s"], al11["consec_exceed"], al11["state"], al11["rul_days"]),
        ("delta_t_fumes", 0, res["baseline_delta_t_fumes"], res["sigma_delta_t_fumes"], 0.0, al04["ewma_z"], al04["cusum_s"], al04["consec_exceed"], al04["state"], al04["rul_days"]),
        ("sensor_glitches_24h", 0, 0.0, 1.0, 0.0, float(al18["glitches_24h"]), float(al18["fault_popups_24h"]), 0, al18["state"], None),
    ]
    for m_name, pwr, mu, sig, cw, ez, cs, cons, st, rul in entries:
        conn.execute(
            """
            INSERT INTO health_baselines (
                metric_name, power_level, baseline_median, mad_sigma, wind_quad_coeff,
                ewma_z, cusum_s, consec_exceed, alert_state, last_rul_days, baseline_date, maintenance_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(metric_name, power_level) DO UPDATE SET
                baseline_median = excluded.baseline_median,
                mad_sigma = excluded.mad_sigma,
                wind_quad_coeff = excluded.wind_quad_coeff,
                ewma_z = excluded.ewma_z,
                cusum_s = excluded.cusum_s,
                consec_exceed = excluded.consec_exceed,
                alert_state = excluded.alert_state,
                last_rul_days = excluded.last_rul_days,
                baseline_date = excluded.baseline_date,
                maintenance_id = excluded.maintenance_id
            """,
            (m_name, pwr, mu, sig, cw, ez, cs, cons, st, rul, b_date, maint_id),
        )
    conn.commit()


def evaluate_and_persist_predictive_health(
    conn: Any = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Évalue la santé prédictive depuis le dernier entretien resets_baseline=1 et persiste health_baselines."""
    own_conn = conn is None
    if own_conn:
        conn = get_db(mode or get_active_mode())
    try:
        maint_id, since_ts = _latest_baseline_reset_event(conn)
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT epoch, status_code, power_actual, temp_ambient, temp_fumes, temp_probe_k,
                       exhaust_rpm, depression_pa, vent_front_actual, alarm_code, sensor_glitch_mask,
                       popup_door_open, popup_pa_fault, popup_tcj_fault, popup_tck_fault,
                       weather_wind_kmh, weather_gusts_kmh
                FROM telemetry
                WHERE epoch >= ? AND status_code != -1
                ORDER BY epoch ASC
                """,
                (since_ts,),
            ).fetchall()
        ]
        k_row = conn.execute(
            "SELECT MIN(computed_k_obs) FROM pellet_refills WHERE ts_utc >= ? AND computed_k_obs IS NOT NULL",
            (since_ts,),
        ).fetchone()
        min_k_obs = float(k_row[0]) if (k_row and k_row[0] is not None) else None
        res = evaluate_predictive_precursors(rows, min_k_obs=min_k_obs)
        res["maintenance_id"] = maint_id
        _persist_health_baselines(conn, res, maint_id, since_ts)
        _set_cached_health_summary(res)
        return res
    finally:
        if own_conn:
            conn.close()


def update_realtime_health_from_conn(conn: Any, record: dict[str, Any]) -> dict[str, Any]:
    """Mise à jour légère par cycle de télémétrie (glitches 24h, AL04 fan=0, K_aero instantané)."""
    ep = int(record.get("epoch") or time.time())
    cutoff = ep - 86400
    row = conn.execute(
        """
        SELECT COUNT(*) AS g_cnt,
               SUM(CASE WHEN popup_pa_fault = 1 OR popup_tcj_fault = 1 OR popup_tck_fault = 1 THEN 1 ELSE 0 END) AS p_cnt
        FROM telemetry
        WHERE epoch >= ? AND (sensor_glitch_mask != 0 OR popup_pa_fault = 1 OR popup_tcj_fault = 1 OR popup_tck_fault = 1)
        """,
        (cutoff,),
    ).fetchone()
    glitches_24h = int(row["g_cnt"] or 0) if row else 0
    popups_24h = int(row["p_cnt"] or 0) if row else 0
    k_inst = compute_kaero(record.get("exhaust_rpm"), record.get("depression_pa"), record.get("temp_fumes"))

    cached = get_cached_health_summary()
    if k_inst is not None:
        cached["k_aero"] = k_inst
    cached["sensor_glitches_24h"] = glitches_24h
    cached["fault_popups_24h"] = popups_24h
    tf = record.get("temp_fumes")
    cached["unvented_overheat"] = (
        int(record.get("status_code") or 0) == 5
        and int(record.get("power_actual") or 0) >= 1
        and int(record.get("vent_front_actual") or 0) == 0
        and tf is not None
        and float(tf) < 32700.0
        and float(tf) > 175.0
    )
    _set_cached_health_summary(cached)
    return cached
