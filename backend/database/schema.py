"""Schémas SQLite WAL (11 tables Lot 1 + tables opérationnelles), PRAGMA auto_vacuum et archivage legacy."""
import logging
import os
import sqlite3
import time

from config import TELEMETRY_COLUMNS

logger = logging.getLogger("nobis.schema")

DEFAULT_NOTIFICATION_PREFERENCES: tuple[tuple[str, int, int, int], ...] = (
    ("tempo_red_eve", 1, 1, 24),
    ("predictive_warning", 1, 1, 24),
    ("stock_critical", 1, 1, 24),
    ("legal_deadline_30d", 1, 1, 72),
    ("advice_weather_mode", 0, 1, 24),
    ("advice_chrono", 0, 1, 72),
    ("advice_comfort_acoustic", 0, 1, 24),
    ("open_window_hint", 0, 1, 4),
)


def _sqlite_tables_and_auto_vacuum(db_path: str) -> tuple[set[str], int, set[str]] | None:
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
    except sqlite3.Error as exc:
        logger.debug("Inspection SQLite impossible sur %s : %s", db_path, exc)
        return None
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not tables:
            return (tables, 2, set())
        av_row = conn.execute("PRAGMA auto_vacuum").fetchone()
        auto_vac = int(av_row[0]) if av_row else 0
        tel_cols: set[str] = set()
        if "telemetry" in tables:
            tel_cols = {row[1] for row in conn.execute("PRAGMA table_info(telemetry)").fetchall()}
        return (tables, auto_vac, tel_cols)
    except sqlite3.Error as exc:
        logger.debug("Lecture schéma impossible sur %s : %s", db_path, exc)
        return None
    finally:
        conn.close()


def _is_legacy_sqlite(db_path: str, *, is_system: bool) -> bool:
    if not os.path.isfile(db_path) or os.path.getsize(db_path) == 0:
        return False
    info = _sqlite_tables_and_auto_vacuum(db_path)
    if info is None:
        return False
    tables, auto_vac, tel_cols = info
    if not tables:
        return False
    if is_system:
        return "house_profile" not in tables and auto_vac != 2
    if "telemetry_15m" not in tables:
        return True
    return "temp_board_ntc" in tel_cols


def _checkpoint_before_archive(db_path: str) -> None:
    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Checkpoint WAL ignoré avant archivage de %s : %s", db_path, exc)


def archive_legacy_sqlite_if_needed(db_path: str, *, is_system: bool) -> bool:
    """Archive une base pré-Lot 1 vers `<db>.v091.bak` pour repartir sur un schéma WAL sain."""
    if not _is_legacy_sqlite(db_path, is_system=is_system):
        return False
    _checkpoint_before_archive(db_path)
    bak_path = f"{db_path}.v091.bak"
    if not os.path.exists(bak_path):
        os.replace(db_path, bak_path)
    else:
        os.remove(db_path)
    for sidecar in (f"{db_path}-wal", f"{db_path}-shm"):
        if os.path.isfile(sidecar):
            try:
                os.remove(sidecar)
            except OSError as exc:
                logger.debug("Suppression sidecar WAL %s ignorée : %s", sidecar, exc)
    logger.info("Base héritée archivée vers %s (reprise à neuf Lot 1).", bak_path)
    return True


def apply_fresh_db_pragmas(conn: sqlite3.Connection) -> None:
    """Applique PRAGMA auto_vacuum=INCREMENTAL avant tout CREATE TABLE puis active WAL."""
    has_tables = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
    ).fetchone()[0]
    if int(has_tables) == 0:
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")


def ensure_system_tables(conn: sqlite3.Connection) -> None:
    """Crée les tables globales système (settings, profils logement/appoint, préférences notif)."""
    now_ts = int(time.time())
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS house_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            solar_azimuth_deg INTEGER DEFAULT 0,
            solar_tilt_deg INTEGER DEFAULT 90,
            sweeps_per_year_required INTEGER DEFAULT 1,
            sweep_tonnage_warn_kg REAL DEFAULT 2200.0,
            temp_sensor_mode TEXT DEFAULT 'round',
            temp_quant_offset_c REAL DEFAULT 0.0,
            hopper_capacity_kg REAL DEFAULT 35.0,
            has_reserve_sensor INTEGER DEFAULT 1,
            tempo_enabled INTEGER DEFAULT 0,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS secondary_heating_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            energy_type TEXT DEFAULT 'gas',
            subtype TEXT DEFAULT 'condensing_92_pcs',
            tariff_plan TEXT DEFAULT 'cre_prvg',
            unit_price_eur REAL DEFAULT 0.1690,
            efficiency_or_cop_json TEXT DEFAULT '{"eff_pcs": 0.92}',
            coverage_scope TEXT DEFAULT 'shared',
            setback_temp_c REAL DEFAULT 17.0,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_preferences (
            category TEXT PRIMARY KEY,
            push_enabled INTEGER NOT NULL,
            ui_feed_enabled INTEGER NOT NULL DEFAULT 1,
            cooldown_hours INTEGER NOT NULL DEFAULT 24
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO house_profile (id, updated_at) VALUES (1, ?)",
        (now_ts,),
    )
    conn.execute(
        "INSERT OR IGNORE INTO secondary_heating_profile (id, updated_at) VALUES (1, ?)",
        (now_ts,),
    )
    for cat, push_en, ui_en, cooldown_h in DEFAULT_NOTIFICATION_PREFERENCES:
        conn.execute(
            """
            INSERT OR IGNORE INTO notification_preferences
            (category, push_enabled, ui_feed_enabled, cooldown_hours)
            VALUES (?, ?, ?, ?)
            """,
            (cat, push_en, ui_en, cooldown_h),
        )
    conn.commit()


def _ensure_telemetry_and_aggregates(cur: sqlite3.Cursor) -> None:
    cols_sql = ", ".join(f"{k} {v}" for k, v in TELEMETRY_COLUMNS.items())
    cur.execute(f"CREATE TABLE IF NOT EXISTS telemetry ({cols_sql})")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_epoch ON telemetry(epoch)")

    cur.execute("PRAGMA table_info(telemetry)")
    existing_cols = {row[1] for row in cur.fetchall()}
    for col_name, col_def in TELEMETRY_COLUMNS.items():
        if col_name not in existing_cols:
            cur.execute(f"ALTER TABLE telemetry ADD COLUMN {col_name} {col_def}")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS telemetry_15m (
            bucket_utc INTEGER PRIMARY KEY,
            t_amb_med REAL,
            t_sx_med REAL,
            t_dx_med REAL,
            t_ext_mean REAL,
            wind_mean REAL,
            solar_mean REAL,
            solar_tilted_mean REAL,
            p_comb_mean REAL,
            v_sx_mean REAL,
            v_dx_mean REAL,
            status_mode INTEGER,
            t_fumes_med REAL,
            t_probe_k_med REAL,
            sample_count INTEGER
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_summary (
            date_iso TEXT PRIMARY KEY,
            kg_imq_raw REAL,
            kg_calibrated REAL,
            kwh_useful REAL,
            kwh_elec_est REAL,
            dju_costic REAL,
            t_ext_min REAL,
            t_ext_max REAL,
            t_ext_mean REAL,
            solar_mj_m2 REAL,
            wind_max_kmh REAL,
            wind_mean_kmh REAL,
            active_hours REAL,
            power_hours_json TEXT,
            ignitions INTEGER,
            median_ign_sec REAL,
            med_tfumes_json TEXT,
            med_kaero_json TEXT,
            sensor_glitches_count INTEGER DEFAULT 0,
            chrono_sched_h REAL,
            tempo_color TEXT,
            secondary_override INTEGER DEFAULT 0,
            batch_id INTEGER
        )
        """
    )


def _ensure_analytics_and_business_tables(cur: sqlite3.Cursor) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS thermal_model (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_type TEXT NOT NULL,
            params_json TEXT NOT NULL,
            param_se_json TEXT,
            tau_fast_h REAL,
            tau_slow_h REAL,
            h_eff_w_k REAL,
            h_wind REAL,
            a_eff_m2 REAL,
            rmse_c REAL,
            sample_days INTEGER,
            sensor_resolution_c REAL DEFAULT 1.0,
            temp_quant_offset_c REAL DEFAULT 0.0,
            updated_at INTEGER NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS health_baselines (
            metric_name TEXT NOT NULL,
            power_level INTEGER NOT NULL,
            baseline_median REAL,
            mad_sigma REAL,
            wind_quad_coeff REAL,
            ewma_z REAL DEFAULT 0.0,
            cusum_s REAL DEFAULT 0.0,
            consec_exceed INTEGER DEFAULT 0,
            alert_state TEXT DEFAULT 'OK',
            last_rul_days REAL,
            baseline_date TEXT,
            maintenance_id INTEGER,
            PRIMARY KEY (metric_name, power_level)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS pellet_refills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc INTEGER NOT NULL,
            kg_added REAL NOT NULL,
            bags_count REAL NOT NULL,
            bag_price_eur REAL,
            batch_id INTEGER,
            is_reserve_anchor INTEGER DEFAULT 0,
            cum_imq_since_anchor REAL,
            computed_k_obs REAL,
            notes TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS maintenance_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc INTEGER NOT NULL,
            appliance_scope TEXT NOT NULL,
            event_type TEXT NOT NULL,
            cat_hours REAL,
            kg_burned_since_prev REAL,
            pro_name TEXT,
            certificate_ref TEXT,
            resets_baseline INTEGER DEFAULT 0,
            notes TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS advice_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc INTEGER NOT NULL,
            card_id TEXT NOT NULL,
            category TEXT NOT NULL,
            status TEXT NOT NULL,
            dismiss_until_utc INTEGER,
            baseline_kg_per_dju REAL,
            eval_14d_kg_per_dju REAL,
            notes TEXT
        )
        """
    )


def _ensure_operational_tables(cur: sqlite3.Cursor) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS registers_catalog (
            reg_key TEXT PRIMARY KEY,
            offset INTEGER NOT NULL,
            mem_type TEXT NOT NULL,
            label TEXT NOT NULL,
            unit TEXT,
            min_val REAL,
            max_val REAL,
            step REAL,
            current_val REAL,
            default_val REAL,
            category TEXT,
            updated_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS command_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            reg_key TEXT NOT NULL,
            offset INTEGER NOT NULL,
            label TEXT NOT NULL,
            old_value REAL,
            new_value REAL,
            comm_mode TEXT NOT NULL,
            status TEXT NOT NULL,
            details TEXT
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON command_audit(timestamp DESC)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            severity TEXT NOT NULL,
            source TEXT NOT NULL,
            message TEXT NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_logs_severity_id ON app_logs(severity, id DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_logs_id ON app_logs(id DESC)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS registers_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            name TEXT NOT NULL,
            comm_mode TEXT NOT NULL,
            registers_json TEXT NOT NULL,
            raw_buffer_json TEXT NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_id ON registers_snapshots(id DESC)")


def ensure_mode_schema_tables(conn: sqlite3.Connection) -> None:
    """Initialise les PRAGMA et l'ensemble des tables d'une base de mode."""
    apply_fresh_db_pragmas(conn)
    cur = conn.cursor()
    _ensure_telemetry_and_aggregates(cur)
    _ensure_analytics_and_business_tables(cur)
    _ensure_operational_tables(cur)
    conn.commit()
