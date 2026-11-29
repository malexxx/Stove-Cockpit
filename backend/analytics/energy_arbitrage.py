"""Arbitrage financier/carbone Nobis A10 vs Gaz, Fioul, Électrique direct et PAC (EN 14511 & Tempo)."""
from datetime import datetime
import json
from typing import Any

# Barèmes de référence français 2026 (CRE, DGEC, EDF Tempo 1er août 2026, Base Empreinte ADEME)
DEFAULT_PELLET_BAG_EUR = 5.78      # 385 €/t Propellet T2 2026 (sac 15 kg)
DEFAULT_PELLET_PCI_KWH_KG = 4.8    # ENplus A1 courant
DEFAULT_NOBIS_SEASONAL_ETA = 0.886  # Rendement saisonnier officiel IMQ CS25-0117813-01
NOBIS_AUX_ELEC_EUR_PER_KWH_TH = 0.00125
NOBIS_CO2_G_PER_KWH_TH = 30.0

OIL_PCI_KWH_PER_LITER = 9.96
GAS_KWH_PCS_PER_M3 = 11.2
GAS_CO2_G_PER_KWH_PCS = 227.0
OIL_CO2_G_PER_KWH_PCI = 324.0
ELEC_CO2_G_PER_KWH = 79.0

TEMPO_RATES_EUR: dict[str, tuple[float, float]] = {
    # (HC 22h-06h, HP 06h-22h)
    "BLUE": (0.1356, 0.1654),
    "WHITE": (0.1548, 0.1921),
    "RED": (0.1615, 0.7295),
    "UNKNOWN": (0.1589, 0.2142),
}

ELEC_DEFAULT_RATES: dict[str, tuple[float, float]] = {
    "base": (0.2001, 0.2001),
    "hphc": (0.1589, 0.2142),
}

# Courbes terrain EN 14511 calibrées sur (A-7, A2, A7) pour reproductibilité exacte des T_biv
PAC_DEFAULT_POINTS: dict[str, tuple[float, float, float]] = {
    "air_water_35": (2.55, 3.40, 3.87),
    "air_air": (2.20, 3.05, 3.52),
    "air_water_55": (1.75, 2.45, 2.84),
}


def compute_nobis_useful_kwh_cost(
    bag_price_eur: float = DEFAULT_PELLET_BAG_EUR,
    pci_kwh_kg: float = DEFAULT_PELLET_PCI_KWH_KG,
    eta_seasonal: float = DEFAULT_NOBIS_SEASONAL_ETA,
    aux_elec_eur_kwh_th: float = NOBIS_AUX_ELEC_EUR_PER_KWH_TH,
) -> dict[str, float]:
    """Calcule le coût réel du kWh thermique utile du Nobis A10 (~0,0918 €/kWh à 5,78 €/sac)."""
    price = max(1.0, float(bag_price_eur or DEFAULT_PELLET_BAG_EUR))
    kwh_per_bag = 15.0 * max(3.5, float(pci_kwh_kg)) * max(0.5, float(eta_seasonal))
    thermal_cost = (price / kwh_per_bag) + max(0.0, float(aux_elec_eur_kwh_th))
    return {
        "eur_per_kwh_th": round(thermal_cost, 4),
        "cents_per_kwh_th": round(thermal_cost * 100.0, 2),
        "co2_g_per_kwh_th": NOBIS_CO2_G_PER_KWH_TH,
        "bag_price_eur": round(price, 2),
    }


def _parse_eff_json(profile: dict[str, Any]) -> dict[str, float]:
    raw = profile.get("efficiency_or_cop")
    if isinstance(raw, dict):
        return {str(k): float(v) for k, v in raw.items() if v is not None}
    raw_s = profile.get("efficiency_or_cop_json")
    if isinstance(raw_s, str) and raw_s.strip():
        try:
            loaded = json.loads(raw_s)
            if isinstance(loaded, dict):
                return {str(k): float(v) for k, v in loaded.items() if v is not None}
        except (ValueError, TypeError):
            return {}
    return {}


def _resolve_pac_curve(subtype: str, overrides: dict[str, float] | None = None) -> tuple[float, float, float]:
    base = PAC_DEFAULT_POINTS.get(subtype, PAC_DEFAULT_POINTS["air_water_35"])
    if not overrides:
        return base
    return (
        float(overrides.get("cop_am7", base[0])),
        float(overrides.get("cop_a2", base[1])),
        float(overrides.get("cop_a7", base[2])),
    )


def compute_pac_cop(
    t_ext: float,
    subtype: str = "air_water_35",
    overrides: dict[str, float] | None = None,
) -> float:
    """Interpole/extrapole le COP PAC sur les points normalisés EN 14511 (A-7, A2, A7)."""
    c_m7, c_2, c_7 = _resolve_pac_curve(subtype, overrides)
    t = float(t_ext)
    if t <= 2.0:
        slope = (c_2 - c_m7) / 9.0
        cop = c_m7 + slope * (t + 7.0)
    else:
        slope = (c_7 - c_2) / 5.0
        cop = c_2 + slope * (t - 2.0)
    return round(max(1.1, min(6.5, cop)), 3)


def compute_bivalence_temp_c(
    elec_price_eur_kwh: float,
    nobis_cost_eur_kwh: float,
    subtype: str = "air_water_35",
    overrides: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Calcule le COP d'équilibre et la température extérieure de bivalence T_biv (°C)."""
    nobis_c = max(0.01, float(nobis_cost_eur_kwh))
    cop_eq = max(0.5, float(elec_price_eur_kwh) / nobis_c)
    c_m7, c_2, c_7 = _resolve_pac_curve(subtype, overrides)
    if cop_eq > c_7 + 1.5:
        return {"cop_eq": round(cop_eq, 2), "t_biv_c": None, "priority": "stove_100_pct"}

    if cop_eq <= c_2:
        slope = max(1e-4, (c_2 - c_m7) / 9.0)
        t_biv = -7.0 + (cop_eq - c_m7) / slope
    else:
        slope = max(1e-4, (c_7 - c_2) / 5.0)
        t_biv = 2.0 + (cop_eq - c_2) / slope
    return {
        "cop_eq": round(cop_eq, 2),
        "t_biv_c": round(t_biv, 1),
        "priority": "pac_above_tbiv_stove_below",
    }


def _resolve_elec_unit_price(tariff_plan: str, unit_price: float, tempo_color: str, is_peak_hour: bool) -> float:
    plan = str(tariff_plan or "base").lower()
    if plan == "tempo":
        hc, hp = TEMPO_RATES_EUR.get(str(tempo_color or "BLUE").upper(), TEMPO_RATES_EUR["BLUE"])
        return hp if is_peak_hour else hc
    if plan in ELEC_DEFAULT_RATES:
        hc, hp = ELEC_DEFAULT_RATES[plan]
        default_val = hp if is_peak_hour else hc
        if unit_price > 0 and abs(unit_price - 0.1690) > 1e-4 and plan == "base":
            return unit_price
        return default_val
    return unit_price if unit_price > 0 else 0.2001


def compute_secondary_useful_kwh_cost(
    profile: dict[str, Any],
    *,
    t_ext: float = 7.0,
    tempo_color: str = "BLUE",
    is_peak_hour: bool = True,
    nobis_cost_eur_kwh: float = 0.0918,
) -> dict[str, Any]:
    """Calcule le coût utile (€/kWh_th, c€/kWh_th), le CO2 et la règle de priorité d'un chauffage secondaire."""
    energy = str(profile.get("energy_type") or "gas").lower()
    subtype = str(profile.get("subtype") or "condensing_92_pcs").lower()
    tariff = str(profile.get("tariff_plan") or "cre_prvg").lower()
    unit_price = float(profile.get("unit_price_eur") or 0.1690)
    overrides = _parse_eff_json(profile)

    if energy == "none":
        return {"energy_type": "none", "eur_per_kwh_th": None, "cents_per_kwh_th": None, "priority": "stove_only"}

    if energy == "gas":
        eta = float(overrides.get("eff_pcs", 0.76 if "76" in subtype or "std" in subtype else 0.92))
        eff_price = unit_price if unit_price > 0 else 0.1690
        cost = eff_price / max(0.4, eta)
        co2 = GAS_CO2_G_PER_KWH_PCS / max(0.4, eta)
        return {
            "energy_type": "gas",
            "subtype": subtype,
            "eur_per_kwh_th": round(cost, 4),
            "cents_per_kwh_th": round(cost * 100.0, 2),
            "co2_g_per_kwh_th": round(co2, 1),
            "priority": "stove_always",
            "physical_unit": "m³ gaz",
            "kwh_per_physical_unit": GAS_KWH_PCS_PER_M3,
            "conversion_factor": round(eta, 4),
        }

    if energy == "oil":
        eta = float(overrides.get("eff_pci", 0.78 if "78" in subtype else (0.86 if "86" in subtype else 0.93)))
        eff_price = unit_price if (unit_price > 0 and abs(unit_price - 0.1690) > 1e-4) else 1.62
        cost = (eff_price / OIL_PCI_KWH_PER_LITER) / max(0.4, eta)
        co2 = OIL_CO2_G_PER_KWH_PCI / max(0.4, eta)
        return {
            "energy_type": "oil",
            "subtype": subtype,
            "eur_per_kwh_th": round(cost, 4),
            "cents_per_kwh_th": round(cost * 100.0, 2),
            "co2_g_per_kwh_th": round(co2, 1),
            "priority": "stove_always",
            "physical_unit": "L fioul",
            "kwh_per_physical_unit": OIL_PCI_KWH_PER_LITER,
            "conversion_factor": round(eta, 4),
        }

    elec_p = _resolve_elec_unit_price(tariff, unit_price, tempo_color, is_peak_hour)
    if energy == "electric":
        return {
            "energy_type": "electric",
            "subtype": subtype,
            "tariff_plan": tariff,
            "eur_per_kwh_th": round(elec_p, 4),
            "cents_per_kwh_th": round(elec_p * 100.0, 2),
            "co2_g_per_kwh_th": float(ELEC_CO2_G_PER_KWH),
            "priority": "stove_always",
            "physical_unit": "kWh élec",
            "kwh_per_physical_unit": 1.0,
            "conversion_factor": 1.0,
        }

    pac_sub = subtype if subtype in PAC_DEFAULT_POINTS else "air_water_35"
    cop = compute_pac_cop(t_ext, pac_sub, overrides)
    biv = compute_bivalence_temp_c(elec_p, nobis_cost_eur_kwh, pac_sub, overrides)
    cost = elec_p / max(1.0, cop)
    return {
        "energy_type": "pac",
        "subtype": pac_sub,
        "tariff_plan": tariff,
        "cop_current": cop,
        "cop_eq": biv["cop_eq"],
        "t_biv_c": biv["t_biv_c"],
        "eur_per_kwh_th": round(cost, 4),
        "cents_per_kwh_th": round(cost * 100.0, 2),
        "co2_g_per_kwh_th": round(ELEC_CO2_G_PER_KWH / max(1.0, cop), 1),
        "priority": "stove_100_pct" if biv["priority"] == "stove_100_pct" or (biv["t_biv_c"] is not None and t_ext <= biv["t_biv_c"]) else "pac_favorable",
        "physical_unit": "kWh élec PAC",
        "kwh_per_physical_unit": 1.0,
        "conversion_factor": cop,
    }


def build_pac_hourly_arbitrage_7d(
    weather_hourly: dict[str, Any],
    profile: dict[str, Any],
    nobis_cost_eur_kwh: float,
    tempo_state: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Construit la frise horaire J+7 (jusqu'à 168 h) d'arbitrage PAC vs Nobis A10."""
    if str(profile.get("energy_type") or "").lower() != "pac":
        return []
    times = weather_hourly.get("time") or []
    temps = weather_hourly.get("temperature_2m") or []
    if not times or not temps:
        return []

    subtype = str(profile.get("subtype") or "air_water_35").lower()
    pac_sub = subtype if subtype in PAC_DEFAULT_POINTS else "air_water_35"
    tariff = str(profile.get("tariff_plan") or "base").lower()
    unit_price = float(profile.get("unit_price_eur") or 0.2001)
    overrides = _parse_eff_json(profile)
    t_state = tempo_state or {}

    now_ts = int(datetime.now().timestamp())
    slots: list[dict[str, Any]] = []
    for ts_raw, temp_raw in zip(times, temps, strict=False):
        if temp_raw is None:
            continue
        ts_val = int(ts_raw) if isinstance(ts_raw, (int, float)) else 0
        if ts_val < now_ts - 3600:
            continue
        dt = datetime.fromtimestamp(ts_val)
        d_iso = dt.strftime("%Y-%m-%d")
        is_peak = 6 <= dt.hour < 22
        day_color = "BLUE"
        if d_iso == t_state.get("today_date"):
            day_color = str(t_state.get("today_color") or "BLUE")
        elif d_iso == t_state.get("tomorrow_date"):
            day_color = str(t_state.get("tomorrow_color") or "BLUE")

        elec_p = _resolve_elec_unit_price(tariff, unit_price, day_color, is_peak)
        cop = compute_pac_cop(float(temp_raw), pac_sub, overrides)
        pac_cost = elec_p / max(1.0, cop)
        winner = "nobis" if (nobis_cost_eur_kwh <= pac_cost or (tariff == "tempo" and day_color == "RED" and is_peak)) else "pac"
        slots.append({
            "ts_utc": ts_val,
            "hour_iso": dt.strftime("%Y-%m-%d %H:00"),
            "t_ext_c": round(float(temp_raw), 1),
            "cop": cop,
            "pac_cents_kwh_th": round(pac_cost * 100.0, 2),
            "nobis_cents_kwh_th": round(nobis_cost_eur_kwh * 100.0, 2),
            "winner": winner,
        })
        if len(slots) >= 168:
            break
    return slots


def compute_cumulative_savings(
    conn: Any,
    sec_profile: dict[str, Any],
    settings: dict[str, str],
    *,
    tempo_color: str = "BLUE",
) -> dict[str, Any]:
    """Cumule les économies (€, CO2 et m³/L évités) depuis daily_summary face au chauffage secondaire."""
    try:
        bag_price = float(settings.get("pellet_bag_price_eur") or DEFAULT_PELLET_BAG_EUR)
    except (ValueError, TypeError):
        bag_price = DEFAULT_PELLET_BAG_EUR
    nobis = compute_nobis_useful_kwh_cost(bag_price_eur=bag_price)
    sec = compute_secondary_useful_kwh_cost(
        sec_profile,
        tempo_color=tempo_color,
        nobis_cost_eur_kwh=nobis["eur_per_kwh_th"],
    )

    row_season = conn.execute(
        "SELECT COALESCE(SUM(kwh_useful), 0.0) AS kwh_th, COALESCE(SUM(kg_calibrated), 0.0) AS kg FROM daily_summary"
    ).fetchone()
    cutoff_30 = (datetime.now()).strftime("%Y-%m-%d")
    row_30 = conn.execute(
        """
        SELECT COALESCE(SUM(kwh_useful), 0.0) AS kwh_th, COALESCE(SUM(kg_calibrated), 0.0) AS kg
        FROM daily_summary
        WHERE date_iso >= date(?, '-30 days')
        """,
        (cutoff_30,),
    ).fetchone()

    kwh_season = float(row_season["kwh_th"] or 0.0) if row_season else 0.0
    kwh_30d = float(row_30["kwh_th"] or 0.0) if row_30 else 0.0

    sec_cost = sec.get("eur_per_kwh_th")
    diff_eur = max(0.0, float(sec_cost) - nobis["eur_per_kwh_th"]) if sec_cost is not None else 0.0
    co2_diff_kg = max(0.0, (float(sec.get("co2_g_per_kwh_th") or 0.0) - NOBIS_CO2_G_PER_KWH_TH) / 1000.0)
    kwh_per_unit = float(sec.get("kwh_per_physical_unit") or 1.0)
    conv = max(0.4, float(sec.get("conversion_factor") or 1.0))
    units_saved_season = (kwh_season / conv) / max(0.1, kwh_per_unit) if sec_cost is not None else 0.0

    return {
        "nobis": nobis,
        "secondary": sec,
        "kwh_useful_season": round(kwh_season, 1),
        "kwh_useful_30d": round(kwh_30d, 1),
        "savings_eur_season": round(kwh_season * diff_eur, 2),
        "savings_eur_30d": round(kwh_30d * diff_eur, 2),
        "co2_saved_kg_season": round(kwh_season * co2_diff_kg, 1),
        "secondary_units_saved_season": round(units_saved_season, 1),
        "secondary_unit_label": sec.get("physical_unit", ""),
    }
