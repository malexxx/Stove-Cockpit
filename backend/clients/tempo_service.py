"""Client EDF Tempo (api-couleur-tempo.fr) avec garde CRE 2026-189 et alerte veille Jour Rouge à 11h15."""
from datetime import datetime, timedelta
import json
import logging
import time
from typing import Any

from clients.notifications import notification_service
from database import db_log, get_active_mode, get_db, get_settings_dict, get_sys_db

logger = logging.getLogger("nobis.tempo")

_CODE_TO_COLOR: dict[int, str] = {
    1: "BLUE",
    2: "WHITE",
    3: "RED",
}


def apply_cre_tempo_red_guard(date_iso: str, color: str) -> str:
    """Applique la garde CRE 2026-189 : ni dimanche ni 24/31 décembre ne peut être Jour Rouge."""
    norm = str(color or "UNKNOWN").upper()
    if norm != "RED":
        return norm
    try:
        d = datetime.strptime(date_iso[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return norm
    if d.weekday() == 6 or (d.month == 12 and d.day in (24, 31)):
        return "WHITE"
    return "RED"


def _parse_tempo_day(payload: dict[str, Any] | None, fallback_date: str) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return fallback_date, "UNKNOWN"
    date_iso = str(payload.get("dateJour") or fallback_date)[:10]
    try:
        code = int(payload.get("codeJour") or 0)
    except (ValueError, TypeError):
        code = 0
    color = apply_cre_tempo_red_guard(date_iso, _CODE_TO_COLOR.get(code, "UNKNOWN"))
    return date_iso, color


def _is_tempo_contract_active() -> bool:
    conn = get_sys_db()
    try:
        hp = conn.execute("SELECT tempo_enabled FROM house_profile WHERE id = 1").fetchone()
        sec = conn.execute("SELECT tariff_plan FROM secondary_heating_profile WHERE id = 1").fetchone()
        hp_on = bool(hp and int(hp["tempo_enabled"] or 0) == 1)
        sec_on = bool(sec and str(sec["tariff_plan"] or "").lower() == "tempo")
        return hp_on or sec_on
    finally:
        conn.close()


def _persist_tempo_state(state: dict[str, Any]) -> None:
    sconn = get_sys_db()
    try:
        sconn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('tempo_state_json', ?)",
            (json.dumps(state),),
        )
        sconn.commit()
    finally:
        sconn.close()

    today_color = str(state.get("today_color") or "UNKNOWN")
    today_date = str(state.get("today_date") or "")
    if today_color == "UNKNOWN" or not today_date:
        return
    try:
        mconn = get_db(get_active_mode())
        try:
            mconn.execute(
                "UPDATE daily_summary SET tempo_color = ? WHERE date_iso = ?",
                (today_color, today_date),
            )
            mconn.commit()
        finally:
            mconn.close()
    except Exception as exc:
        logger.debug("Mise à jour daily_summary.tempo_color ignorée : %s", exc)


class TempoService:
    """Service de suivi EDF Tempo avec cache 30 min, garde CRE et notification veille Jour Rouge."""

    API_TODAY = "https://www.api-couleur-tempo.fr/api/jourTempo/today"
    API_TOMORROW = "https://www.api-couleur-tempo.fr/api/jourTempo/tomorrow"
    CACHE_TTL_S = 1800.0

    def __init__(self) -> None:
        today = datetime.now().date()
        self.last_state: dict[str, Any] = {
            "today_date": today.strftime("%Y-%m-%d"),
            "today_color": "UNKNOWN",
            "tomorrow_date": (today + timedelta(days=1)).strftime("%Y-%m-%d"),
            "tomorrow_color": "UNKNOWN",
            "is_red_tomorrow": False,
            "updated_at": 0,
        }
        self._last_fetch_ts: float = 0.0

    def get_cached_state(self) -> dict[str, Any]:
        """Retourne l'état Tempo en cache (rechargé depuis settings si jamais non initialisé)."""
        if self.last_state.get("updated_at", 0) == 0:
            raw = get_settings_dict().get("tempo_state_json")
            if raw:
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        self.last_state.update(loaded)
                except (ValueError, TypeError) as exc:
                    logger.debug("tempo_state_json invalide : %s", exc)
        return dict(self.last_state)

    async def fetch_tempo_status(self, force: bool = False) -> dict[str, Any]:
        """Interroge api-couleur-tempo.fr (today & tomorrow) avec cache TTL 1800 s."""
        import clients as _clients_pkg

        now = time.time()
        if not force and self._last_fetch_ts > 0 and (now - self._last_fetch_ts) < self.CACHE_TTL_S:
            return dict(self.last_state)

        today_fb = datetime.now().strftime("%Y-%m-%d")
        tomorrow_fb = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            async with _clients_pkg.borrow_http_client(timeout=5.0) as client:
                r_today = await client.get(self.API_TODAY, timeout=5.0)
                r_today.raise_for_status()
                r_tom = await client.get(self.API_TOMORROW, timeout=5.0)
                r_tom.raise_for_status()
                t_date, t_color = _parse_tempo_day(r_today.json(), today_fb)
                n_date, n_color = _parse_tempo_day(r_tom.json(), tomorrow_fb)
            self.last_state = {
                "today_date": t_date,
                "today_color": t_color,
                "tomorrow_date": n_date,
                "tomorrow_color": n_color,
                "is_red_tomorrow": n_color == "RED",
                "updated_at": int(now),
            }
            self._last_fetch_ts = now
            _persist_tempo_state(self.last_state)
        except Exception as exc:
            self._last_fetch_ts = now - (self.CACHE_TTL_S - 120.0)
            db_log("WARNING", "TEMPO", f"Repli cache EDF Tempo ({exc})")
        return dict(self.last_state)

    async def check_and_notify_red_eve(self) -> dict[str, Any]:
        """Vérifie à 11h15 si demain est Jour Rouge Tempo et pousse la check-list si activé."""
        if not _is_tempo_contract_active():
            return {"status": "disabled", "notified": False}
        state = await self.fetch_tempo_status(force=True)
        if not state.get("is_red_tomorrow"):
            return {"status": "ok", "state": state, "notified": False}

        settings = get_settings_dict()
        webhook_url = (settings.get("webhook_url") or "").strip()
        mode = get_active_mode()
        title = f"🔴 Veille Jour ROUGE EDF Tempo ({state['tomorrow_date']})"
        msg = (
            "Demain est un Jour Rouge Tempo (HP à 0,7295 €/kWh). Check-list :\n"
            "• Remplir la trémie (35 kg) ce soir et vider le cendrier ;\n"
            "• Démarrer l'allumage (315 W) avant 06h00 en Heures Creuses (0,1615 €/kWh) ;\n"
            "• Privilégier le Nobis A10 à 100 % de 06h00 à 22h00."
        )
        notified = False
        if webhook_url:
            notified = await notification_service.send_category_webhook(
                "tempo_red_eve",
                webhook_url,
                title,
                msg,
                f"tempo_red_{state['tomorrow_date']}",
                mode,
            )
        db_log("WARNING", "TEMPO", f"Veille Jour Rouge détectée pour {state['tomorrow_date']}.", mode)
        return {"status": "ok", "state": state, "notified": notified}


tempo_service = TempoService()
