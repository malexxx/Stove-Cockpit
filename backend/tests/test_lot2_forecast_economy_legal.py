# -*- coding: utf-8 -*-
"""Suite pytest + hypothesis validant le Lot 2 (COSTIC, Huber-Ridge, ACI/WCP, Tempo, Énergie, Carnet légal)."""
import ast
from datetime import datetime
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from hypothesis import given, settings as hyp_settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from analytics.energy_arbitrage import (
    compute_bivalence_temp_c,
    compute_nobis_useful_kwh_cost,
    compute_pac_cop,
    compute_secondary_useful_kwh_cost,
)
from analytics.forecast import (
    build_daily_rows_from_twin_seed,
    calculate_forecast_runway,
    compute_costic_dju,
    compute_wcp_aci_intervals,
    project_stock_runway_bounds,
    run_walk_forward_backtest,
)
from analytics.legal_logbook import evaluate_legal_compliance
from clients.tempo_service import TempoService, apply_cre_tempo_red_guard
import database
from database.seeder import seed_secondary_setback_45d, seed_winter_180d
from main import app
from tests.helpers import temporary_settings


def test_lot2_readonly_modules_never_import_commands():
    """Tous les modules analytiques et routeurs Lot 2 sont 100 % lecture seule vis-à-vis de Micronova."""
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    targets = (
        "analytics/forecast.py",
        "analytics/energy_arbitrage.py",
        "analytics/legal_logbook.py",
        "clients/tempo_service.py",
        "routers/maintenance.py",
        "routers/advisor.py",
    )
    for rel in targets:
        with open(os.path.join(backend_dir, rel), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        assert all("commands" not in m for m in mods), f"{rel} ne doit jamais importer commands"


def test_costic_dju_exact_reference_case():
    """Vérifie la formule COSTIC OPERAT sur l'exemple de référence (10 °C / 22 °C, base 18 °C -> 2,88)."""
    assert abs(compute_costic_dju(10.0, 22.0, 18.0) - 2.88) < 1e-6
    assert compute_costic_dju(18.0, 24.0, 18.0) == 0.0
    assert abs(compute_costic_dju(2.0, 10.0, 18.0) - 12.0) < 1e-6


@given(
    t_a=st.floats(min_value=-25.0, max_value=35.0, allow_nan=False, allow_infinity=False),
    t_b=st.floats(min_value=-25.0, max_value=35.0, allow_nan=False, allow_infinity=False),
    delta=st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False),
)
@hyp_settings(max_examples=80)
def test_costic_dju_invariants(t_a: float, t_b: float, delta: float):
    """DJU COSTIC positif, nul si T_min >= S et monotone décroissant avec la température."""
    t_min, t_max = min(t_a, t_b), max(t_a, t_b)
    dju = compute_costic_dju(t_min, t_max, 18.0)
    assert dju >= 0.0
    if t_min >= 18.0:
        assert dju == 0.0
    dju_warmer = compute_costic_dju(t_min + delta, t_max + delta, 18.0)
    assert dju_warmer <= dju + 1e-9


@given(
    preds=st.lists(st.floats(min_value=0.0, max_value=35.0, allow_nan=False, allow_infinity=False), min_size=1, max_size=7),
    residuals=st.lists(st.floats(min_value=0.0, max_value=8.0, allow_nan=False, allow_infinity=False), min_size=0, max_size=40),
    stock_kg=st.floats(min_value=0.0, max_value=2000.0, allow_nan=False, allow_infinity=False),
)
@hyp_settings(max_examples=60)
def test_wcp_aci_intervals_and_runway_ordering(preds: list[float], residuals: list[float], stock_kg: float):
    """Garantit 0 <= P10 <= P50 <= P90 et 0 <= runway_P10 <= runway_P50 <= runway_P90."""
    bounds, alpha_t = compute_wcp_aci_intervals(residuals, preds)
    assert 0.01 <= alpha_t <= 0.50
    f_days = []
    for p10, p50, p90 in bounds:
        assert 0.0 <= p10 <= p50 <= p90
        f_days.append({"p10_kg": p10, "p50_kg": p50, "p90_kg": p90})
    proj = project_stock_runway_bounds(stock_kg, f_days)
    assert 0.0 <= proj["runway_days_p10"] <= proj["runway_days_p50"] <= proj["runway_days_p90"]
    runway_scalar = calculate_forecast_runway(stock_kg, {"forecast_daily_means": [6.0, 7.0, 8.0]})
    assert runway_scalar >= 0.0


def test_winter_180d_walk_forward_accuracy_and_cold_wave():
    """Valide MAE routine < 1,5 kg/j et vague de froid J75-J92 < 1,3 kg/j sur seed_winter_180d(42)."""
    daily_rows = build_daily_rows_from_twin_seed(seed_winter_180d(42), has_secondary=True)
    assert len(daily_rows) == 180
    bt = run_walk_forward_backtest(daily_rows, start_day=14)
    assert bt["mae_kg"] < 1.5, f"MAE routine trop élevée: {bt['mae_kg']} kg/j"

    cold_errs = [p["abs_err"] for p in bt["predictions"] if 75 <= int(p["day_idx"]) <= 92]
    assert len(cold_errs) > 10
    cold_mae = sum(cold_errs) / len(cold_errs)
    assert cold_mae < 1.3, f"MAE vague de froid trop élevée: {cold_mae:.3f} kg/j"
    assert bt["coverage"] >= 0.78


def test_secondary_setback_override_excludes_gas_days():
    """Valide l'exclusion automatique secondary_override = 1 sur les journées sur chauffage secondaire."""
    daily_rows = build_daily_rows_from_twin_seed(seed_secondary_setback_45d(47), has_secondary=True)
    flagged = [r for r in daily_rows if r["secondary_override"] == 1]
    assert len(flagged) >= 6
    for r in flagged:
        assert r["active_hours"] < 2.0
        assert r["dju_costic"] > 8.0


def test_energy_arbitrage_benchmarks_and_pac_bivalence():
    """Vérifie les coûts utiles (Nobis vs Gaz/Fioul/Élec/PAC) et les températures de bivalence p. 29."""
    nobis = compute_nobis_useful_kwh_cost(bag_price_eur=5.78)
    assert 9.10 <= nobis["cents_per_kwh_th"] <= 9.25

    gas = compute_secondary_useful_kwh_cost(
        {"energy_type": "gas", "subtype": "condensing_92_pcs", "unit_price_eur": 0.1690},
        nobis_cost_eur_kwh=nobis["eur_per_kwh_th"],
    )
    assert 18.2 <= gas["cents_per_kwh_th"] <= 18.5
    assert gas["priority"] == "stove_always"

    oil = compute_secondary_useful_kwh_cost(
        {"energy_type": "oil", "subtype": "condensing_93", "unit_price_eur": 1.62},
        nobis_cost_eur_kwh=nobis["eur_per_kwh_th"],
    )
    assert 17.3 <= oil["cents_per_kwh_th"] <= 17.6

    biv_35 = compute_bivalence_temp_c(0.2001, nobis["eur_per_kwh_th"], "air_water_35")
    biv_aa = compute_bivalence_temp_c(0.2001, nobis["eur_per_kwh_th"], "air_air")
    biv_55 = compute_bivalence_temp_c(0.2001, nobis["eur_per_kwh_th"], "air_water_55")
    assert -11.5 <= biv_35["t_biv_c"] <= -10.3
    assert -7.8 <= biv_aa["t_biv_c"] <= -6.6
    assert -2.2 <= biv_55["t_biv_c"] <= -0.9

    biv_red_hp = compute_bivalence_temp_c(0.7295, nobis["eur_per_kwh_th"], "air_water_35")
    assert biv_red_hp["priority"] == "stove_100_pct"


@given(
    t_cold=st.floats(min_value=-15.0, max_value=15.0, allow_nan=False, allow_infinity=False),
    delta=st.floats(min_value=0.0, max_value=12.0, allow_nan=False, allow_infinity=False),
    subtype=st.sampled_from(["air_water_35", "air_air", "air_water_55"]),
)
@hyp_settings(max_examples=50)
def test_pac_cop_monotonicity(t_cold: float, delta: float, subtype: str):
    """Le COP PAC EN 14511 croît de manière monotone avec la température extérieure."""
    assert compute_pac_cop(t_cold, subtype) <= compute_pac_cop(t_cold + delta, subtype) + 1e-9


class LegalComplianceStateMachine(RuleBasedStateMachine):
    """Machine à états Hypothesis vérifiant les décrets 2023-641, 2009-649 et 2020-912."""

    def __init__(self):
        super().__init__()
        self.now_ts = 1_795_900_000
        self.energy_type = "gas"
        self.events: list[dict] = []
        self.kg_since_sweep = 0.0
        self.cat_hours = 1200.0

    @initialize()
    def init_state(self):
        self.energy_type = "gas"
        self.events = []
        self.kg_since_sweep = 0.0
        self.cat_hours = 1200.0

    @rule(energy=st.sampled_from(["gas", "oil", "pac", "electric", "none"]))
    def switch_secondary(self, energy: str):
        self.energy_type = energy

    @rule(scope=st.sampled_from(["stove", "secondary"]), ev_type=st.sampled_from(["sweep", "annual_service", "pac_service"]), age_d=st.integers(min_value=1, max_value=900))
    def log_event(self, scope: str, ev_type: str, age_d: int):
        self.events.append({
            "appliance_scope": scope,
            "event_type": ev_type,
            "ts_utc": self.now_ts - age_d * 86400,
        })
        if scope == "stove" and ev_type == "sweep" and age_d < 30:
            self.kg_since_sweep = 0.0

    @rule(kg=st.floats(min_value=0.0, max_value=600.0, allow_nan=False, allow_infinity=False))
    def burn_pellets(self, kg: float):
        self.kg_since_sweep = min(5000.0, self.kg_since_sweep + kg)

    @invariant()
    def obligations_match_decree_rules(self):
        res = evaluate_legal_compliance(
            self.events,
            {"sweeps_per_year_required": 1, "sweep_tonnage_warn_kg": 2200.0},
            {"energy_type": self.energy_type},
            self.kg_since_sweep,
            self.cat_hours,
            now_ts=self.now_ts,
        )
        by_k = {o["key"]: o for o in res["obligations"]}
        if self.kg_since_sweep >= 2200.0 and (by_k["stove_sweep"]["days_remaining"] is None or by_k["stove_sweep"]["days_remaining"] >= 0):
            assert by_k["stove_sweep"]["status"] == "TONNAGE_WARN"
        if self.energy_type in ("electric", "none"):
            assert by_k["secondary_service"]["status"] == "not_applicable"
        elif self.energy_type == "pac":
            assert "2020-912" in by_k["secondary_service"]["decree_ref"]
        else:
            assert "2009-649" in by_k["secondary_service"]["decree_ref"]


TestLegalComplianceStateMachine = LegalComplianceStateMachine.TestCase
TestLegalComplianceStateMachine.settings = hyp_settings(max_examples=25, stateful_step_count=12)


def test_tempo_cre_guards_and_red_eve_push():
    """Vérifie la garde CRE 24/31 déc + dimanche et la notification veille Jour Rouge à 11h15."""
    assert apply_cre_tempo_red_guard("2026-12-24", "RED") == "WHITE"
    assert apply_cre_tempo_red_guard("2026-12-31", "RED") == "WHITE"
    assert apply_cre_tempo_red_guard("2026-11-29", "RED") == "WHITE"  # Dimanche
    assert apply_cre_tempo_red_guard("2026-12-01", "RED") == "RED"

    svc = TempoService()

    def _fake_resp(data):
        m = MagicMock()
        m.json.return_value = data
        m.raise_for_status.return_value = None
        return m

    fake_http = MagicMock()
    fake_http.get = AsyncMock(
        side_effect=[
            _fake_resp({"dateJour": "2026-12-01", "codeJour": 2}),
            _fake_resp({"dateJour": "2026-12-02", "codeJour": 3}),
        ]
    )

    class _Ctx:
        async def __aenter__(self):
            return fake_http

        async def __aexit__(self, *_a):
            return False

    import asyncio

    with tempfile.TemporaryDirectory() as tmpdir:
        sys_db = os.path.join(tmpdir, "sys.db")
        mode_db = os.path.join(tmpdir, "sim.db")
        with (
            patch.object(database, "DATA_DIR", tmpdir),
            patch.object(database, "SYSTEM_DB_PATH", sys_db),
            patch.object(database, "MODE_DB_PATHS", {"simulation": mode_db, "agua_cloud": mode_db, "local_gateway": mode_db}),
            patch("clients.borrow_http_client", return_value=_Ctx()),
            patch("clients.tempo_service.notification_service.send_category_webhook", new_callable=AsyncMock, return_value=True) as mock_push,
        ):
            database.reset_secret_key_cache()
            database.reset_db_caches()
            database.init_all_databases()
            sc = database.get_sys_db()
            sc.execute("UPDATE house_profile SET tempo_enabled = 1 WHERE id = 1")
            sc.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('webhook_url', 'https://ntfy.sh/test-nobis-lot2')")
            sc.commit()
            sc.close()

            out = asyncio.run(svc.check_and_notify_red_eve())
            assert out["state"]["is_red_tomorrow"] is True
            assert out["notified"] is True
            mock_push.assert_awaited_once()
        database.reset_secret_key_cache()
        database.reset_db_caches()


def test_lot2_rest_endpoints_lifecycle():
    """Teste /api/pellets/forecast, secondary-override, /api/advisor/energy-legal et /api/maintenance/events."""
    database.init_all_databases()
    with temporary_settings({"comm_mode": "simulation"}):
        client = TestClient(app)
        assert client.post("/api/poll-now").status_code == 200

        r_fc = client.get("/api/pellets/forecast")
        assert r_fc.status_code == 200
        b_fc = r_fc.json()
        assert b_fc["read_only"] is True
        assert len(b_fc["days"]) >= 1
        assert "runway_days_p10" in b_fc["runway"]

        today_iso = datetime.now().strftime("%Y-%m-%d")
        r_ov = client.post("/api/pellets/secondary-override", json={"date_iso": today_iso, "secondary_override": True})
        assert r_ov.status_code == 200
        assert r_ov.json()["secondary_override"] == 1
        client.post("/api/pellets/secondary-override", json={"date_iso": today_iso, "secondary_override": False})

        r_el = client.get("/api/advisor/energy-legal")
        assert r_el.status_code == 200
        b_el = r_el.json()
        assert b_el["read_only"] is True
        assert "arbitrage" in b_el and "legal_compliance" in b_el

        r_add = client.post(
            "/api/maintenance/events",
            json={"appliance_scope": "stove", "event_type": "sweep", "pro_name": "Ramoneur Test", "certificate_ref": "CERT-2026"},
        )
        assert r_add.status_code == 200
        ev_id = r_add.json()["event"]["id"]
        assert client.get("/api/maintenance/events").status_code == 200
        assert client.delete(f"/api/maintenance/events/{ev_id}").status_code == 200
        assert client.delete("/api/maintenance/events/999999").status_code == 404


def test_energy_conversion_and_daily_summary_preservation():
    """Vérifie le facteur conversion_factor (PAC/Fioul), le maintien de batch_id et secondary_override=False."""
    import sqlite3
    from analytics import (
        compute_cumulative_savings,
        compute_secondary_useful_kwh_cost,
        rollup_daily_summary,
        set_manual_secondary_override,
    )

    pac_sec = compute_secondary_useful_kwh_cost(
        {"energy_type": "pac", "subtype": "air_water_35", "tariff_plan": "base", "unit_price_eur": 0.2001},
        t_ext=7.0,
    )
    assert pac_sec["conversion_factor"] > 3.0

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE telemetry (
            timestamp TEXT, epoch INTEGER, status_code INTEGER, power_actual INTEGER,
            temp_fumes REAL, exhaust_rpm INTEGER, depression_pa REAL,
            pellet_step_kg REAL, pellet_daily_kg REAL, useful_power_w REAL,
            weather_temp_ext REAL, weather_wind_kmh REAL, weather_gusts_kmh REAL,
            weather_solar_wm2 REAL, sensor_glitch_mask INTEGER, chrono_week_enable INTEGER,
            chrono_p1_start INTEGER, chrono_p1_stop INTEGER, chrono_p1_days INTEGER,
            chrono_p2_start INTEGER, chrono_p2_stop INTEGER, chrono_p2_days INTEGER,
            chrono_p3_start INTEGER, chrono_p3_stop INTEGER, chrono_p3_days INTEGER,
            chrono_p4_start INTEGER, chrono_p4_stop INTEGER, chrono_p4_days INTEGER
        );
        CREATE TABLE daily_summary (
            date_iso TEXT PRIMARY KEY, kg_imq_raw REAL, kg_calibrated REAL,
            kwh_useful REAL, kwh_elec_est REAL, dju_costic REAL,
            t_ext_min REAL, t_ext_max REAL, t_ext_mean REAL, solar_mj_m2 REAL,
            wind_max_kmh REAL, wind_mean_kmh REAL, active_hours REAL,
            power_hours_json TEXT, ignitions INTEGER, median_ign_sec REAL,
            med_tfumes_json TEXT, med_kaero_json TEXT, sensor_glitches_count INTEGER,
            chrono_sched_h REAL, tempo_color TEXT, secondary_override INTEGER DEFAULT 0, batch_id INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO telemetry (timestamp, epoch, status_code, power_actual, temp_fumes, exhaust_rpm, depression_pa, pellet_step_kg, useful_power_w, weather_temp_ext) "
        "VALUES ('2026-11-20 12:00:00', 1795172400, 0, 0, 25.0, 0, 0.1, 0.0, 0.0, 2.0)"
    )
    conn.execute("INSERT INTO daily_summary (date_iso, kwh_useful, kg_calibrated, batch_id) VALUES ('2026-11-20', 40.0, 10.0, 7)")
    conn.commit()

    sav = compute_cumulative_savings(conn, {"energy_type": "pac", "subtype": "air_water_35", "tariff_plan": "base", "unit_price_eur": 0.2001}, {})
    assert sav["secondary_units_saved_season"] < 15.0

    with temporary_settings({"manual_secondary_overrides": "{}"}):
        set_manual_secondary_override(conn, "2026-11-20", False)
        rollup_daily_summary(conn, today_iso="2026-11-29")
        row = conn.execute("SELECT batch_id, secondary_override FROM daily_summary WHERE date_iso = '2026-11-20'").fetchone()
        assert int(row["batch_id"]) == 7
        assert int(row["secondary_override"]) == 0
    conn.close()
