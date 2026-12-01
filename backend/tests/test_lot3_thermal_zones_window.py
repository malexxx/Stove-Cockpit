# -*- coding: utf-8 -*-
"""Suite pytest + hypothesis validant le Lot 3 (2R2C 1 °C round, masque fonte/T_sec, 3 zones, fenêtre ouverte)."""
import ast
import math
import os
import random
from unittest.mock import patch

from fastapi.testclient import TestClient
from hypothesis import given, settings as hyp_settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
import numpy as np

from analytics.thermal_inertia import (
    classify_building_inertia,
    compute_thermal_masks,
    detect_open_window_event,
    estimate_night_cooling_tau,
    evaluate_3zone_balancing,
    fit_2r2c_model,
    normalize_15m_buckets,
    simulate_2r2c_trajectory,
)
import database
from database.seeder import seed_3zone_imbalance_45d
from main import app
from telemetry.digital_twin import DigitalTwin2R2C, FaultInjector, quantize_temp
from tests.helpers import temporary_settings


def test_lot3_thermal_inertia_strictly_readonly():
    """thermal_inertia.py et advisor.py ne doivent jamais importer commands ni piloter la carte."""
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("analytics/thermal_inertia.py", "routers/advisor.py"):
        with open(os.path.join(backend_dir, rel), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        assert all("commands" not in m for m in mods), f"{rel} ne doit jamais importer commands"


def test_2r2c_45d_round_soft_l1_with_outliers_and_floor_bias_fix():
    """Vérifie RMSE < 0,20 °C sur 45 j à 1 °C (round) sous 3 % d'outliers + correction mode floor."""
    seed_rows = seed_3zone_imbalance_45d(44)
    rng = random.Random(2026)

    noisy_round = []
    noisy_floor = []
    for r in seed_rows:
        r_copy = dict(r)
        r_floor = dict(r)
        t_true = float(r["t_air_true"])
        r_floor["temp_ambient"] = float(math.floor(t_true))
        if rng.random() < 0.03:
            spike = rng.choice([-4.0, -3.0, 3.0])
            r_copy["temp_ambient"] = float(r_copy["temp_ambient"]) + spike
        noisy_round.append(r_copy)
        noisy_floor.append(r_floor)

    b_round = normalize_15m_buckets(noisy_round, sensor_mode="round", quant_offset_c=0.0)
    masks_r = compute_thermal_masks(b_round, t_sec_setback_c=None, has_secondary=False)
    res_round = fit_2r2c_model(b_round, masks_r, sensor_mode="round")

    assert res_round["rmse_true_c"] is not None
    assert res_round["rmse_true_c"] < 0.20, f"RMSE 2R2C round trop élevée: {res_round['rmse_true_c']}"
    assert 0.5 < res_round["tau_fast_h"] < res_round["tau_slow_h"]
    assert 120.0 <= res_round["h_eff_w_k"] <= 185.0
    assert 25.0 <= res_round["tau_slow_h"] <= 55.0
    assert classify_building_inertia(res_round["tau_slow_h"])["code"] == "medium"
    assert res_round["param_se"]["c_mass_wh_k"] > 0.0
    assert res_round["cold_wall_rebound"]["drop_10m_c"] < 0.0

    b_floor = normalize_15m_buckets(noisy_floor, sensor_mode="floor", quant_offset_c=0.0)
    masks_f = compute_thermal_masks(b_floor, t_sec_setback_c=None, has_secondary=False)
    res_floor = fit_2r2c_model(b_floor, masks_f, sensor_mode="floor", quant_offset_c=0.0)
    assert res_floor["rmse_true_c"] < 0.22


def test_cast_iron_mask_tsec_lock_and_abnormal_plateau_detector():
    """Vérifie masque fonte 120 min, verrou T_sec, détecteur plateau anormal et fronts k -> k-1."""
    def _build_night(t_ext: float = -2.0, clamp_t: float | None = None, rebound: bool = False):
        rows = []
        base_ep = 1_795_900_000
        t_cur = 21.0
        tau_true = 40.0
        for step in range(48):
            is_stove = step < 4  # 1 h de marche puis arrêt 11 h
            if not is_stove:
                t_cur = t_ext + (t_cur - t_ext) * math.exp(-0.25 / tau_true)
                if clamp_t is not None and t_cur < clamp_t:
                    t_cur = clamp_t
                if rebound and step == 26:
                    t_cur += 1.2
            dt_off = max(0, step - 3) * 15
            tf = 135.0 * math.exp(-dt_off / 25.0) + 21.0 if not is_stove else 140.0
            tk = 260.0 * math.exp(-dt_off / 25.0) + 23.0 if not is_stove else 520.0
            rows.append({
                "bucket_utc": base_ep + step * 900,
                "temp_ambient": quantize_temp(t_cur, "round"),
                "t_ext": t_ext,
                "wind_kmh": 8.0,
                "solar_wm2": 0.0,
                "useful_power_w": 5500.0 if is_stove else 0.0,
                "status_code": 5 if is_stove else 0,
                "temp_fumes": tf,
                "temp_probe_k": tk,
            })
        return normalize_15m_buckets(rows)

    free_night = _build_night(t_ext=-2.0)
    masks_free = compute_thermal_masks(free_night, t_sec_setback_c=None, has_secondary=False)
    tau_est, nights_cnt = estimate_night_cooling_tau(free_night, masks_free)
    assert nights_cnt == 1
    assert tau_est is not None and 33.0 <= tau_est <= 47.0

    # Nuit figée par réduit chaudière gaz 18.0 °C (sans le déclarer à l'app -> plateau anormal)
    plateau_night = _build_night(t_ext=-2.0, clamp_t=18.2)
    masks_plat = compute_thermal_masks(plateau_night, t_sec_setback_c=15.0, has_secondary=True)
    assert masks_plat["abnormal_plateaus_count"] >= 1
    assert any(masks_plat["secondary_active_mask"])

    rebound_night = _build_night(t_ext=-2.0, rebound=True)
    masks_reb = compute_thermal_masks(rebound_night, t_sec_setback_c=None, has_secondary=False)
    assert masks_reb["abnormal_plateaus_count"] >= 1


def test_3zone_balancing_sx_vs_dx_on_45d_seed():
    """Identifie SX vs DX sur fenêtres 120 min (seed_3zone_imbalance_45d) et recommande des crans."""
    buckets = normalize_15m_buckets(seed_3zone_imbalance_45d(44))
    bal = evaluate_3zone_balancing(buckets)
    assert bal["sx"]["rate_c_per_h"] is not None and bal["dx"]["rate_c_per_h"] is not None
    assert bal["sx"]["rate_c_per_h"] > bal["dx"]["rate_c_per_h"]
    assert 1.20 <= bal["delivery_ratio_sx_dx"] <= 1.80
    assert bal["recommended_duct_offset"] >= 1


def test_open_window_detector_zero_false_positives_and_winter_detection():
    """Vérifie < 1 % faux positifs sur 45 j et détection réelle sur ouverture fenêtre hivernale."""
    seed_rows = seed_3zone_imbalance_45d(44)
    false_hits = 0
    for i in range(4, len(seed_rows)):
        win = [
            {
                "epoch": seed_rows[j]["bucket_utc"],
                "status_code": seed_rows[j]["status_code"],
                "temp_ambient": seed_rows[j]["temp_ambient"],
                "weather_temp_ext": seed_rows[j]["t_ext"],
                "sensor_glitch_mask": 0,
            }
            for j in range(i - 2, i + 1)
        ]
        if detect_open_window_event(win)["detected"]:
            false_hits += 1
    assert (false_hits / len(seed_rows)) < 0.01

    # Simulation ouverture fenêtre à pas 120 s pendant 16 min à T_ext = 2 °C
    twin = DigitalTwin2R2C(sensor_mode="round", t_air=21.0, t_mass=20.6)
    frames = []
    ep0 = 1_795_910_000
    for idx in range(10):
        flt = FaultInjector(open_window_active=(idx >= 2))
        out = twin.step(status_code=5, power_actual=1, t_ext=2.0, wind_kmh=12.0, dt_s=120.0, faults=flt)
        frames.append({
            "epoch": ep0 + idx * 120,
            "timestamp": f"2026-11-29 12:{idx * 2:02d}:00",
            "status_code": 5,
            "temp_ambient": out["temp_ambient"],
            "weather_temp_ext": 2.0,
            "sensor_glitch_mask": 0,
        })
    res = detect_open_window_event(frames)
    assert res["detected"] is True
    assert res["drop_c"] <= -2.0
    assert res["duration_s"] >= 120


@given(
    c_a=st.floats(min_value=400.0, max_value=3000.0, allow_nan=False, allow_infinity=False),
    c_m=st.floats(min_value=2000.0, max_value=15000.0, allow_nan=False, allow_infinity=False),
    h_ae=st.floats(min_value=20.0, max_value=150.0, allow_nan=False, allow_infinity=False),
    h_am=st.floats(min_value=60.0, max_value=400.0, allow_nan=False, allow_infinity=False),
    h_me=st.floats(min_value=30.0, max_value=200.0, allow_nan=False, allow_infinity=False),
    p_low=st.floats(min_value=0.0, max_value=3000.0, allow_nan=False, allow_infinity=False),
    p_delta=st.floats(min_value=500.0, max_value=6000.0, allow_nan=False, allow_infinity=False),
)
@hyp_settings(max_examples=40)
def test_2r2c_trajectory_positivity_and_power_monotonicity(
    c_a: float, c_m: float, h_ae: float, h_am: float, h_me: float, p_low: float, p_delta: float
):
    """Une hausse de puissance de combustion entraîne toujours une température intérieure supérieure."""
    buckets = [{"t_amb": 19.0, "t_ext": 4.0, "wind": 8.0, "solar": 0.0} for _ in range(16)]
    params = np.array([c_a, c_m, h_ae, h_am, h_me, 1.2, 2.5], dtype=float)
    tr_low = simulate_2r2c_trajectory(buckets, [p_low] * 16, params)
    tr_high = simulate_2r2c_trajectory(buckets, [p_low + p_delta] * 16, params)
    assert all(math.isfinite(x) for x in tr_high)
    assert tr_high[-1] > tr_low[-1]


@given(
    status=st.sampled_from([0, 5, 7, 8]),
    t_ext=st.floats(min_value=-10.0, max_value=20.0, allow_nan=False, allow_infinity=False),
    drop=st.floats(min_value=0.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    dur_s=st.integers(min_value=60, max_value=360),
)
@hyp_settings(max_examples=50)
def test_open_window_guard_invariants(status: int, t_ext: float, drop: float, dur_s: int):
    """Aucun déclenchement si arrêt poêle, ΔT<10 °C, chute <2 °C ou maintien <120 s."""
    frames = [
        {"epoch": 1000, "status_code": status, "temp_ambient": 21.0, "weather_temp_ext": t_ext, "sensor_glitch_mask": 0},
        {"epoch": 1100, "status_code": status, "temp_ambient": 21.0 - drop, "weather_temp_ext": t_ext, "sensor_glitch_mask": 0},
        {"epoch": 1100 + dur_s, "status_code": status, "temp_ambient": 21.0 - drop, "weather_temp_ext": t_ext, "sensor_glitch_mask": 0},
    ]
    res = detect_open_window_event(frames)
    if status != 5 or (21.0 - t_ext) < 10.0 or drop < 2.0 or dur_s < 120:
        assert res["detected"] is False


class ThermalMaskStateMachine(RuleBasedStateMachine):
    """Machine à états Hypothesis sur masque fonte 120 min, verrou T_sec et fenêtre ouverte."""

    def __init__(self):
        super().__init__()
        self.ep = 1_795_900_000
        self.buckets: list[dict] = []

    @initialize()
    def init_buckets(self):
        self.ep = 1_795_900_000
        self.buckets = [{
            "bucket_utc": self.ep,
            "t_amb": 20.0,
            "t_ext": 2.0,
            "wind": 8.0,
            "solar": 0.0,
            "p_comb": 5000.0,
            "status": 5,
            "t_fumes": 140.0,
            "t_probe_k": 500.0,
        }]

    @rule(t_amb=st.floats(min_value=14.0, max_value=24.0, allow_nan=False, allow_infinity=False), is_off=st.booleans())
    def append_step(self, t_amb: float, is_off: bool):
        self.ep += 900
        self.buckets.append({
            "bucket_utc": self.ep,
            "t_amb": round(t_amb),
            "t_ext": 2.0,
            "wind": 8.0,
            "solar": 0.0,
            "p_comb": 0.0 if is_off else 5000.0,
            "status": 0 if is_off else 5,
            "t_fumes": 28.0 if is_off else 140.0,
            "t_probe_k": 32.0 if is_off else 500.0,
        })

    @invariant()
    def cast_iron_and_tsec_invariants(self):
        masks = compute_thermal_masks(self.buckets, t_sec_setback_c=17.0, has_secondary=True)
        for idx, b in enumerate(self.buckets):
            if b["status"] != 0:
                assert masks["cast_iron_free"][idx] is False
            if b["status"] == 0 and float(b["t_amb"]) <= 18.0:
                assert masks["secondary_active_mask"][idx] is True


TestThermalMaskStateMachine = ThermalMaskStateMachine.TestCase
TestThermalMaskStateMachine.settings = hyp_settings(max_examples=20, stateful_step_count=12)


def test_lot3_advisor_recalibrate_zones_and_open_window_card():
    """Teste POST /api/advisor/recalibrate-thermal, GET /api/advisor/zones et la carte open_window_hint."""
    database.init_all_databases()
    with temporary_settings({"comm_mode": "simulation"}):
        client = TestClient(app)
        r_rec = client.post("/api/advisor/recalibrate-thermal")
        assert r_rec.status_code == 200
        b_rec = r_rec.json()
        assert b_rec["read_only"] is True
        assert b_rec["salon_model"]["tau_slow_h"] > 0.0

        r_z = client.get("/api/advisor/zones")
        assert r_z.status_code == 200
        b_z = r_z.json()
        assert b_z["read_only"] is True
        assert b_z["salon_model"]["tau_slow_h"] is not None
        assert len(b_z["zones"]) == 3

        with patch(
            "routers.advisor.get_cached_thermal_summary",
            return_value={"open_window": {"detected": True, "message": "Aération test -2 °C"}},
        ):
            r_cards = client.get("/api/advisor/cards")
            assert r_cards.status_code == 200
            ids = [c["card_id"] for c in r_cards.json()["cards"]]
            assert "open_window_hint_active" in ids


def test_1r1c_short_history_no_circular_reference_and_advisor_zones_200():
    """< 14 jours de telemetry_15m ne doit pas créer de référence circulaire lors du json.dumps (1R1C)."""
    import json
    from analytics.thermal_inertia import calibrate_and_store_thermal_models, identify_salon_thermal_model

    base_ep = 1_795_900_000
    raw_rows = [
        {
            "bucket_utc": base_ep + step * 900,
            "temp_ambient": 20.0 + (0.2 if step < 8 else -0.1),
            "t_ext": 5.0,
            "wind_kmh": 6.0,
            "solar_wm2": 0.0,
            "useful_power_w": 4500.0 if step < 8 else 0.0,
            "status_code": 5 if step < 8 else 0,
            "temp_fumes": 135.0 if step < 8 else 26.0,
            "temp_probe_k": 480.0 if step < 8 else 30.0,
        }
        for step in range(24)
    ]
    buckets = normalize_15m_buckets(raw_rows)
    model = identify_salon_thermal_model(buckets, has_secondary=False)
    assert model["params"] is not model
    serialized = json.dumps(model)
    assert model["model_type"] in ("salon_prior", "salon_1R1C_integral")
    assert '"model_type": "salon_prior"' in serialized

    database.init_all_databases()
    with temporary_settings({"comm_mode": "agua_cloud"}):
        conn = database.get_db("agua_cloud")
        try:
            conn.execute("DELETE FROM thermal_model")
            conn.execute("DELETE FROM telemetry_15m")
            for r in raw_rows:
                conn.execute(
                    "INSERT INTO telemetry_15m "
                    "(bucket_utc, t_amb_med, t_ext_mean, wind_mean, solar_mean, p_comb_mean, status_mode, t_fumes_med, t_probe_k_med) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["bucket_utc"],
                        r["temp_ambient"],
                        r["t_ext"],
                        r["wind_kmh"],
                        r["solar_wm2"],
                        r["useful_power_w"],
                        r["status_code"],
                        r["temp_fumes"],
                        r["temp_probe_k"],
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        try:
            calibrated = calibrate_and_store_thermal_models(mode="agua_cloud")
            assert calibrated["salon_model"]["model_type"] == "salon_prior"

            conn = database.get_db("agua_cloud")
            try:
                conn.execute("DELETE FROM thermal_model")
                conn.commit()
            finally:
                conn.close()

            client = TestClient(app)
            r_zones = client.get("/api/advisor/zones")
            assert r_zones.status_code == 200
            assert r_zones.json()["salon_model"]["model_type"] == "salon_prior"
        finally:
            conn = database.get_db("agua_cloud")
            try:
                conn.execute("DELETE FROM thermal_model")
                conn.execute("DELETE FROM telemetry_15m")
                conn.commit()
            finally:
                conn.close()
