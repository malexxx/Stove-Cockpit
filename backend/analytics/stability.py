"""Détection de stabilité thermique/puissance, filtre stationnaire et métriques physiques K_aero / Siegert."""
import statistics
from typing import Any

REF_SMOKE_TEMPS_C: dict[int, float] = {
    1: 101.0,
    2: 112.17,
    3: 123.33,
    4: 134.5,
    5: 145.67,
    6: 156.83,
    7: 168.0,
}

_SENTINEL_LIMIT = 32700.0
_SIEGERT_A1 = 0.65
_SIEGERT_CO2_PCT = 9.5
_SIEGERT_B_BIMSCHV = 0.009


def _as_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return None if f >= _SENTINEL_LIMIT else f
    except (TypeError, ValueError):
        return None


def compute_kaero(
    exhaust_rpm: float | None,
    depression_pa: float | None,
    temp_fumes_c: float | None,
) -> float | None:
    """Calcule l'indice aérodynamique invariant K_aero = RPM^2 / (DeltaP * (T_fumes + 273.15))."""
    rpm = _as_float(exhaust_rpm)
    dep = _as_float(depression_pa)
    tf = _as_float(temp_fumes_c)
    if rpm is None or dep is None or tf is None:
        return None
    if rpm <= 100.0 or dep <= 0.15 or tf <= 40.0 or tf > 350.0:
        return None
    return round((rpm * rpm) / (dep * (tf + 273.15)), 2)


def compute_siegert_and_exchange(
    temp_fumes_c: float,
    temp_probe_k_c: float,
    temp_amb_c: float,
    power_actual: int,
    annual_ref_kg: float = 2000.0,
    bag_price_eur: float = 5.78,
) -> dict[str, Any]:
    """Calcule DeltaT_fumes, R_ech et pertes sensibles indicatives de Siegert (sans sonde lambda)."""
    p_idx = max(1, min(7, int(power_actual or 4)))
    ref_fumes = REF_SMOKE_TEMPS_C[p_idx]
    delta_t_fumes = round(float(temp_fumes_c) - ref_fumes, 2)
    denom = max(10.0, float(temp_probe_k_c) - float(temp_amb_c))
    r_ech = round((float(temp_probe_k_c) - float(temp_fumes_c)) / denom, 4)

    dt_amb = max(0.0, float(temp_fumes_c) - float(temp_amb_c))
    coeff_dry = _SIEGERT_A1 / _SIEGERT_CO2_PCT
    loss_dry = round(dt_amb * coeff_dry, 2)
    loss_bimschv = round(dt_amb * (coeff_dry + _SIEGERT_B_BIMSCHV), 2)
    excess_loss = max(0.0, delta_t_fumes * (coeff_dry + (_SIEGERT_B_BIMSCHV / 2.0)))
    extra_kg = round(max(0.0, float(annual_ref_kg)) * (excess_loss / 100.0), 1)
    extra_eur = round(extra_kg * (max(0.1, float(bag_price_eur)) / 15.0), 2)

    return {
        "power_actual": p_idx,
        "ref_fumes_c": ref_fumes,
        "delta_t_fumes_c": delta_t_fumes,
        "r_ech": r_ech,
        "loss_dry_pct": loss_dry,
        "loss_bimschv_pct": loss_bimschv,
        "excess_loss_pct": round(excess_loss, 2),
        "extra_kg_per_year_est": extra_kg,
        "extra_eur_per_year_est": extra_eur,
        "indicative_no_lambda": True,
    }


def _row_epoch(row: dict[str, Any]) -> int | None:
    ep = row.get("epoch")
    if ep is None:
        ep = row.get("bucket_start_utc")
    if ep is None:
        ep = row.get("bucket_utc")
    try:
        return int(ep) if ep is not None else None
    except (TypeError, ValueError):
        return None


def _is_clean_work_row(row: dict[str, Any]) -> bool:
    if int(row.get("status_code") or 0) != 5:
        return False
    pwr = int(row.get("power_actual") or 0)
    if pwr < 1 or pwr > 7:
        return False
    if int(row.get("alarm_code") or 0) > 0 or int(row.get("sensor_glitch_mask") or 0) != 0:
        return False
    for k in ("popup_door_open", "popup_pa_fault", "popup_tcj_fault", "popup_tck_fault"):
        if int(row.get(k) or 0) != 0:
            return False
    return True


def _drop_self_clean_transients(seg: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(seg) < 3:
        return seg
    med_rpm = float(statistics.median(s["exhaust_rpm"] for s in seg))
    med_k = float(statistics.median(s["temp_probe_k"] for s in seg))
    return [
        s
        for s in seg
        if not (s["exhaust_rpm"] > med_rpm + 220.0 and s["temp_probe_k"] < med_k - 35.0)
    ]


def _build_stationary_sample(row: dict[str, Any], ep: int) -> dict[str, Any] | None:
    tf = _as_float(row.get("temp_fumes"))
    tk = _as_float(row.get("temp_probe_k"))
    dep = _as_float(row.get("depression_pa"))
    rpm = _as_float(row.get("exhaust_rpm"))
    tamb = _as_float(row.get("temp_ambient"))
    if tf is None or tk is None or dep is None or rpm is None:
        return None
    ka = compute_kaero(rpm, dep, tf)
    if ka is None:
        return None
    pwr = int(row.get("power_actual") or 4)
    amb_val = tamb if tamb is not None else 20.0
    sieg = compute_siegert_and_exchange(tf, tk, amb_val, pwr)
    return {
        "epoch": ep,
        "day_idx": row.get("day_idx"),
        "power_actual": pwr,
        "temp_fumes": tf,
        "temp_probe_k": tk,
        "temp_ambient": amb_val,
        "exhaust_rpm": float(rpm),
        "depression_pa": float(dep),
        "k_aero": ka,
        "delta_t_fumes_c": sieg["delta_t_fumes_c"],
        "r_ech": sieg["r_ech"],
        "wind_kmh": float(row.get("weather_wind_kmh") if row.get("weather_wind_kmh") is not None else (row.get("wind_kmh") or 0.0)),
        "gusts_kmh": float(row.get("weather_gusts_kmh") if row.get("weather_gusts_kmh") is not None else (row.get("gusts_kmh") or 0.0)),
        "vent_front_actual": int(row.get("vent_front_actual") or 0),
    }


def filter_stationary_work_samples(
    rows: list[dict[str, Any]],
    min_stable_s: int = 1200,
) -> list[dict[str, Any]]:
    """Filtre les échantillons TRAVAIL stationnaires (>= 20 min à palier constant, hors nettoyage/glitches)."""
    ordered = sorted(
        ((ep, r) for r in rows if (ep := _row_epoch(r)) is not None),
        key=lambda item: item[0],
    )
    segments: list[list[dict[str, Any]]] = []
    cur_seg: list[dict[str, Any]] = []
    cur_pwr: int | None = None
    seg_start = 0
    prev_ep: int | None = None

    for ep, row in ordered:
        if not _is_clean_work_row(row):
            if cur_seg:
                segments.append(cur_seg)
                cur_seg = []
            cur_pwr, prev_ep = None, None
            continue
        pwr = int(row.get("power_actual") or 0)
        if cur_pwr != pwr or prev_ep is None or (ep - prev_ep) > 2700:
            if cur_seg:
                segments.append(cur_seg)
                cur_seg = []
            cur_pwr, seg_start = pwr, ep
        prev_ep = ep
        if (ep - seg_start) < min_stable_s:
            continue
        sample = _build_stationary_sample(row, ep)
        if sample is not None:
            cur_seg.append(sample)

    if cur_seg:
        segments.append(cur_seg)
    out: list[dict[str, Any]] = []
    for seg in segments:
        out.extend(_drop_self_clean_transients(seg))
    return out


def check_power_stability(
    conn: Any,
    now_epoch: int,
    status_code: int,
    power_actual: int,
    power_level: int,
    window_seconds: int = 1800,
) -> tuple[bool, int, list[Any], bool]:
    """Vérifie si la combustion est en régime établi sur l'intervalle spécifié (défaut 30 min / 1800s) :
    1. Consigne de puissance et puissance réelle restées strictement constantes sans variation.
    2. Sécurité ventilation : au moins un ventilateur actif (offsets 16, 31, 32).
    Retourne (is_stable_window, stable_minutes, rows_in_window, fans_active)."""
    if status_code != 5 or power_actual <= 0:
        return (False, 0, [], False)

    cutoff = now_epoch - window_seconds

    var_row = conn.execute(
        """
        SELECT MAX(epoch)
        FROM telemetry
        WHERE epoch >= ? AND epoch <= ?
          AND (status_code != 5 OR power_actual != ? OR power_level != ?)
        """,
        (cutoff, now_epoch, power_actual, power_level),
    ).fetchone()

    last_var_epoch = var_row[0] if var_row and var_row[0] is not None else None

    if last_var_epoch is not None:
        stable_seconds = max(0, now_epoch - last_var_epoch)
        stable_start = last_var_epoch + 1
    else:
        oldest_row = conn.execute(
            """
            SELECT MIN(epoch)
            FROM telemetry
            WHERE epoch >= ? AND epoch <= ?
              AND status_code = 5 AND power_actual = ? AND power_level = ?
            """,
            (cutoff - 3600, now_epoch, power_actual, power_level),
        ).fetchone()
        if oldest_row and oldest_row[0] is not None:
            stable_seconds = max(0, now_epoch - oldest_row[0])
        else:
            stable_seconds = 0
        stable_start = cutoff

    window_mins = max(1, window_seconds // 60)
    stable_minutes = min(window_mins, max(1, int(stable_seconds // 60)))

    query_since = cutoff if (last_var_epoch is None and stable_seconds >= (window_seconds - 120)) else stable_start
    stable_rows = conn.execute(
        """
        SELECT epoch, temp_probe_k, depression_pa,
               COALESCE(vent_front_actual, 0),
               COALESCE(duct_right_actual, 0),
               COALESCE(duct_left_actual, 0)
        FROM telemetry
        WHERE status_code = 5
          AND power_actual = ?
          AND power_level = ?
          AND epoch >= ? AND epoch <= ?
        ORDER BY epoch ASC
        """,
        (power_actual, power_level, query_since, now_epoch),
    ).fetchall()

    fans_active = True
    if stable_rows:
        latest_r = stable_rows[-1]
        vf = int(latest_r[3] or 0)
        vdr = int(latest_r[4] or 0)
        vdl = int(latest_r[5] or 0)
        if vf == 0 and vdr == 0 and vdl == 0:
            fans_active = False

    is_power_stable = (last_var_epoch is None) and (stable_seconds >= (window_seconds - 120))
    is_stable_window = is_power_stable and fans_active
    return (is_stable_window, stable_minutes, stable_rows, fans_active)
