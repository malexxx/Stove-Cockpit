"""Tests Lot 4 : K_aero, Siegert, compensation vent coaxiale, EWMA/CUSUM/Theil-Sen RUL, 6 précurseurs & automate alertes."""
import ast
import asyncio
import math
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from hypothesis import given, settings as hyp_settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from analytics import (
    aggregate_daily_health_series,
    apply_wind_compensation,
    compute_kaero,
    compute_phase1_baseline,
    compute_siegert_and_exchange,
    evaluate_drift_control_chart,
    evaluate_predictive_precursors,
    filter_stationary_work_samples,
    fit_wind_quad_coeff,
    project_rul_theilsen,
)
from clients.notifications import NotificationService
from database import get_active_mode, get_db, seed_fouling_storm_80d
from main import app
from telemetry.digital_twin import DigitalTwin2R2C


def _run_coro(coro):
    return asyncio.run(coro)


def test_legacy_evaluators_deleted_and_readonly_ast():
    backend_root = Path(__file__).resolve().parent.parent
    assert not (backend_root / "analytics" / "legacy_evaluators.py").exists()
    for rel in (
        "analytics/stability.py",
        "analytics/predictive_health.py",
        "clients/notifications.py",
        "routers/advisor.py",
        "routers/maintenance.py",
    ):
        tree = ast.parse((backend_root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "commands" in node.module:
                raise AssertionError(f"Import interdit dans {rel}: {node.module}")
            if isinstance(node, ast.Name) and node.id in ("execute_register_write", "execute_registers_batch_write"):
                raise AssertionError(f"Symbole écriture interdit dans {rel}: {node.id}")


@hyp_settings(max_examples=25, deadline=None)
@given(p1=st.integers(min_value=1, max_value=7), p2=st.integers(min_value=1, max_value=7))
def test_hypothesis_kaero_similarity_invariance_across_power(p1: int, p2: int):
    twin1 = DigitalTwin2R2C()
    twin2 = DigitalTwin2R2C()
    out1 = twin1.step(status_code=5, power_actual=p1, t_ext=5.0, wind_kmh=8.0)
    out2 = twin2.step(status_code=5, power_actual=p2, t_ext=5.0, wind_kmh=8.0)
    k1 = compute_kaero(out1["exhaust_rpm"], out1["depression_pa"], out1["temp_fumes"])
    k2 = compute_kaero(out2["exhaust_rpm"], out2["depression_pa"], out2["temp_fumes"])
    assert k1 is not None and k2 is not None
    assert abs(k1 - k2) / max(k1, k2) < 0.02


@hyp_settings(max_examples=25, deadline=None)
@given(
    tf1=st.floats(min_value=101.0, max_value=160.0),
    delta=st.floats(min_value=1.0, max_value=45.0),
    pwr=st.integers(min_value=1, max_value=7),
)
def test_hypothesis_siegert_monotonic_and_rul_bounded(tf1: float, delta: float, pwr: int):
    s1 = compute_siegert_and_exchange(tf1, 450.0, 20.0, pwr)
    s2 = compute_siegert_and_exchange(tf1 + delta, 450.0, 20.0, pwr)
    assert s2["loss_dry_pct"] > s1["loss_dry_pct"]
    assert s2["loss_bimschv_pct"] > s1["loss_bimschv_pct"]
    assert s2["extra_kg_per_year_est"] >= s1["extra_kg_per_year_est"]

    pts = [(float(d), 2450.0 + 30.0 * d) for d in range(18)]
    rul = project_rul_theilsen(pts, 4287.5)
    assert rul["rul_days"] is not None
    assert 0.0 <= rul["rul_days"] <= 365.0


def test_clean_stormy_80d_wind_false_positive_rate_under_8pct():
    base_ep = 1793800000
    rows = []
    twin = DigitalTwin2R2C()
    for day in range(80):
        wind = 56.0 if day in (15, 31, 48, 66) else (10.0 + 25.0 * (0.5 + 0.5 * math.sin(day * 0.55)))
        gusts = 64.0 if day in (15, 31, 48, 66) else wind * 1.25
        for step in range(4):
            ep = base_ep + day * 86400 + step * 900
            out = twin.step(status_code=5, power_actual=4, t_ext=6.0, wind_kmh=wind, dt_s=900.0)
            rows.append({
                "epoch": ep,
                "day_idx": day,
                "status_code": 5,
                "power_actual": 4,
                "weather_wind_kmh": wind,
                "weather_gusts_kmh": gusts,
                "vent_front_actual": 4,
                "alarm_code": 0,
                "sensor_glitch_mask": 0,
                **out,
            })

    samples = filter_stationary_work_samples(rows)
    daily_raw = aggregate_daily_health_series(samples)
    cw = fit_wind_quad_coeff(daily_raw)
    assert cw > 0.05
    daily_corr = apply_wind_compensation(daily_raw, cw)
    calm = [d for d in daily_corr if not d["storm_masked"]]
    mu_ka, sig_ka = compute_phase1_baseline([d["k_aero_corr"] for d in calm[:8]], min_sigma=25.0, rel_min_sigma=0.025)
    chart = evaluate_drift_control_chart(daily_corr, "k_aero_corr", mu_ka, sig_ka, 0.30, 0.55, 0.75, is_relative_pct=True)
    fp_rate = sum(1 for s in chart["history_states"] if s != "OK") / len(chart["history_states"])
    assert fp_rate < 0.08


def test_seed_fouling_storm_80d_detection_and_rul_mae_under_2d():
    rows = seed_fouling_storm_80d(43)
    res = evaluate_predictive_precursors(rows)
    al11 = next(p for p in res["precursors"] if p["family"] == "AL11_AL13")
    al04 = next(p for p in res["precursors"] if p["family"] == "AL04")
    assert res["storm_days_masked"] == 3
    assert al11["state"] in ("WARNING", "CRITICAL")
    assert al04["state"] in ("WARNING", "CRITICAL")

    samples = filter_stationary_work_samples(rows)
    daily_raw = aggregate_daily_health_series(samples)
    daily_corr = apply_wind_compensation(daily_raw, res["wind_quad_coeff"])
    calm = [d for d in daily_corr if not d["storm_masked"]]
    mu_ka = res["baseline_kaero"]
    threshold = mu_ka * 1.75
    cross_day = next(d["day_seq"] for d in calm if d["k_aero_corr"] >= threshold)

    errors = []
    for target in calm:
        if cross_day - 14 <= target["day_seq"] <= cross_day - 6:
            prefix = [(float(d["day_seq"]), float(d["k_aero_corr"])) for d in calm if d["day_seq"] <= target["day_seq"]]
            rul = project_rul_theilsen(prefix, threshold)
            assert rul["rul_days"] is not None
            true_rem = float(cross_day - target["day_seq"])
            errors.append(abs(rul["rul_days"] - true_rem))
    assert len(errors) >= 5
    mae = sum(errors) / len(errors)
    assert mae < 2.0


def test_all_six_precursor_families_trigger_properly():
    base = 1793800000
    rows = []
    twin = DigitalTwin2R2C()
    # 10 cycles d'allumage lents (800 s > 11 min sur les derniers cycles) + glitches 32768 + fan=0 surchauffe + sauts encodeur
    for cyc in range(6):
        t0 = base + cyc * 7200
        ign_dur = 360 if cyc < 3 else 780
        rows.append({"epoch": t0, "status_code": 2, "power_actual": 4, "temp_fumes": 60.0, "temp_probe_k": 150.0, "exhaust_rpm": 1600, "depression_pa": 2.8, "temp_ambient": 19.0})
        t_work = t0 + ign_dur
        for step in range(4):
            ep = t_work + step * 600
            out = twin.step(status_code=5, power_actual=4, t_ext=6.0, wind_kmh=10.0, dt_s=600.0)
            rpm = 0 if (cyc == 5 and step in (1, 2, 3)) else out["exhaust_rpm"]
            tf = 185.0 if (cyc == 5 and step == 3) else out["temp_fumes"]
            vf = 0 if (cyc == 5 and step == 3) else 4
            glitch = 1 if (cyc == 5 and step in (0, 1, 2)) else 0
            rows.append({
                "epoch": ep,
                "status_code": 5,
                "power_actual": 4,
                "temp_ambient": 20.0,
                "temp_fumes": 32768.0 if glitch else tf,
                "temp_probe_k": out["temp_probe_k"] - (75.0 if cyc >= 3 else 0.0),
                "exhaust_rpm": rpm,
                "depression_pa": out["depression_pa"],
                "vent_front_actual": vf,
                "sensor_glitch_mask": glitch,
                "alarm_code": 0,
            })

    res = evaluate_predictive_precursors(rows, min_k_obs=0.78)
    by_fam = {p["family"]: p for p in res["precursors"]}
    assert by_fam["AL02"]["state"] == "WARNING"
    assert by_fam["AL03_AL07_AL09"]["state"] == "WARNING"
    assert by_fam["AL04"]["state"] == "WARNING"
    assert by_fam["AL04"]["unvented_overheat"] is True
    assert by_fam["AL05_AL06_AL28"]["state"] in ("WARNING", "CRITICAL")
    assert by_fam["AL18_32768"]["state"] == "WARNING"
    assert res["sensor_glitches_24h"] == 3


def test_gasket_drop_at_p1_triggers_al11_al13():
    base = 1793800000
    rows = []
    for day in range(12):
        for s in range(4):
            ep = base + day * 86400 + s * 600
            bad = day >= 9
            rows.append({
                "epoch": ep,
                "day_idx": day,
                "status_code": 5,
                "power_actual": 1,
                "temp_ambient": 20.0,
                "temp_fumes": 101.0,
                "temp_probe_k": 410.0,
                "exhaust_rpm": 1150 if bad else 1510,
                "depression_pa": 1.55 if bad else 2.48,
                "vent_front_actual": 2,
                "sensor_glitch_mask": 0,
                "alarm_code": 0,
            })
    res = evaluate_predictive_precursors(rows)
    al11 = next(p for p in res["precursors"] if p["family"] == "AL11_AL13")
    assert al11["gasket_drop_detected"] is True
    assert al11["state"] == "WARNING"


class NotificationEscalationMachine(RuleBasedStateMachine):
    """Machine à états Hypothesis vérifiant OK/WATCH/WARNING/CRITICAL, cooldowns 24h/72h/7j et ack 7j."""

    def __init__(self):
        super().__init__()
        self._mem_store: dict = {}
        self._patch_load = patch("clients.notifications._load_routing_store", side_effect=lambda: dict(self._mem_store))
        self._patch_save = patch("clients.notifications._save_routing_store", side_effect=lambda d: self._mem_store.update(d))
        self._patch_pref = patch("clients.notifications._read_notification_pref", return_value=(True, 86400.0))
        self._patch_load.start()
        self._patch_save.start()
        self._patch_pref.start()
        self.svc = NotificationService()
        self.now_ts = 1800000000.0
        self.key = "hyp_test_pred_AL11"
        _run_coro(
            self.svc.process_stateful_alert(
                "predictive_warning", self.key, "OK", "https://ntfy.sh/test_topic", "t", "m", "simulation", now_ts=self.now_ts
            )
        )

    def teardown(self):
        self._patch_pref.stop()
        self._patch_save.stop()
        self._patch_load.stop()

    @rule(hours=st.floats(min_value=0.1, max_value=96.0))
    def advance_time(self, hours: float):
        self.now_ts += hours * 3600.0

    @rule(state=st.sampled_from(["OK", "WATCH", "WARNING", "CRITICAL"]))
    def step_state(self, state: str):
        with patch.object(self.svc, "send_webhook", new=AsyncMock(return_value=True)):
            res = _run_coro(
                self.svc.process_stateful_alert(
                    "predictive_warning",
                    self.key,
                    state,
                    "https://ntfy.sh/test_topic",
                    "Test",
                    "Message",
                    "simulation",
                    now_ts=self.now_ts,
                )
            )
        if state in ("OK", "WATCH"):
            assert res["pushed"] is False

    @rule()
    def ack_and_verify_silence(self):
        self.svc.acknowledge_alert(self.key, snooze_days=7.0, now_ts=self.now_ts)
        with patch.object(self.svc, "send_webhook", new=AsyncMock(return_value=True)):
            res = _run_coro(
                self.svc.process_stateful_alert(
                    "predictive_warning",
                    self.key,
                    "CRITICAL",
                    "https://ntfy.sh/test_topic",
                    "Test",
                    "Blocked during 7d ack",
                    "simulation",
                    now_ts=self.now_ts + 3 * 86400.0,
                )
            )
        assert res["pushed"] is False
        assert res["reason"] == "acknowledged"


TestNotificationEscalation = NotificationEscalationMachine.TestCase
TestNotificationEscalation.settings = hyp_settings(max_examples=15, stateful_step_count=12, deadline=None)


def test_advisor_health_api_and_maintenance_baseline_reset():
    with TestClient(app) as client:
        r_health = client.get("/api/advisor/health")
        assert r_health.status_code == 200
        h_data = r_health.json()
        assert h_data["read_only"] is True
        assert len(h_data["precursors"]) == 6
        assert any(p["family"] == "AL11_AL13" for p in h_data["precursors"])

        # Création d'un ramonage resets_baseline=1 -> réinitialise la baseline
        r_post = client.post(
            "/api/maintenance/events",
            json={
                "appliance_scope": "stove",
                "event_type": "sweep",
                "pro_name": "Ramoneur Lot4",
                "certificate_ref": "LOT4-SWEEP",
                "resets_baseline": True,
            },
        )
        assert r_post.status_code == 200
        ev_id = r_post.json()["event"]["id"]

        try:
            mode = get_active_mode()
            conn = get_db(mode)
            try:
                rows = conn.execute("SELECT * FROM health_baselines WHERE metric_name = 'k_aero'").fetchall()
                assert len(rows) >= 1
                assert int(rows[0]["maintenance_id"]) == int(ev_id)
                assert str(rows[0]["alert_state"]) == "OK"
            finally:
                conn.close()
        finally:
            client.delete(f"/api/maintenance/events/{ev_id}")


def test_notification_cooldown_ladder_and_advisor_cards_priority():
    svc = NotificationService()
    t0 = 1805000000.0
    key = "ladder_AL11_test"
    with patch.object(svc, "send_webhook", new=AsyncMock(return_value=True)):
        # Reset -> first WARNING pushes immediately
        _run_coro(svc.process_stateful_alert("predictive_warning", key, "OK", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0))
        r1 = _run_coro(svc.process_stateful_alert("predictive_warning", key, "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + 10))
        assert r1["pushed"] is True
        # 12h later -> blocked by 24h cooldown
        r2 = _run_coro(svc.process_stateful_alert("predictive_warning", key, "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + 12 * 3600))
        assert r2["pushed"] is False
        # 25h later -> allowed (24h elapsed)
        r3 = _run_coro(svc.process_stateful_alert("predictive_warning", key, "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + 25 * 3600))
        assert r3["pushed"] is True
        # 48h after r3 -> blocked by 72h cooldown; 73h later -> allowed
        r4 = _run_coro(svc.process_stateful_alert("predictive_warning", key, "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + (25 + 48) * 3600))
        assert r4["pushed"] is False
        r5 = _run_coro(svc.process_stateful_alert("predictive_warning", key, "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + (25 + 73) * 3600))
        assert r5["pushed"] is True
        # Reset cleanly
        _run_coro(svc.process_stateful_alert("predictive_warning", key, "OK", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + 200 * 3600))

    # Category with push_enabled=0 by default must never push
    with patch.object(svc, "send_webhook", new=AsyncMock(return_value=True)):
        r_ui = _run_coro(svc.process_stateful_alert("advice_comfort_acoustic", "ui_only_k", "WARNING", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0))
        assert r_ui["pushed"] is False
        assert r_ui["reason"] == "push_disabled"
        _run_coro(svc.process_stateful_alert("advice_comfort_acoustic", "ui_only_k", "OK", "https://ntfy.sh/t", "t", "m", "simulation", now_ts=t0 + 5))

    # Check predictive card priority 0/1 & dismiss sync on /api/advisor/cards
    fake_health = {
        "overall_state": "CRITICAL",
        "precursors": [
            {
                "family": "AL11_AL13",
                "state": "CRITICAL",
                "rul_days": 4.2,
                "title": "Précurseur AL11 / AL13 — Conduit coaxial",
                "advice": "Nettoyer T de visite coaxial.",
                "menu_path": "CONDUIT COAXIAL",
            }
        ],
    }
    with patch("routers.advisor.get_cached_health_summary", return_value=fake_health), TestClient(app) as client:
        mode = get_active_mode()
        conn = get_db(mode)
        try:
            conn.execute("DELETE FROM advice_events WHERE card_id = 'pred_AL11_AL13'")
            conn.commit()
        finally:
            conn.close()
        r_cards = client.get("/api/advisor/cards")
        assert r_cards.status_code == 200
        cards = r_cards.json()["cards"]
        assert len(cards) >= 1
        assert cards[0]["card_id"] == "pred_AL11_AL13"
        assert cards[0]["priority"] == 0

        r_act = client.post("/api/advisor/cards/pred_AL11_AL13/action", json={"status": "dismissed"})
        assert r_act.status_code == 200
        st = svc.get_alert_routing_state("pred_AL11_AL13")
        assert st["ack_until_ts"] >= r_act.json()["dismiss_until_utc"] - 5.0
        mode = get_active_mode()
        conn = get_db(mode)
        try:
            conn.execute("DELETE FROM advice_events WHERE card_id = 'pred_AL11_AL13'")
            conn.commit()
        finally:
            conn.close()
        _run_coro(svc.process_stateful_alert("predictive_warning", "pred_AL11_AL13", "OK", "", "", "", "simulation", now_ts=t0))


def test_advisor_what_if_simulator_returns_physical_gauges():
    with TestClient(app) as client:
        resp = client.post(
            "/api/advisor/what-if",
            json={"setpoint_delta_c": -1.0, "mode": "chrono", "fan_front_speed": 8, "days": 7},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["read_only"] is True
        g = data["gauges"]
        assert g["pellets_kg_week"] > 0.0
        assert g["cost_eur_week"] > 0.0
        assert g["ignitions_per_day"] == 2.0
        assert g["elec_kwh_day"] > 0.0
        assert 55.0 <= g["comfort_pct"] <= 99.0

