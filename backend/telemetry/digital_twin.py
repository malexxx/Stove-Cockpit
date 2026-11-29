"""Jumeau numérique physique 2R2C (3 zones Salon/SX/DX, fonte 210 kg, sondes 1 °C round, FaultInjector)."""
from dataclasses import dataclass, field
import math
from typing import Any

from src.calibration.nobis_calibration import (
    DEFAULT_IGNITION_FORFAIT_KG,
    compute_pellet_rate_kg_h,
    compute_useful_power_w,
)

CAST_IRON_TAU_S = 35.6 * 60.0
CAST_IRON_SHARE = 0.22
HOPPER_CAP_KG = 35.0
RESERVE_THRESHOLD_KG = 4.2  # 12 % de 35 kg


def quantize_temp(val: float, mode: str = "round", prev_q: float | None = None) -> float:
    """Quantifie une température continue selon le mode de sonde configuré (défaut round 1 °C)."""
    if mode == "fine":
        return round(float(val), 1)
    if mode == "floor":
        return float(math.floor(float(val)))
    if mode == "schmitt" and prev_q is not None:
        if val >= prev_q + 0.65:
            return float(round(val))
        if val <= prev_q - 0.65:
            return float(round(val))
        return float(prev_q)
    return float(round(float(val)))


@dataclass
class FaultInjector:
    """Injecteur déterministe de défauts terrain pour validation pytest/hypothesis."""

    fouling_kaero_gain: float = 0.0
    fouling_tfumes_delta_c: float = 0.0
    storm_gust_kmh: float = 0.0
    ignition_delay_s: float = 0.0
    inject_sentinel_32768: bool = False
    k_true_override: float | None = None
    open_window_active: bool = False


@dataclass
class TwinParameters:
    """Constantes physiques 2R2C et 3 zones par défaut d'un logement isolé type RE2012."""

    c_air_wh_k: float = 850.0
    c_mass_wh_k: float = 5500.0
    h_ae_w_k: float = 62.0
    h_am_w_k: float = 190.0
    h_me_w_k: float = 92.0
    h_wind_w_k_kmh: float = 1.40
    a_eff_m2: float = 3.20
    f_conv: float = 0.85
    f_sol_a: float = 0.35
    c_sx_wh_k: float = 340.0
    h_sx_ext_w_k: float = 5.4
    h_sx_salon_w_k: float = 3.2
    k_sx_w_per_pct: float = 680.0
    c_dx_wh_k: float = 320.0
    h_dx_ext_w_k: float = 8.0
    h_dx_salon_w_k: float = 4.0
    k_dx_w_per_pct: float = 440.0


@dataclass
class DigitalTwin2R2C:
    """Simulateur boîte grise 2R2C à 3 zones (Salon, SX, DX), inertie fonte 210 kg et trémie 12 %."""

    params: TwinParameters = field(default_factory=TwinParameters)
    t_air: float = 20.0
    t_mass: float = 19.6
    t_sx: float = 19.2
    t_dx: float = 18.8
    p_cast_iron_w: float = 0.0
    hopper_kg: float = 26.0
    k_true: float = 1.0
    sensor_mode: str = "round"
    t_sec_setback_c: float | None = 17.0
    _prev_q_amb: float | None = None
    _prev_q_sx: float | None = None
    _prev_q_dx: float | None = None

    def _step_cast_iron(self, p_raw_w: float, dt_s: float) -> float:
        alpha = min(1.0, dt_s / CAST_IRON_TAU_S)
        target_buf = CAST_IRON_SHARE * p_raw_w
        self.p_cast_iron_w += alpha * (target_buf - self.p_cast_iron_w)
        return (1.0 - CAST_IRON_SHARE) * p_raw_w + self.p_cast_iron_w

    def _step_2r2c_implicit(
        self,
        p_delivered_w: float,
        t_ext: float,
        wind_kmh: float,
        solar_wm2: float,
        dt_h: float,
        extra_loss_w_k: float,
    ) -> None:
        p = self.params
        h_ae_tot = p.h_ae_w_k + (p.h_wind_w_k_kmh * max(0.0, wind_kmh)) + extra_loss_w_k
        ca_dt = p.c_air_wh_k / dt_h
        cm_dt = p.c_mass_wh_k / dt_h

        a11 = ca_dt + h_ae_tot + p.h_am_w_k
        a12 = -p.h_am_w_k
        a21 = -p.h_am_w_k
        a22 = cm_dt + p.h_am_w_k + p.h_me_w_k

        b1 = (
            ca_dt * self.t_air
            + p.f_conv * p_delivered_w
            + h_ae_tot * t_ext
            + p.f_sol_a * p.a_eff_m2 * solar_wm2
        )
        b2 = (
            cm_dt * self.t_mass
            + (1.0 - p.f_conv) * p_delivered_w
            + p.h_me_w_k * t_ext
            + (1.0 - p.f_sol_a) * p.a_eff_m2 * solar_wm2
        )
        det = a11 * a22 - a12 * a21
        self.t_air = (b1 * a22 - a12 * b2) / det
        self.t_mass = (a11 * b2 - b1 * a21) / det

    def _step_zones_1r1c(
        self,
        p_raw_w: float,
        t_ext: float,
        v_sx: int,
        v_dx: int,
        dt_h: float,
    ) -> None:
        p = self.params
        p_norm = max(0.0, min(1.5, p_raw_w / 9500.0))
        q_sx = (max(0, v_sx) / 7.0) * p.k_sx_w_per_pct * p_norm
        q_dx = (max(0, v_dx) / 7.0) * p.k_dx_w_per_pct * p_norm

        csx_dt = p.c_sx_wh_k / dt_h
        self.t_sx = (csx_dt * self.t_sx + q_sx + p.h_sx_ext_w_k * t_ext + p.h_sx_salon_w_k * self.t_air) / (
            csx_dt + p.h_sx_ext_w_k + p.h_sx_salon_w_k
        )
        cdx_dt = p.c_dx_wh_k / dt_h
        self.t_dx = (cdx_dt * self.t_dx + q_dx + p.h_dx_ext_w_k * t_ext + p.h_dx_salon_w_k * self.t_air) / (
            cdx_dt + p.h_dx_ext_w_k + p.h_dx_salon_w_k
        )

    def step(
        self,
        *,
        status_code: int,
        power_actual: int,
        t_ext: float,
        wind_kmh: float = 10.0,
        solar_wm2: float = 0.0,
        v_sx: int = 0,
        v_dx: int = 0,
        dt_s: float = 900.0,
        ignition_pulse: bool = False,
        faults: FaultInjector | None = None,
    ) -> dict[str, Any]:
        """Avance le jumeau numérique d'un pas dt_s et retourne les mesures physiques + sondes."""
        flt = faults or FaultInjector()
        eff_k = flt.k_true_override if flt.k_true_override is not None else self.k_true
        dt_h = max(1.0 / 3600.0, dt_s / 3600.0)

        p_raw_w = compute_useful_power_w(status_code, power_actual, k_intrinsic=eff_k)
        p_deliv_w = self._step_cast_iron(p_raw_w, dt_s)
        eff_wind = max(wind_kmh, flt.storm_gust_kmh)
        extra_loss = 550.0 if flt.open_window_active else 0.0
        self._step_2r2c_implicit(p_deliv_w, t_ext, eff_wind, solar_wm2, dt_h, extra_loss)

        secondary_active = 0
        if (
            self.t_sec_setback_c is not None
            and status_code in (0, 7, 8, 9)
            and self.t_air < self.t_sec_setback_c
        ):
            self.t_air = self.t_sec_setback_c
            secondary_active = 1

        self._step_zones_1r1c(p_raw_w, t_ext, v_sx, v_dx, dt_h)

        rate_kgh = compute_pellet_rate_kg_h(status_code, power_actual, 0.0, eff_k)
        step_kg = (rate_kgh * dt_h) + (DEFAULT_IGNITION_FORFAIT_KG * eff_k if ignition_pulse else 0.0)
        self.hopper_kg = max(0.0, self.hopper_kg - step_kg)
        popup_empty = 1 if self.hopper_kg <= RESERVE_THRESHOLD_KG else 0

        q_amb = quantize_temp(self.t_air, self.sensor_mode, self._prev_q_amb)
        q_sx = quantize_temp(self.t_sx, self.sensor_mode, self._prev_q_sx)
        q_dx = quantize_temp(self.t_dx, self.sensor_mode, self._prev_q_dx)
        self._prev_q_amb, self._prev_q_sx, self._prev_q_dx = q_amb, q_sx, q_dx

        t_fumes_ref = 101.0 + max(0, power_actual - 1) * (67.0 / 6.0)
        t_fumes = t_fumes_ref + flt.fouling_tfumes_delta_c if status_code == 5 and power_actual > 0 else 25.0
        t_k = 380.0 + power_actual * 30.0 if status_code == 5 else 26.0
        dep_pa = round(2.3 + power_actual * 0.18, 2) if status_code == 5 and power_actual > 0 else 0.1
        if status_code == 5 and power_actual > 0:
            k_aero_true = 2450.0 * (1.0 + max(-0.5, flt.fouling_kaero_gain)) + 0.12 * (eff_wind ** 2)
            rpm = int(round(math.sqrt(dep_pa * (t_fumes + 273.15) * k_aero_true)))
        else:
            rpm = 0

        if flt.inject_sentinel_32768:
            t_fumes = 32768.0
            t_k = 32768.0

        return {
            "temp_ambient": q_amb,
            "duct_left_temp": q_sx,
            "duct_right_temp": q_dx,
            "t_air_true": round(self.t_air, 3),
            "t_mass_true": round(self.t_mass, 3),
            "temp_fumes": round(t_fumes, 1),
            "temp_probe_k": round(t_k, 1),
            "exhaust_rpm": rpm,
            "depression_pa": dep_pa,
            "pellet_rate_kgh": round(rate_kgh, 3),
            "pellet_step_kg": round(step_kg, 4),
            "useful_power_w": p_raw_w,
            "hopper_kg": round(self.hopper_kg, 3),
            "pellet_hopper_pct": round((self.hopper_kg / HOPPER_CAP_KG) * 100.0, 1),
            "popup_pellet_empty": popup_empty,
            "secondary_active": secondary_active,
        }
