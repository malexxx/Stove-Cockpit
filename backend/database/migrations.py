"""Création et migration des schémas SQLite (base système et bases par mode de communication)."""
from datetime import datetime
import logging
import os
import sqlite3
import uuid

from config import DEFAULT_REGISTERS_CATALOG
from database.connection import get_sys_db, reset_db_caches
from database.schema import (
    apply_fresh_db_pragmas,
    archive_legacy_sqlite_if_needed,
    ensure_mode_schema_tables,
    ensure_system_tables,
)
from database.secrets import encrypt_setting_value, migrate_plaintext_secrets

logger = logging.getLogger("nobis.migrations")


def _ensure_mode_tables(conn: sqlite3.Connection) -> None:
    """Crée et migre les tables de télémétrie, agrégats, métier, catalogues et journaux."""
    ensure_mode_schema_tables(conn)


def _build_default_settings() -> dict[str, str]:
    return {
        "setup_completed": "0",
        "comm_mode": "agua_cloud",
        "poll_interval_s": "120",
        "agua_brand": "nobis",
        "agua_api_url": "https://nobis.agua-iot.com",
        "agua_customer_code": "700700",
        "agua_brand_id": "1",
        "agua_brand_header": "",
        "agua_login_api_url": "",
        "agua_email": "",
        "agua_password": "",
        "agua_uuid": str(uuid.uuid4()),
        "agua_id_device": "",
        "agua_id_product": "",
        "stove_name": "",
        "hopper_capacity_kg": "",
        "local_gateway_url": "",
        "weather_city": "",
        "weather_lat": "",
        "weather_lon": "",
        "pellet_bag_price_eur": "",
        "pellet_bags_stock": "0",
        "pellet_bags_used_season": "0",
        "webhook_url": "",
        "matter_enabled": "1",
        "matter_device_name": "Poêle à granulés",
        "matter_port": "5540",
        "matter_passcode": "",
        "matter_discriminator": "",
        "duct_left_name": "SX",
        "duct_right_name": "DX",
        "cockpit_ui_mode": "triarc",
        "container_api_token": "",
        "mqtt_broker_host": "",
        "mqtt_broker_port": "1883",
        "mqtt_username": "",
        "mqtt_password": "",
    }


def _merge_legacy_db_settings(data_dir: str, default_settings: dict[str, str]) -> None:
    old_db = os.path.join(data_dir, "nobis_a10.db")
    if not os.path.exists(old_db):
        return
    try:
        oconn = sqlite3.connect(old_db)
        try:
            oconn.row_factory = sqlite3.Row
            for r in oconn.execute("SELECT key, value FROM settings").fetchall():
                if r["value"]:
                    default_settings[r["key"]] = r["value"]
        finally:
            oconn.close()
    except Exception as exc:
        logger.debug("Migration base legacy nobis_a10.db ignorée : %s", exc)


def _collect_env_overrides(default_settings: dict[str, str], mode_db_paths: dict[str, str]) -> dict[str, str]:
    env_settings_map = {
        "COMM_MODE": "comm_mode",
        "AGUA_BRAND": "agua_brand",
        "AGUA_API_URL": "agua_api_url",
        "AGUA_CUSTOMER_CODE": "agua_customer_code",
        "AGUA_BRAND_ID": "agua_brand_id",
        "AGUA_BRAND_HEADER": "agua_brand_header",
        "AGUA_LOGIN_API_URL": "agua_login_api_url",
        "AGUA_EMAIL": "agua_email",
        "AGUA_PASSWORD": "agua_password",
        "AGUA_UUID": "agua_uuid",
        "AGUA_ID_DEVICE": "agua_id_device",
        "AGUA_ID_PRODUCT": "agua_id_product",
        "HOPPER_CAPACITY_KG": "hopper_capacity_kg",
        "LOCAL_GATEWAY_URL": "local_gateway_url",
        "MQTT_BROKER_HOST": "mqtt_broker_host",
        "MQTT_BROKER_PORT": "mqtt_broker_port",
        "MQTT_USERNAME": "mqtt_username",
        "MQTT_PASSWORD": "mqtt_password",
    }
    env_overrides: dict[str, str] = {}
    for env_name, setting_key in env_settings_map.items():
        raw_val = os.environ.get(env_name)
        if raw_val is None or not raw_val.strip():
            continue
        val = raw_val if setting_key in ("agua_password", "mqtt_password") else raw_val.strip()
        if setting_key == "comm_mode" and val not in mode_db_paths:
            continue
        env_overrides[setting_key] = val
        default_settings[setting_key] = val
    return env_overrides


def _init_mode_database(db_file: str, now_iso: str) -> None:
    if archive_legacy_sqlite_if_needed(db_file, is_system=False):
        reset_db_caches()
    conn = sqlite3.connect(db_file, timeout=30.0, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        _ensure_mode_tables(conn)
        cur = conn.cursor()
        cur.execute("DELETE FROM registers_catalog WHERE mem_type = 'SUPERVISOR'")
        # Purge du registre EEPROM #33250 (0x81E2, set_silece_set), vérifié inactif sur Nobis A10 (#107 bit 2048 = 0)
        cur.execute("DELETE FROM registers_catalog WHERE reg_key = 'set_silece_set' OR offset = 33250")
        for reg in DEFAULT_REGISTERS_CATALOG:
            cur.execute(
                """
                INSERT OR REPLACE INTO registers_catalog
                (reg_key, offset, mem_type, label, unit, min_val, max_val, step, current_val, default_val, category, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE((SELECT current_val FROM registers_catalog WHERE reg_key = ?), ?), ?, ?, ?)
                """,
                (
                    reg["reg_key"],
                    reg["offset"],
                    reg["mem_type"],
                    reg["label"],
                    reg["unit"],
                    reg["min_val"],
                    reg["max_val"],
                    reg["step"],
                    reg["reg_key"],
                    reg["default_val"],
                    reg["default_val"],
                    reg["category"],
                    now_iso,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def init_all_databases() -> None:
    """Initialise la base système et les bases de modes (archivage legacy, WAL et tables Lot 1)."""
    import database as _db_pkg

    _db_pkg._DB_INITIALIZED = True
    if archive_legacy_sqlite_if_needed(_db_pkg.SYSTEM_DB_PATH, is_system=True):
        reset_db_caches()

    sconn = get_sys_db()
    try:
        apply_fresh_db_pragmas(sconn)
        ensure_system_tables(sconn)
        scur = sconn.cursor()
        default_settings = _build_default_settings()
        _merge_legacy_db_settings(_db_pkg.DATA_DIR, default_settings)
        env_overrides = _collect_env_overrides(default_settings, _db_pkg.MODE_DB_PATHS)
        if any(
            env_overrides.get(k) or default_settings.get(k)
            for k in ("agua_email", "local_gateway_url")
        ) or env_overrides.get("comm_mode") == "simulation":
            default_settings["setup_completed"] = "1"

        existing_rows = {
            r["key"]: r["value"]
            for r in scur.execute("SELECT key, value FROM settings").fetchall()
        }
        if "setup_completed" not in existing_rows and existing_rows:
            if (
                str(existing_rows.get("agua_email") or "").strip()
                or str(existing_rows.get("local_gateway_url") or "").strip()
                or existing_rows.get("comm_mode") == "simulation"
            ):
                default_settings["setup_completed"] = "1"

        for k, v in default_settings.items():
            scur.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, encrypt_setting_value(k, str(v))),
            )
        for setting_key, val in env_overrides.items():
            scur.execute(
                "UPDATE settings SET value = ? WHERE key = ? AND TRIM(value) = ''",
                (encrypt_setting_value(setting_key, val), setting_key),
            )
        migrate_plaintext_secrets(sconn)
        sconn.commit()
    finally:
        sconn.close()

    now_iso = datetime.now().isoformat(timespec="seconds")
    for db_file in _db_pkg.MODE_DB_PATHS.values():
        _init_mode_database(db_file, now_iso)
