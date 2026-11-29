"""Service de notifications Push / Webhook avec automate d'états persistant et cooldowns escaladés."""
import asyncio
from email.header import Header
import json
import logging
import time
from typing import Any

from clients.security import is_safe_webhook_url
from config import get_hopper_capacity_kg
from database import db_log, get_sys_db

ALERT_STATE_RANK = {"OK": 0, "WATCH": 1, "WARNING": 2, "CRITICAL": 3}
ESCALATION_COOLDOWNS_S: tuple[float, ...] = (0.0, 86400.0, 259200.0, 604800.0)
_ROUTING_STATE_KEY = "predictive_alert_routing_state"
_logger = logging.getLogger("nobis.notifications")


def _load_routing_store() -> dict[str, dict[str, Any]]:
    try:
        conn = get_sys_db()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (_ROUTING_STATE_KEY,)).fetchone()
            if row and row["value"]:
                data = json.loads(row["value"])
                if isinstance(data, dict):
                    return data
        finally:
            conn.close()
    except Exception as exc:
        _logger.debug("Lecture état routage alertes impossible : %s", exc)
    return {}


def _save_routing_store(store: dict[str, dict[str, Any]]) -> None:
    try:
        conn = get_sys_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (_ROUTING_STATE_KEY, json.dumps(store, ensure_ascii=False)),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        _logger.debug("Sauvegarde état routage alertes impossible : %s", exc)


def _read_notification_pref(category: str) -> tuple[bool, float]:
    """Retourne (push_enabled, cooldown_s) depuis notification_preferences."""
    try:
        conn = get_sys_db()
        try:
            row = conn.execute(
                "SELECT push_enabled, cooldown_hours FROM notification_preferences WHERE category = ?",
                (category,),
            ).fetchone()
            if row:
                return bool(int(row["push_enabled"] or 0)), max(300.0, float(row["cooldown_hours"] or 24) * 3600.0)
        finally:
            conn.close()
    except Exception:
        return (False, 86400.0)
    return (False, 86400.0)


def _encode_ntfy_title(title: str) -> str:
    """Encode un titre contenant des caractères non-ASCII/emojis en RFC 2047 pour compatibilité HTTP/1.1 & ntfy.sh."""
    raw = (title or "").replace("\r", " ").replace("\n", " ").strip()
    try:
        raw.encode("ascii")
        return raw
    except UnicodeEncodeError:
        return Header(raw, "utf-8").encode(maxlinelen=1000)


class NotificationService:
    """Gestionnaire d'alertes Push/Webhook (ntfy.sh, Home Assistant, Discord) avec anti-spam et anti-SSRF."""

    def __init__(self):
        self._last_sent_by_key: dict[str, float] = {}
        self.cooldown_s: float = 3600.0  # 1h anti-spam par type d'alerte

    async def send_webhook(
        self,
        webhook_url: str,
        title: str,
        message: str,
        alert_key: str,
        mode: str,
        cooldown_override_s: float | None = None,
    ) -> bool:
        """Envoie une notification push vers une URL Webhook (ntfy.sh, Home Assistant, etc.) avec cooldown anti-spam."""
        import clients as _clients_pkg

        url = (webhook_url or "").strip()
        if not url:
            return False
        if not await asyncio.to_thread(is_safe_webhook_url, url):
            db_log("WARNING", "WEBHOOK", f"URL Webhook rejetée par le filtre de sécurité anti-SSRF : {url}", mode)
            return False

        now = time.time()
        eff_cooldown = self.cooldown_s if cooldown_override_s is None else cooldown_override_s
        last_ts = self._last_sent_by_key.get(alert_key, 0.0)
        if now - last_ts < eff_cooldown:
            return False

        try:
            async with _clients_pkg.borrow_http_client(timeout=8.0) as client:
                if "ntfy.sh" in url:
                    resp = await client.post(
                        url,
                        content=message.encode("utf-8"),
                        headers={
                            "Title": _encode_ntfy_title(title),
                            "Priority": "high",
                            "Tags": "fire,warning",
                        },
                        timeout=8.0,
                    )
                else:
                    payload = {
                        "title": title,
                        "message": message,
                        "content": f"**{title}** — {message}",
                        "alert_key": alert_key,
                        "mode": mode,
                    }
                    resp = await client.post(url, json=payload, timeout=8.0)
                resp.raise_for_status()
            self._last_sent_by_key[alert_key] = now
            db_log("INFO", "WEBHOOK", f"Notification envoyée [{title}] : {message}", mode)
            return True
        except Exception as e:
            db_log("WARNING", "WEBHOOK", f"Échec envoi notification ({str(e)})", mode)
            return False

    async def send_category_webhook(
        self,
        category: str,
        webhook_url: str,
        title: str,
        message: str,
        alert_key: str,
        mode: str,
    ) -> bool:
        """Respecte notification_preferences (push_enabled & cooldown_hours) avant d'envoyer un push."""
        push_enabled, cooldown_s = _read_notification_pref(category)
        if not push_enabled:
            return False
        return await self.send_webhook(
            webhook_url,
            title,
            message,
            alert_key,
            mode,
            cooldown_override_s=cooldown_s,
        )

    def get_alert_routing_state(self, alert_key: str) -> dict[str, Any]:
        """Retourne l'état persistant (OK/WATCH/WARNING/CRITICAL, cooldown, ack) d'une alerte."""
        store = _load_routing_store()
        return dict(store.get(alert_key) or {"state": "OK", "sent_count": 0, "last_sent_ts": 0.0, "ack_until_ts": 0.0})

    def acknowledge_alert(
        self,
        alert_key: str,
        snooze_days: float = 7.0,
        now_ts: float | None = None,
    ) -> float:
        """Acquitte une alerte et suspend les Push associés pendant 7 jours."""
        ts_now = float(time.time() if now_ts is None else now_ts)
        until_ts = ts_now + max(1.0, float(snooze_days)) * 86400.0
        store = _load_routing_store()
        entry = dict(store.get(alert_key) or {"state": "OK", "sent_count": 0, "last_sent_ts": 0.0, "ack_until_ts": 0.0})
        entry["ack_until_ts"] = until_ts
        store[alert_key] = entry
        _save_routing_store(store)
        return until_ts

    def _compute_next_cooldown_s(self, prev_state: str, new_state: str, sent_count: int, pref_cd_s: float) -> float:
        if sent_count <= 0:
            return 0.0
        if ALERT_STATE_RANK.get(new_state, 0) > ALERT_STATE_RANK.get(prev_state, 0) and prev_state == "WARNING":
            return 0.0
        idx = min(len(ESCALATION_COOLDOWNS_S) - 1, sent_count)
        return max(ESCALATION_COOLDOWNS_S[idx], float(pref_cd_s))

    async def process_stateful_alert(
        self,
        category: str,
        alert_key: str,
        new_state: str,
        webhook_url: str,
        title: str,
        message: str,
        mode: str,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Automate persistant OK/WATCH/WARNING/CRITICAL avec escalade 24h -> 72h -> 7j et ack 7j."""
        norm_state = new_state if new_state in ALERT_STATE_RANK else "OK"
        ts_now = float(time.time() if now_ts is None else now_ts)
        store = _load_routing_store()
        entry = dict(store.get(alert_key) or {"state": "OK", "sent_count": 0, "last_sent_ts": 0.0, "ack_until_ts": 0.0})
        prev_state = str(entry.get("state") or "OK")

        if norm_state == "OK":
            store[alert_key] = {"state": "OK", "sent_count": 0, "last_sent_ts": 0.0, "ack_until_ts": 0.0}
            _save_routing_store(store)
            self._last_sent_by_key.pop(alert_key, None)
            return {"state": "OK", "pushed": False, "reason": "reset_ok"}

        if norm_state == "WATCH":
            entry["state"] = "WATCH"
            store[alert_key] = entry
            _save_routing_store(store)
            return {"state": "WATCH", "pushed": False, "reason": "watch_ui_only"}

        entry["state"] = norm_state
        if float(entry.get("ack_until_ts") or 0.0) > ts_now:
            store[alert_key] = entry
            _save_routing_store(store)
            return {"state": norm_state, "pushed": False, "reason": "acknowledged"}

        push_enabled, pref_cd_s = _read_notification_pref(category)
        if not push_enabled:
            store[alert_key] = entry
            _save_routing_store(store)
            return {"state": norm_state, "pushed": False, "reason": "push_disabled"}

        sent_count = int(entry.get("sent_count") or 0)
        req_cd = self._compute_next_cooldown_s(prev_state, norm_state, sent_count, pref_cd_s)
        elapsed = ts_now - float(entry.get("last_sent_ts") or 0.0)
        if elapsed < req_cd:
            store[alert_key] = entry
            _save_routing_store(store)
            return {"state": norm_state, "pushed": False, "reason": "cooldown"}

        sent = await self.send_webhook(webhook_url, title, message, alert_key, mode, cooldown_override_s=0.0)
        if sent:
            entry["sent_count"] = sent_count + 1
            entry["last_sent_ts"] = ts_now
        store[alert_key] = entry
        _save_routing_store(store)
        return {"state": norm_state, "pushed": sent, "reason": "sent" if sent else "webhook_skipped"}

    async def evaluate_telemetry_alerts(self, record: dict[str, Any], settings: dict[str, str]) -> None:
        """Évalue les alarmes et seuils critiques (trémie vide, alarme AL, blackout) et déclenche les webhooks."""
        webhook_url = (settings.get("webhook_url") or "").strip()
        if not webhook_url:
            return
        mode = str(record.get("comm_mode", "agua_cloud"))
        stove_name = str(record.get("stove_name") or settings.get("stove_name") or "Poêle").strip()
        hopper_cap_kg = get_hopper_capacity_kg(settings)

        alarm_code = int(record.get("alarm_code") or 0)
        if alarm_code > 0:
            alarm_lbl = record.get("alarm_label", f"AL{alarm_code}")
            await self.send_webhook(
                webhook_url,
                f"🚨 Alarme {stove_name}",
                f"Alarme active détectée : {alarm_lbl} (Code {alarm_code})",
                f"alarm_{alarm_code}",
                mode,
            )
        else:
            for k in list(self._last_sent_by_key.keys()):
                if k.startswith("alarm_"):
                    self._last_sent_by_key.pop(k, None)

        hopper_pct = float(record.get("pellet_hopper_pct") if record.get("pellet_hopper_pct") is not None else 100.0)
        if 0.0 <= hopper_pct <= 20.0:
            kg_left = round((hopper_pct / 100.0) * hopper_cap_kg, 1)
            await self.send_webhook(
                webhook_url,
                "🌾 Réserve Granulés Basse (< 20%)",
                f"Trémie à {hopper_pct}% (~{kg_left} kg restants sur {int(hopper_cap_kg)} kg). Pensez à recharger.",
                "low_hopper",
                mode,
            )
        elif hopper_pct >= 50.0:
            self._last_sent_by_key.pop("low_hopper", None)

        cat_hours = float(record.get("cat_service_hours") if record.get("cat_service_hours") is not None else 1420.0)
        if cat_hours <= 50.0:
            await self.send_webhook(
                webhook_url,
                f"🔧 Entretien CAT {stove_name} Imminent",
                f"Il reste {int(cat_hours)} h avant l'échéance d'entretien programmé CAT.",
                "cat_service",
                mode,
            )


notification_service = NotificationService()
