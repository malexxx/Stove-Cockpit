"""Sous-routeur de configuration des profils métier (logement, chauffage secondaire, notifications)."""
import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter

from clients import weather_service
from database import get_sys_db
from schemas import (
    HouseProfilePayload,
    NotificationPreferencesPayload,
    SecondaryHeatingProfilePayload,
)

router = APIRouter(prefix="/api/settings", tags=["Profile Settings"])


def _read_house_profile() -> dict[str, Any]:
    conn = get_sys_db()
    try:
        row = conn.execute("SELECT * FROM house_profile WHERE id = 1").fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _write_house_profile(patch: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    solar_changed = "solar_azimuth_deg" in patch or "solar_tilt_deg" in patch
    if "has_reserve_sensor" in patch:
        patch["has_reserve_sensor"] = 1 if int(bool(patch["has_reserve_sensor"])) else 0
    if "tempo_enabled" in patch:
        patch["tempo_enabled"] = 1 if int(bool(patch["tempo_enabled"])) else 0

    conn = get_sys_db()
    try:
        if patch:
            patch["updated_at"] = int(time.time())
            cols = ", ".join(f"{k} = ?" for k in patch)
            vals = [*patch.values()]
            conn.execute(f"UPDATE house_profile SET {cols} WHERE id = 1", vals)
            conn.commit()
        row = conn.execute("SELECT * FROM house_profile WHERE id = 1").fetchone()
        return (dict(row) if row else {}, solar_changed)
    finally:
        conn.close()


@router.get("/house-profile")
async def api_get_house_profile():
    """Retourne le profil physique du logement (façade Plein Sud, mode sonde, ramonage, Tempo)."""
    profile = await asyncio.to_thread(_read_house_profile)
    return {"status": "ok", "house_profile": profile}


@router.put("/house-profile")
async def api_put_house_profile(payload: HouseProfilePayload):
    """Met à jour le profil physique du logement."""
    patch = payload.model_dump(exclude_none=True)
    profile, solar_changed = await asyncio.to_thread(_write_house_profile, patch)
    if solar_changed:
        weather_service.invalidate_cache()
    return {"status": "ok", "house_profile": profile}


def _read_secondary_heating() -> dict[str, Any]:
    conn = get_sys_db()
    try:
        row = conn.execute("SELECT * FROM secondary_heating_profile WHERE id = 1").fetchone()
        if not row:
            return {}
        data = dict(row)
        try:
            data["efficiency_or_cop"] = json.loads(data.get("efficiency_or_cop_json") or "{}")
        except (ValueError, TypeError):
            data["efficiency_or_cop"] = {}
        return data
    finally:
        conn.close()


def _write_secondary_heating(patch: dict[str, Any]) -> dict[str, Any]:
    if "efficiency_or_cop" in patch:
        patch["efficiency_or_cop_json"] = json.dumps(patch.pop("efficiency_or_cop"))
    conn = get_sys_db()
    try:
        if patch:
            patch["updated_at"] = int(time.time())
            cols = ", ".join(f"{k} = ?" for k in patch)
            conn.execute(f"UPDATE secondary_heating_profile SET {cols} WHERE id = 1", [*patch.values()])
            conn.commit()
    finally:
        conn.close()
    return _read_secondary_heating()


@router.get("/secondary-heating")
async def api_get_secondary_heating():
    """Retourne le profil du chauffage secondaire (Gaz condensation 92 % PCS par défaut)."""
    profile = await asyncio.to_thread(_read_secondary_heating)
    return {"status": "ok", "secondary_heating": profile}


@router.put("/secondary-heating")
async def api_put_secondary_heating(payload: SecondaryHeatingProfilePayload):
    """Met à jour le chauffage secondaire (Gaz, Fioul, PAC, Électrique, Aucun)."""
    patch = payload.model_dump(exclude_none=True)
    profile = await asyncio.to_thread(_write_secondary_heating, patch)
    return {"status": "ok", "secondary_heating": profile}


def _read_notification_preferences() -> list[dict[str, Any]]:
    conn = get_sys_db()
    try:
        rows = conn.execute(
            "SELECT category, push_enabled, ui_feed_enabled, cooldown_hours FROM notification_preferences ORDER BY category ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _write_notification_preferences(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conn = get_sys_db()
    try:
        for item in items:
            conn.execute(
                """
                INSERT OR REPLACE INTO notification_preferences
                (category, push_enabled, ui_feed_enabled, cooldown_hours)
                VALUES (?, ?, ?, ?)
                """,
                (
                    item["category"],
                    1 if int(bool(item["push_enabled"])) else 0,
                    1 if int(bool(item["ui_feed_enabled"])) else 0,
                    int(item["cooldown_hours"]),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return _read_notification_preferences()


@router.get("/notifications")
async def api_get_notifications():
    """Retourne les préférences granulaires de routage des notifications (Push vs Fil UI)."""
    prefs = await asyncio.to_thread(_read_notification_preferences)
    return {"status": "ok", "preferences": prefs}


@router.put("/notifications")
async def api_put_notifications(payload: NotificationPreferencesPayload):
    """Met à jour le routage Push / Fil UI par catégorie de notification."""
    items = [item.model_dump() for item in payload.preferences]
    prefs = await asyncio.to_thread(_write_notification_preferences, items)
    return {"status": "ok", "preferences": prefs}
