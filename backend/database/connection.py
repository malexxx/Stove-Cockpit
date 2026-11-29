"""Connexions SQLite multi-bases, cache settings, agrégation 15m, rétention 3 étages et requêtes télémétrie."""
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
import os
import sqlite3
import statistics
import threading
import time
from typing import Any

from config import DOCKER_VERSION
from database.schema import (
    apply_fresh_db_pragmas,
    archive_legacy_sqlite_if_needed,
    ensure_system_tables,
)
from database.secrets import decrypt_setting_value

TELEMETRY_RANGE_DURATIONS: dict[str, int] = {
    "3h": 3 * 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7j": 7 * 86400,
    "30j": 30 * 86400,
    "3M": 90 * 86400,
    "1Y": 365 * 86400,
    "2Y": 730 * 86400,
}

# Colonnes projetées pour les courbes et rubans du dashboard (exclut raw_buffer_json)
DASHBOARD_SERIES_COLUMNS: tuple[str, ...] = (
    "epoch",
    "timestamp",
    "comm_mode",
    "status_code",
    "status_label",
    "temp_ambient",
    "temp_amb_setpoint",
    "weather_temp_ext",
    "duct_left_temp",
    "duct_left_setpoint",
    "duct_right_temp",
    "duct_right_setpoint",
    "temp_fumes",
    "temp_probe_k",
    "power_actual",
    "power_level",
    "depression_pa",
    "flame_delta_avg",
    "exhaust_rpm",
    "fan_front_speed",
    "duct_left_speed",
    "duct_right_speed",
    "trim_pellet_pct",
    "trim_exhaust_pct",
    "pellet_hopper_pct",
    "pellet_rate_kgh",
    "useful_power_w",
    "sensor_glitch_mask",
    "glow_plug_on",
    "fun_auto_set",
    "standby_enabled",
    "fun_pwf_set",
    "set_silece_set",
    "popup_door_open",
    "popup_pa_fault",
    "popup_tck_fault",
    "popup_tcj_fault",
    "blackout_popup",
    "thermostat_main",
    "thermostat_sx",
    "thermostat_dx",
    "popup_pellet_open",
    "popup_pellet_empty",
)
_DASHBOARD_SERIES_SELECT_SQL = (
    ", ".join(DASHBOARD_SERIES_COLUMNS)
    + ", CASE WHEN raw_buffer_json IS NULL OR raw_buffer_json = '{}' THEN 0 ELSE 1 END AS has_raw_buffer"
)

_secured_sys_db_paths: set[str] = set()
_wal_initialized_paths: set[str] = set()
_settings_cache_lock = threading.RLock()
_settings_cache: dict[str, Any] = {"sig": None, "data": None}


def invalidate_settings_cache() -> None:
    """Invalide le cache mémoire des paramètres système (appelé automatiquement au commit SQLite)."""
    with _settings_cache_lock:
        _settings_cache["sig"] = None
        _settings_cache["data"] = None


def reset_db_caches() -> None:
    """Réinitialise les caches mémoire SQLite (settings, état WAL et chmod) après une restauration."""
    invalidate_settings_cache()
    _wal_initialized_paths.clear()
    _secured_sys_db_paths.clear()


def _file_stat_sig(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _system_db_signature(db_path: str) -> tuple[Any, ...]:
    return (
        db_path,
        _file_stat_sig(db_path),
        _file_stat_sig(f"{db_path}-wal"),
        os.environ.get("NOBIS_SECRET_KEY", ""),
    )


class _SystemDbConnection(sqlite3.Connection):
    """Connexion SQLite système invalidant automatiquement le cache settings à chaque commit."""

    def commit(self) -> None:
        """Valide la transaction et purge le cache mémoire des paramètres système."""
        super().commit()
        invalidate_settings_cache()


def get_sys_db() -> sqlite3.Connection:
    """Ouvre une connexion SQLite vers la base système globale (auto_vacuum INCREMENTAL, WAL, permissions 0600)."""
    import database as _db_pkg

    db_path = _db_pkg.SYSTEM_DB_PATH
    needs_init = db_path not in _wal_initialized_paths or not os.path.isfile(db_path)
    if needs_init:
        archive_legacy_sqlite_if_needed(db_path, is_system=True)
    conn = sqlite3.connect(
        db_path,
        timeout=30.0,
        check_same_thread=False,
        factory=_SystemDbConnection,
    )
    conn.row_factory = sqlite3.Row
    if needs_init:
        apply_fresh_db_pragmas(conn)
        ensure_system_tables(conn)
        _wal_initialized_paths.add(db_path)
    else:
        conn.execute("PRAGMA synchronous=NORMAL;")
    if db_path not in _secured_sys_db_paths and os.name != "nt":
        try:
            os.chmod(db_path, 0o600)
            _secured_sys_db_paths.add(db_path)
        except OSError:
            pass
    return conn


@contextmanager
def sys_db_session() -> Iterator[sqlite3.Connection]:
    """Gestionnaire de contexte pour la base système avec commit/rollback automatique."""
    conn = get_sys_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_settings_dict() -> dict[str, str]:
    """Charge l'intégralité des paramètres système (cache mémoire invalidé sur commit et mtime WAL)."""
    import database as _db_pkg

    db_path = _db_pkg.SYSTEM_DB_PATH
    sig = _system_db_signature(db_path)
    with _settings_cache_lock:
        if _settings_cache["data"] is not None and _settings_cache["sig"] == sig:
            return dict(_settings_cache["data"])

    conn = get_sys_db()
    try:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        data = {r["key"]: decrypt_setting_value(r["key"], r["value"]) for r in rows}
    finally:
        conn.close()

    sig_after = _system_db_signature(db_path)
    with _settings_cache_lock:
        _settings_cache["sig"] = sig_after
        _settings_cache["data"] = data
    return dict(data)


def get_public_settings_dict() -> dict[str, str]:
    """Retourne les paramètres système en masquant les données sensibles (mots de passe, jeton API)."""
    s = get_settings_dict()
    for secret_key in ("agua_password", "container_api_token", "mqtt_password"):
        if secret_key in s:
            s[secret_key] = "********" if s[secret_key] else ""
    s["docker_version"] = DOCKER_VERSION
    return s


def get_active_mode() -> str:
    """Détermine le mode de communication actif ('agua_cloud', 'local_gateway' ou 'simulation')."""
    import database as _db_pkg

    try:
        s = get_settings_dict()
        m = s.get("comm_mode", "simulation")
        return m if m in _db_pkg.MODE_DB_PATHS else "simulation"
    except Exception:
        return "simulation"


def get_db(mode: str | None = None) -> sqlite3.Connection:
    """Ouvre une connexion SQLite vers la base de données du mode de communication ciblé."""
    import database as _db_pkg

    if not _db_pkg._DB_INITIALIZED:
        _db_pkg.init_all_databases()
    target_mode = mode if (mode and mode in _db_pkg.MODE_DB_PATHS) else get_active_mode()
    db_file = _db_pkg.MODE_DB_PATHS.get(target_mode, _db_pkg.MODE_DB_PATHS["simulation"])
    needs_wal = db_file not in _wal_initialized_paths or not os.path.isfile(db_file)
    conn = sqlite3.connect(db_file, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if needs_wal:
        apply_fresh_db_pragmas(conn)
        _wal_initialized_paths.add(db_file)
    else:
        conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


@contextmanager
def db_session(mode: str | None = None) -> Iterator[sqlite3.Connection]:
    """Gestionnaire de contexte pour la base du mode actif avec commit/rollback automatique."""
    conn = get_db(mode)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def read_registers_from_conn(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Lit le catalogue des registres depuis une connexion SQLite déjà ouverte."""
    rows = conn.execute("SELECT * FROM registers_catalog").fetchall()
    return {r["reg_key"]: dict(r) for r in rows}


def get_registers_dict(mode: str | None = None) -> dict[str, dict[str, Any]]:
    """Retourne l'intégralité du catalogue des registres indexé par reg_key."""
    conn = get_db(mode)
    try:
        return read_registers_from_conn(conn)
    finally:
        conn.close()


def get_latest_telemetry(mode: str | None = None) -> dict[str, Any]:
    """Retourne le dernier enregistrement de télémétrie sous forme de dictionnaire (ou {} si vide)."""
    conn = get_db(mode)
    try:
        row = conn.execute("SELECT * FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def query_telemetry_range(
    conn: sqlite3.Connection,
    mode: str,
    range_key: str = "24h",
    order: str = "ASC",
) -> list[sqlite3.Row]:
    """Interroge les séries complètes de télémétrie (conserve les lignes blanchies raw_buffer_json IS NULL > 30j)."""
    now_epoch = int(time.time())
    min_epoch = now_epoch - TELEMETRY_RANGE_DURATIONS.get(range_key, 86400)
    order_sql = "DESC" if str(order).upper() == "DESC" else "ASC"
    if mode == "agua_cloud":
        return conn.execute(
            f"""
            SELECT * FROM telemetry
            WHERE epoch >= ?
              AND (status_code = -1 OR raw_buffer_json IS NULL OR raw_buffer_json != '{{}}')
            ORDER BY epoch {order_sql}
            """,
            (min_epoch,),
        ).fetchall()
    return conn.execute(
        f"SELECT * FROM telemetry WHERE epoch >= ? ORDER BY epoch {order_sql}",
        (min_epoch,),
    ).fetchall()


def query_dashboard_series_range(
    conn: sqlite3.Connection,
    mode: str,
    range_key: str = "24h",
    order: str = "ASC",
) -> list[sqlite3.Row]:
    """Projette uniquement les colonnes graphiques/rubans du dashboard (conserve les lignes blanchies > 30j)."""
    now_epoch = int(time.time())
    min_epoch = now_epoch - TELEMETRY_RANGE_DURATIONS.get(range_key, 86400)
    order_sql = "DESC" if str(order).upper() == "DESC" else "ASC"
    if mode == "agua_cloud":
        return conn.execute(
            f"""
            SELECT {_DASHBOARD_SERIES_SELECT_SQL} FROM telemetry
            WHERE epoch >= ?
              AND (status_code = -1 OR raw_buffer_json IS NULL OR raw_buffer_json != '{{}}')
            ORDER BY epoch {order_sql}
            """,
            (min_epoch,),
        ).fetchall()
    return conn.execute(
        f"SELECT {_DASHBOARD_SERIES_SELECT_SQL} FROM telemetry WHERE epoch >= ? ORDER BY epoch {order_sql}",
        (min_epoch,),
    ).fetchall()


def _num_vals(rows: list[sqlite3.Row], key: str) -> list[float]:
    return [float(r[key]) for r in rows if r[key] is not None]


def _med_or_none(vals: list[float]) -> float | None:
    return round(float(statistics.median(vals)), 3) if vals else None


def _mean_or_none(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 3) if vals else None


def _aggregate_15m_bucket(bucket_utc: int, rows: list[sqlite3.Row]) -> tuple[Any, ...]:
    statuses = [int(r["status_code"]) for r in rows if r["status_code"] is not None]
    status_mode = Counter(statuses).most_common(1)[0][0] if statuses else 0
    return (
        bucket_utc,
        _med_or_none(_num_vals(rows, "temp_ambient")),
        _med_or_none(_num_vals(rows, "duct_left_temp")),
        _med_or_none(_num_vals(rows, "duct_right_temp")),
        _mean_or_none(_num_vals(rows, "weather_temp_ext")),
        _mean_or_none(_num_vals(rows, "weather_wind_kmh")),
        _mean_or_none(_num_vals(rows, "weather_solar_wm2")),
        _mean_or_none(_num_vals(rows, "weather_solar_tilted_wm2")),
        _mean_or_none(_num_vals(rows, "useful_power_w")),
        _mean_or_none(_num_vals(rows, "duct_left_actual")),
        _mean_or_none(_num_vals(rows, "duct_right_actual")),
        status_mode,
        _med_or_none(_num_vals(rows, "temp_fumes")),
        _med_or_none(_num_vals(rows, "temp_probe_k")),
        len(rows),
    )


def rollup_telemetry_15m(
    conn: sqlite3.Connection,
    since_epoch: int | None = None,
    until_epoch: int | None = None,
) -> int:
    """Agrège les trames de télémétrie par tranches de 15 minutes dans telemetry_15m."""
    has_15m = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telemetry_15m'"
    ).fetchone()
    if not has_15m:
        return 0
    if since_epoch is None:
        max_row = conn.execute("SELECT MAX(bucket_utc) FROM telemetry_15m").fetchone()
        since_epoch = max(0, int(max_row[0]) - 900) if (max_row and max_row[0] is not None) else 0
    if until_epoch is None:
        until_epoch = int(time.time()) + 900

    rows = conn.execute(
        """
        SELECT epoch, status_code, temp_ambient, duct_left_temp, duct_right_temp,
               weather_temp_ext, weather_wind_kmh, weather_solar_wm2, weather_solar_tilted_wm2,
               useful_power_w, duct_left_actual, duct_right_actual, temp_fumes, temp_probe_k
        FROM telemetry
        WHERE epoch >= ? AND epoch <= ?
          AND status_code != -1
        ORDER BY epoch ASC
        """,
        (since_epoch, until_epoch),
    ).fetchall()
    if not rows:
        return 0

    buckets: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        b_utc = (int(row["epoch"]) // 900) * 900
        buckets.setdefault(b_utc, []).append(row)

    payload = [_aggregate_15m_bucket(b_utc, b_rows) for b_utc, b_rows in sorted(buckets.items())]
    conn.executemany(
        """
        INSERT OR REPLACE INTO telemetry_15m (
            bucket_utc, t_amb_med, t_sx_med, t_dx_med, t_ext_mean, wind_mean,
            solar_mean, solar_tilted_mean, p_comb_mean, v_sx_mean, v_dx_mean,
            status_mode, t_fumes_med, t_probe_k_med, sample_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    return len(payload)


def prune_database_retention(
    comm_mode: str | None = None,
    retention_days: int = 730,
    raw_json_days: int = 30,
    agg_15m_days: int = 1825,
    max_logs: int = 5000,
    max_audit: int = 5000,
    now_epoch: int | None = None,
) -> None:
    """Rétention 3 étages : raw_buffer_json 30j, telemetry typée 730j, telemetry_15m 5 ans + incremental_vacuum."""
    active_m = comm_mode or get_active_mode()
    ref_ts = int(now_epoch) if now_epoch is not None else int(datetime.now().timestamp())
    raw_cutoff = ref_ts - (raw_json_days * 86400)
    retention_cutoff = ref_ts - (retention_days * 86400)
    agg_cutoff = ref_ts - (agg_15m_days * 86400)

    conn = get_db(active_m)
    try:
        rollup_telemetry_15m(conn)
        conn.execute(
            "UPDATE telemetry SET raw_buffer_json = NULL WHERE epoch < ? AND raw_buffer_json IS NOT NULL",
            (raw_cutoff,),
        )
        conn.execute("DELETE FROM telemetry WHERE epoch < ?", (retention_cutoff,))
        conn.execute("DELETE FROM telemetry_15m WHERE bucket_utc < ?", (agg_cutoff,))
        conn.execute(
            "DELETE FROM app_logs WHERE id NOT IN (SELECT id FROM app_logs ORDER BY id DESC LIMIT ?)",
            (max_logs,),
        )
        conn.execute(
            "DELETE FROM command_audit WHERE id NOT IN (SELECT id FROM command_audit ORDER BY id DESC LIMIT ?)",
            (max_audit,),
        )
        conn.commit()
        conn.execute("PRAGMA incremental_vacuum(200);")
        conn.execute("PRAGMA optimize;")
    finally:
        conn.close()


def get_rolling_consumption_stats(conn: sqlite3.Connection, ref_epoch: int | None = None) -> dict[str, float]:
    """Calcule en une seule passe SQL la consommation cumulée de granulés (kg) sur 7 et 30 jours glissants."""
    if ref_epoch is None:
        ref_epoch = int(time.time())

    min_epoch_7d = ref_epoch - (7 * 86400)
    min_epoch_30d = ref_epoch - (30 * 86400)
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN max_ep >= ? THEN daily_max ELSE 0.0 END), 0.0) AS conso_7d,
            COALESCE(SUM(daily_max), 0.0) AS conso_30d
        FROM (
            SELECT
                substr(timestamp, 1, 10) AS d,
                MAX(COALESCE(pellet_daily_kg, 0.0)) AS daily_max,
                MAX(epoch) AS max_ep
            FROM telemetry
            WHERE epoch >= ?
            GROUP BY d
        )
        """,
        (min_epoch_7d, min_epoch_30d),
    ).fetchone()
    conso_week_kg = round(float(row[0]) if row else 0.0, 1)
    conso_month_kg = round(float(row[1]) if row else 0.0, 1)
    conso_month_kg = max(conso_month_kg, conso_week_kg)
    return {
        "conso_week_kg": conso_week_kg,
        "conso_month_kg": conso_month_kg,
    }
