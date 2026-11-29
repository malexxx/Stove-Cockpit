# -*- coding: utf-8 -*-
"""Suite pytest + hypothesis validant l'ensemble des livrables du Lot 1."""
import ast
from datetime import datetime
import json
import os
import sqlite3
import tempfile
import time
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from hypothesis import given, settings as hyp_settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from clients.mqtt_bridge import MqttBridgeService, build_discovery_payloads
from clients.weather import WeatherService
import database
from database.migrations import _ensure_mode_tables
from database.schema import archive_legacy_sqlite_if_needed
from database.seeder import (
    seed_3zone_imbalance_45d,
    seed_cold_start_5d,
    seed_fouling_storm_80d,
    seed_midseason_cycling_1c,
    seed_secondary_setback_45d,
    seed_winter_180d,
)
from main import app
from src.calibration.nobis_calibration import (
    K_INTRINSIC_MAX,
    K_INTRINSIC_MIN,
    RESERVE_ANCHOR_MIN_IMQ_KG,
    compute_pellet_rate_kg_h,
    compute_useful_power_w,
    update_gravimetric_k_intrinsic,
)
from telemetry.decoder import (
    GLITCH_BIT_AMBIENT,
    GLITCH_BIT_DEPRESSION,
    GLITCH_BIT_DUCT_LEFT,
    GLITCH_BIT_DUCT_RIGHT,
    GLITCH_BIT_FUMES,
    GLITCH_BIT_PROBE_K,
    decode_hardware_buffer,
)
from telemetry.digital_twin import DigitalTwin2R2C, FaultInjector, quantize_temp


@given(
    trim=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False, allow_infinity=False),
    k_int=st.floats(min_value=K_INTRINSIC_MIN, max_value=K_INTRINSIC_MAX, allow_nan=False, allow_infinity=False),
)
@hyp_settings(max_examples=50)
def test_imq_curve_strict_monotonicity_and_off_zero(trim: float, k_int: float):
    """P0 < P1 < ... < P7 < P8 strictement monotone en WORK, et 0 hors combustion."""
    rates = [compute_pellet_rate_kg_h(5, p, trim, k_int) for p in range(9)]
    powers = [compute_useful_power_w(5, p, k_int, trim_pellet_pct=trim) for p in range(9)]
    for i in range(8):
        assert rates[i] < rates[i + 1]
        assert powers[i] < powers[i + 1]
    for off_state in (0, 7, 8, 9):
        assert compute_pellet_rate_kg_h(off_state, 4, trim, k_int) == 0.0
        assert compute_useful_power_w(off_state, 4, k_int, trim_pellet_pct=trim) == 0.0


_GLITCH_SPECS = (
    (GLITCH_BIT_AMBIENT, 103, "temp_ambient"),
    (GLITCH_BIT_FUMES, 2, "temp_fumes"),
    (GLITCH_BIT_PROBE_K, 0, "temp_probe_k"),
    (GLITCH_BIT_DEPRESSION, 37, "depression_pa"),
    (GLITCH_BIT_DUCT_LEFT, 29, "duct_left_temp"),
    (GLITCH_BIT_DUCT_RIGHT, 28, "duct_right_temp"),
)


@given(
    mask_flags=st.integers(min_value=1, max_value=63),
)
@hyp_settings(max_examples=32)
def test_decoder_rejects_sentinel_32768_and_sets_glitch_mask(mask_flags: int):
    """Toute valeur 32768 (0x8000) devient None et lève le bit exact dans sensor_glitch_mask."""
    raw_buf: dict[int, float] = {8: 5.0, 11: 4.0, 103: 20.0, 2: 140.0, 0: 500.0, 37: 30.0, 29: 40.0, 28: 40.0}
    expected_mask = 0
    for bit, offset, _field in _GLITCH_SPECS:
        if mask_flags & bit:
            raw_buf[offset] = 32768.0
            expected_mask |= bit

    with patch("telemetry.decoder._persist_catalog_from_buffer"):
        rec = decode_hardware_buffer(
            raw_buf=raw_buf,
            regs={},
            r_val={"trim_pellet_pct": 0.0},
            prev={},
            settings={},
            weather={"weather_temp_ext": 8.0, "weather_humidity": 65.0, "weather_wind_kmh": 10.0},
            comm_mode="simulation",
            now=datetime(2026, 11, 28, 12, 0, 0),
            now_str="2026-11-28 12:00:00",
            dt_hours=0.0,
        )
    assert rec["sensor_glitch_mask"] == expected_mask
    for bit, _offset, field in _GLITCH_SPECS:
        if expected_mask & bit:
            assert rec[field] is None


def test_readonly_invariants_and_mqtt_discovery_payloads():
    """advisor.py et mqtt_bridge.py sont 100 % lecture seule et Discovery HA est valide."""
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("routers/advisor.py", "clients/mqtt_bridge.py"):
        with open(os.path.join(backend_dir, rel), encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        imported = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module]
        assert all("commands" not in mod for mod in imported), f"{rel} ne doit jamais importer commands"
        code_strings = [
            node.value
            for parent in ast.walk(tree)
            if not isinstance(parent, ast.Expr)
            for node in ast.iter_child_nodes(parent)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        assert all("command_topic" not in val for val in code_strings)

    configs = build_discovery_payloads("stove_cockpit")
    assert len(configs) >= 18
    unique_ids = set()
    for topic, cfg in configs.items():
        assert topic.startswith("homeassistant/sensor/stove_cockpit/")
        assert topic.endswith("/config")
        assert cfg["unique_id"] not in unique_ids
        unique_ids.add(cfg["unique_id"])
        assert cfg["availability_topic"] == "stove_cockpit/status"
        assert cfg["expire_after"] in (300, 90000)
        assert "command_topic" not in cfg
        json.dumps(cfg)

    for diag_id in ("k_intrinsic", "k_aero", "rul_days", "tau_slow_h", "h_eff_w_k", "sensor_glitches_24h"):
        cfg = configs[f"homeassistant/sensor/stove_cockpit/{diag_id}/config"]
        assert cfg.get("entity_category") == "diagnostic"


class GravimetricLoopStateMachine(RuleBasedStateMachine):
    """Machine à états Hypothesis vérifiant la boucle gravimétrique réserve 12 %."""

    def __init__(self):
        super().__init__()
        self.k_intrinsic = 1.0
        self.anchor_active = False
        self.bags_added_kg = 0.0
        self.imq_trim_kg = 0.0
        self.batch_changed = False

    @initialize()
    def init_anchor(self):
        self.k_intrinsic = 1.0
        self.anchor_active = True
        self.bags_added_kg = 0.0
        self.imq_trim_kg = 0.0
        self.batch_changed = False

    @rule(bags=st.floats(min_value=5.0, max_value=30.0, allow_nan=False, allow_infinity=False))
    def refill(self, bags: float):
        self.bags_added_kg += bags

    @rule(imq_burn=st.floats(min_value=2.0, max_value=20.0, allow_nan=False, allow_infinity=False))
    def burn(self, imq_burn: float):
        self.imq_trim_kg += imq_burn

    @rule()
    def change_batch(self):
        self.batch_changed = True

    @rule()
    def reserve_12_anchor(self):
        new_k, k_obs, updated = update_gravimetric_k_intrinsic(
            self.bags_added_kg,
            self.imq_trim_kg,
            self.k_intrinsic,
            batch_changed=self.batch_changed,
        )
        if self.imq_trim_kg >= RESERVE_ANCHOR_MIN_IMQ_KG and self.bags_added_kg > 0.0:
            assert updated is True
            assert k_obs is not None
            assert K_INTRINSIC_MIN <= k_obs <= K_INTRINSIC_MAX
            self.k_intrinsic = new_k
            self.bags_added_kg = 0.0
            self.imq_trim_kg = 0.0
            self.batch_changed = False
        else:
            assert updated is False
            assert k_obs is None
            assert new_k == round(self.k_intrinsic, 4)

    @invariant()
    def k_is_strictly_bounded(self):
        assert K_INTRINSIC_MIN <= self.k_intrinsic <= K_INTRINSIC_MAX


TestGravimetricLoopStateMachine = GravimetricLoopStateMachine.TestCase
TestGravimetricLoopStateMachine.settings = hyp_settings(max_examples=25, stateful_step_count=15)


def test_legacy_full_archive_including_system_db_and_auto_vacuum_incremental():
    """Vérifie l'archivage complet (.v091.bak y compris system.db) et l'initialisation WAL neuve."""
    with tempfile.TemporaryDirectory() as tmpdir:
        sys_db = os.path.join(tmpdir, "nobis_a10_system.db")
        mode_dbs = {
            "simulation": os.path.join(tmpdir, "nobis_a10_simulation.db"),
            "agua_cloud": os.path.join(tmpdir, "nobis_a10_agua_cloud.db"),
            "local_gateway": os.path.join(tmpdir, "nobis_a10_local_gateway.db"),
        }

        # Simule une base système et une base mode héritées v0.0.91 (auto_vacuum=0, anciennes tables)
        c_sys = sqlite3.connect(sys_db)
        c_sys.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        c_sys.execute("INSERT INTO settings VALUES ('agua_email', 'legacy@test.fr')")
        c_sys.commit()
        c_sys.close()

        c_mod = sqlite3.connect(mode_dbs["agua_cloud"])
        c_mod.execute(
            "CREATE TABLE telemetry (id INTEGER PRIMARY KEY, epoch INTEGER, temp_board_ntc REAL, raw_buffer_json TEXT)"
        )
        c_mod.execute("INSERT INTO telemetry VALUES (1, 1700000000, NULL, '{\"8\":5}')")
        c_mod.commit()
        c_mod.close()

        with (
            patch.object(database, "DATA_DIR", tmpdir),
            patch.object(database, "SYSTEM_DB_PATH", sys_db),
            patch.object(database, "MODE_DB_PATHS", mode_dbs),
        ):
            database.reset_secret_key_cache()
            database.reset_db_caches()
            database.init_all_databases()

            assert os.path.isfile(f"{sys_db}.v091.bak")
            assert os.path.isfile(f"{mode_dbs['agua_cloud']}.v091.bak")

            # Deuxième appel : aucune ré-archivage intempestif
            assert archive_legacy_sqlite_if_needed(sys_db, is_system=True) is False
            assert archive_legacy_sqlite_if_needed(mode_dbs["agua_cloud"], is_system=False) is False

            # Vérifier PRAGMA auto_vacuum == 2 (INCREMENTAL) et présence des 11 tables + défauts
            sc = database.get_sys_db()
            try:
                assert sc.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                hp = dict(sc.execute("SELECT * FROM house_profile WHERE id = 1").fetchone())
                assert hp["solar_azimuth_deg"] == 0
                assert hp["solar_tilt_deg"] == 90
                assert hp["sweeps_per_year_required"] == 1
                assert hp["temp_sensor_mode"] == "round"
                sec = dict(sc.execute("SELECT * FROM secondary_heating_profile WHERE id = 1").fetchone())
                assert sec["energy_type"] == "gas"
                assert sec["subtype"] == "condensing_92_pcs"
                assert abs(sec["unit_price_eur"] - 0.1690) < 1e-6
                # Pas de reprise des lignes héritées
                em = sc.execute("SELECT value FROM settings WHERE key='agua_email'").fetchone()["value"]
                assert em == ""
            finally:
                sc.close()

            mc = database.get_db("agua_cloud")
            try:
                assert mc.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                assert mc.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0] == 0
                tables = {r[0] for r in mc.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for tbl in (
                    "telemetry",
                    "telemetry_15m",
                    "daily_summary",
                    "thermal_model",
                    "health_baselines",
                    "pellet_refills",
                    "maintenance_events",
                    "advice_events",
                ):
                    assert tbl in tables
            finally:
                mc.close()


def test_three_tier_sqlite_retention_preserves_30d_to_730d_and_15m():
    """Rétention 3 étages : raw_buffer_json NULL à 30j sans masquer les courbes, purge 730j, 15m 5 ans."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "ret_test.db")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        _ensure_mode_tables(conn)
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2

        now_ep = int(time.time())
        ep_10d = now_ep - 10 * 86400
        ep_45d = now_ep - 45 * 86400
        ep_800d = now_ep - 800 * 86400
        ep_2000d = now_ep - 2000 * 86400

        for ep in (ep_800d, ep_45d, ep_10d):
            conn.execute(
                """
                INSERT INTO telemetry (timestamp, epoch, comm_mode, status_code, temp_ambient, useful_power_w, raw_buffer_json)
                VALUES (?, ?, 'agua_cloud', 5, 20.0, 5700.0, '{"8": 5}')
                """,
                (datetime.fromtimestamp(ep).strftime("%Y-%m-%d %H:%M:%S"), ep),
            )
        conn.execute(
            "INSERT INTO telemetry_15m (bucket_utc, t_amb_med, sample_count) VALUES (?, 19.0, 5)",
            ((ep_2000d // 900) * 900,),
        )
        conn.execute(
            "INSERT INTO daily_summary (date_iso, kg_calibrated) VALUES ('2020-01-01', 12.5)"
        )
        conn.commit()
        conn.close()

        def _open_conn(_mode=None):
            c = sqlite3.connect(db_path)
            c.row_factory = sqlite3.Row
            return c

        with (
            patch("database.connection.get_db", side_effect=_open_conn),
            patch("database.connection.get_active_mode", return_value="agua_cloud"),
        ):
            database.prune_database_retention("agua_cloud", now_epoch=now_ep)

        chk = _open_conn()
        try:
            rows = chk.execute("SELECT epoch, raw_buffer_json FROM telemetry ORDER BY epoch ASC").fetchall()
            assert [r["epoch"] for r in rows] == [ep_45d, ep_10d]
            assert rows[0]["raw_buffer_json"] is None
            assert rows[1]["raw_buffer_json"] == '{"8": 5}'

            # Les points blanchis entre 30j et 730j restent visibles sur range_key='2Y'
            series = database.query_dashboard_series_range(chk, "agua_cloud", range_key="2Y")
            assert len(series) == 2

            # telemetry_15m > 5 ans purgé, < 5 ans conservé, daily_summary illimité
            b_rows = chk.execute("SELECT bucket_utc FROM telemetry_15m").fetchall()
            assert all(r["bucket_utc"] >= now_ep - 1825 * 86400 for r in b_rows)
            assert chk.execute("SELECT COUNT(*) FROM daily_summary").fetchone()[0] == 1
        finally:
            chk.close()


def test_profile_and_advisor_endpoints_and_eeprom_sobriety():
    """Teste les nouveaux routeurs REST, le compteur EEPROM /api/health et le read-before-write."""
    database.init_all_databases()
    sconn = database.get_sys_db()
    orig_mode = sconn.execute("SELECT value FROM settings WHERE key='comm_mode'").fetchone()["value"]
    sconn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('comm_mode', 'simulation')")
    sconn.commit()
    sconn.close()

    client = TestClient(app, raise_server_exceptions=False)
    try:
        r_hp = client.get("/api/settings/house-profile")
        assert r_hp.status_code == 200
        assert r_hp.json()["house_profile"]["temp_sensor_mode"] == "round"

        r_hp_put = client.put("/api/settings/house-profile", json={"solar_azimuth_deg": 15, "tempo_enabled": 1})
        assert r_hp_put.status_code == 200
        assert r_hp_put.json()["house_profile"]["solar_azimuth_deg"] == 15

        r_sec = client.put(
            "/api/settings/secondary-heating",
            json={"energy_type": "pac", "unit_price_eur": 0.21, "setback_temp_c": 16.5},
        )
        assert r_sec.status_code == 200
        assert r_sec.json()["secondary_heating"]["energy_type"] == "pac"

        r_notif = client.put(
            "/api/settings/notifications",
            json={"preferences": [{"category": "advice_chrono", "push_enabled": True, "ui_feed_enabled": True, "cooldown_hours": 48}]},
        )
        assert r_notif.status_code == 200

        # Restore profile defaults
        client.put("/api/settings/house-profile", json={"solar_azimuth_deg": 0, "tempo_enabled": 0})
        client.put(
            "/api/settings/secondary-heating",
            json={"energy_type": "gas", "subtype": "condensing_92_pcs", "unit_price_eur": 0.1690, "setback_temp_c": 17.0},
        )

        assert client.get("/api/advisor/cards").status_code == 200
        assert client.post("/api/advisor/cards/lot1_calibration_anchor/action", json={"status": "applied"}).status_code == 200
        assert client.get("/api/advisor/chrono-audit").status_code == 200
        assert client.post("/api/advisor/what-if", json={"mode": "chrono", "setpoint_delta_c": -1.0}).status_code == 200
        r_zones = client.get("/api/advisor/zones")
        assert r_zones.status_code == 200
        assert len(r_zones.json()["menu_guides"]) == 4

        # Sobriété EEPROM : deux écritures identiques -> seconde ignorée (SKIPPED_IDENTICAL)
        client.post("/api/command", json={"reg_key": "temp_amb_setpoint", "value": 21.5, "offset": 33122})
        r_dup = client.post("/api/command", json={"reg_key": "temp_amb_setpoint", "value": 21.5, "offset": 33122})
        assert r_dup.status_code == 200
        assert r_dup.json()["skipped_unchanged"] == 1

        r_h = client.get("/api/health")
        assert r_h.status_code == 200
        assert "eeprom_writes_today" in r_h.json()
        assert isinstance(r_h.json()["eeprom_writes_today"], int)
    finally:
        sconn = database.get_sys_db()
        sconn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('comm_mode', ?)", (orig_mode,))
        sconn.commit()
        sconn.close()


def test_weather_open_meteo_contract_and_mqtt_v2_callbacks():
    """Vérifie le contrat Open-Meteo (azimuth/tilt/unixtime) et les callbacks paho-mqtt v2."""
    ws = WeatherService()
    params = ws.build_forecast_params(48.8566, 2.3522, tilt_deg=90, azimuth_deg=0)
    assert params["past_days"] == 2
    assert params["forecast_days"] == 7
    assert params["timeformat"] == "unixtime"
    assert params["tilt"] == 90
    assert params["azimuth"] == 0
    assert "global_tilted_irradiance" in params["hourly"]
    assert "wind_gusts_10m_max" in params["daily"]

    fake_client = MagicMock()
    with patch("clients.mqtt_bridge.mqtt.Client", return_value=fake_client) as mock_cls:
        svc = MqttBridgeService()
        with patch.object(svc, "_resolve_config", return_value=("192.168.1.50", 1883, "", "", "stove_cockpit")):
            assert svc.start() is True
            mock_cls.assert_called_once()
            fake_client.will_set.assert_called_once_with("stove_cockpit/status", "offline", qos=1, retain=True)
            svc._on_connect(fake_client, None, None, 0, None)
            svc.publish_realtime_state({"temp_ambient": 20.0})
            # Les états publiés doivent avoir retain=False
            state_calls = [c for c in fake_client.publish.call_args_list if c.args[0] == "stove_cockpit/state"]
            assert len(state_calls) == 1
            assert state_calls[0].kwargs.get("retain") is False
            svc.stop()


def test_digital_twin_and_six_deterministic_seeds():
    """Vérifie le jumeau 2R2C 3 zones à 1 °C et le déterminisme des 6 seeds."""
    assert quantize_temp(20.4, "round") == 20.0
    assert quantize_temp(20.6, "round") == 21.0
    twin = DigitalTwin2R2C(sensor_mode="round", hopper_kg=4.5)
    out = twin.step(
        status_code=5,
        power_actual=4,
        t_ext=2.0,
        wind_kmh=15.0,
        v_sx=5,
        v_dx=3,
        dt_s=900.0,
        faults=FaultInjector(inject_sentinel_32768=False),
    )
    assert out["popup_pellet_empty"] == 1
    assert out["temp_ambient"] == round(out["temp_ambient"])

    assert seed_winter_180d(42)[0] == seed_winter_180d(42)[0]
    assert len(seed_winter_180d(42)) == 180 * 96
    assert len(seed_fouling_storm_80d(43)) == 80 * 96
    assert len(seed_3zone_imbalance_45d(44)) == 45 * 96
    assert len(seed_cold_start_5d(45)) == 5 * 96
    assert len(seed_midseason_cycling_1c(46)) == 30 * 96
    assert len(seed_secondary_setback_45d(47)) == 45 * 96
