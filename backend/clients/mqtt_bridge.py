"""Pont domotique MQTT en lecture seule (paho-mqtt v2.x, Home Assistant Auto-Discovery, sans command_topic)."""
import json
import logging
import threading
from typing import Any

import paho.mqtt.client as mqtt

from clients.security import is_safe_mqtt_broker
from config import MQTT_BROKER_HOST, MQTT_BROKER_PORT, MQTT_PASSWORD, MQTT_TOPIC_PREFIX, MQTT_USERNAME
from database import get_settings_dict

logger = logging.getLogger("nobis.mqtt")

_REALTIME_ENTITIES: tuple[tuple[str, str, str | None, str | None, str | None], ...] = (
    ("temp_ambient", "Température Salon", "temperature", "°C", "measurement"),
    ("duct_left_temp", "Température Canalisation SX", "temperature", "°C", "measurement"),
    ("duct_right_temp", "Température Canalisation DX", "temperature", "°C", "measurement"),
    ("temp_fumes", "Température Fumées", "temperature", "°C", "measurement"),
    ("temp_probe_k", "Température Flamme Sonde K", "temperature", "°C", "measurement"),
    ("depression_pa", "Dépression Conduit", "pressure", "Pa", "measurement"),
    ("exhaust_rpm", "Régime Extracteur", None, "rpm", "measurement"),
    ("pellet_rate_kgh", "Débit Granulés IMQ", None, "kg/h", "measurement"),
    ("useful_power_w", "Puissance Thermique Utile", "power", "W", "measurement"),
    ("pellet_hopper_pct", "Niveau Trémie", None, "%", "measurement"),
    ("status_label", "État Poêle", None, None, None),
)

_ANALYTICS_ENTITIES: tuple[tuple[str, str, str | None, str | None, str | None], ...] = (
    ("k_intrinsic", "Facteur Gravimétrique k_intrinsic", None, None, "diagnostic"),
    ("k_aero", "Indice Aérodynamique K_aero", None, None, "diagnostic"),
    ("rul_days", "Projection Entretien RUL", "duration", "d", "diagnostic"),
    ("tau_slow_h", "Constante Lente Bâti τ_slow", "duration", "h", "diagnostic"),
    ("h_eff_w_k", "Déperdition Thermique H_eff", None, "W/K", "diagnostic"),
    ("sensor_glitches_24h", "Glitches Sonde 32768 (24h)", None, None, "diagnostic"),
    ("forecast_p50_kg", "Prévision Conso Demain P50", "weight", "kg", None),
    ("runway_days_est", "Autonomie Stock Estimée", "duration", "d", None),
)


def _device_descriptor() -> dict[str, Any]:
    return {
        "identifiers": ["stove_cockpit_nobis_a10"],
        "name": "Nobis A10 (Stove Cockpit)",
        "manufacturer": "Nobis / Micronova",
        "model": "A10 C Light Style Coax",
    }


def _build_sensor_config(
    prefix: str,
    state_topic: str,
    expire_after: int,
    object_id: str,
    name: str,
    device_class: str | None,
    unit: str | None,
    extra_role: str | None,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "name": name,
        "unique_id": f"{prefix}_{object_id}",
        "object_id": f"{prefix}_{object_id}",
        "state_topic": state_topic,
        "availability_topic": f"{prefix}/status",
        "payload_available": "online",
        "payload_not_available": "offline",
        "expire_after": expire_after,
        "value_template": f"{{{{ value_json.{object_id} }}}}",
        "device": _device_descriptor(),
    }
    if device_class:
        cfg["device_class"] = device_class
    if unit:
        cfg["unit_of_measurement"] = unit
    if extra_role == "measurement":
        cfg["state_class"] = "measurement"
    elif extra_role == "diagnostic":
        cfg["entity_category"] = "diagnostic"
    return cfg


def build_discovery_payloads(prefix: str = "stove_cockpit") -> dict[str, dict[str, Any]]:
    """Construit tous les descripteurs Home Assistant MQTT Discovery en lecture seule."""
    clean_prefix = (prefix or "stove_cockpit").strip("/") or "stove_cockpit"
    configs: dict[str, dict[str, Any]] = {}
    for oid, name, dev_cls, unit, role in _REALTIME_ENTITIES:
        topic = f"homeassistant/sensor/{clean_prefix}/{oid}/config"
        configs[topic] = _build_sensor_config(
            clean_prefix, f"{clean_prefix}/state", 300, oid, name, dev_cls, unit, role
        )
    for oid, name, dev_cls, unit, role in _ANALYTICS_ENTITIES:
        topic = f"homeassistant/sensor/{clean_prefix}/{oid}/config"
        configs[topic] = _build_sensor_config(
            clean_prefix, f"{clean_prefix}/analytics", 90000, oid, name, dev_cls, unit, role
        )
    return configs


class MqttBridgeService:
    """Client paho-mqtt v2.x strictement lecture seule avec LWT et Auto-Discovery Home Assistant."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: mqtt.Client | None = None
        self._connected = False
        self._prefix = MQTT_TOPIC_PREFIX
        self._active_host = ""

    def _resolve_config(self) -> tuple[str, int, str, str, str]:
        try:
            settings = get_settings_dict()
        except Exception:
            settings = {}
        host = (settings.get("mqtt_broker_host") or MQTT_BROKER_HOST or "").strip()
        raw_port = settings.get("mqtt_broker_port") or MQTT_BROKER_PORT or 1883
        try:
            port = max(1, min(65535, int(raw_port)))
        except (ValueError, TypeError):
            port = 1883
        username = (settings.get("mqtt_username") or MQTT_USERNAME or "").strip()
        password = settings.get("mqtt_password") or MQTT_PASSWORD or ""
        return host, port, username, password, MQTT_TOPIC_PREFIX

    def is_configured(self) -> bool:
        """Indique si un hôte broker MQTT est configuré."""
        host, _, _, _, _ = self._resolve_config()
        return bool(host)

    def _publish_discovery_and_online(self, client: mqtt.Client) -> None:
        client.publish(f"{self._prefix}/status", "online", qos=1, retain=True)
        for topic, payload in build_discovery_payloads(self._prefix).items():
            client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        if getattr(reason_code, "is_failure", False):
            self._connected = False
            logger.warning("Échec connexion broker MQTT : %s", reason_code)
            return
        self._connected = True
        self._publish_discovery_and_online(client)
        client.subscribe("homeassistant/status", qos=1)
        logger.info("Pont MQTT lecture seule connecté sur %s (Auto-Discovery publié).", self._active_host)

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: Any,
        reason_code: Any,
        properties: Any,
    ) -> None:
        self._connected = False

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        if msg.topic == "homeassistant/status":
            body = msg.payload.decode("utf-8", errors="ignore").strip().lower()
            if body == "online":
                self._publish_discovery_and_online(client)

    def start(self) -> bool:
        """Démarre la boucle MQTT si MQTT_BROKER_HOST est renseigné (sans aucun topic de commande)."""
        host, port, username, password, prefix = self._resolve_config()
        if not host:
            self.stop()
            return False
        if not is_safe_mqtt_broker(host, port):
            logger.warning("Hôte/port broker MQTT rejeté par le filtre anti-SSRF : %s:%s", host, port)
            self.stop()
            return False

        with self._lock:
            if self._client is not None and self._active_host == f"{host}:{port}":
                return True
            self._stop_unlocked()
            self._prefix = prefix
            self._active_host = f"{host}:{port}"

            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id="stove_cockpit_nobis_a10",
            )
            if username:
                client.username_pw_set(username, password)
            client.will_set(f"{prefix}/status", "offline", qos=1, retain=True)
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            try:
                client.connect_async(host, port, keepalive=60)
                client.loop_start()
                self._client = client
                return True
            except Exception as exc:
                logger.warning("Impossible de démarrer le pont MQTT (%s:%s) : %s", host, port, exc)
                self._client = None
                self._active_host = ""
                return False

    def _stop_unlocked(self) -> None:
        if self._client is None:
            return
        try:
            self._client.publish(f"{self._prefix}/status", "offline", qos=1, retain=True)
            self._client.loop_stop()
            self._client.disconnect()
        except Exception as exc:
            logger.debug("Arrêt client MQTT ignoré : %s", exc)
        finally:
            self._client = None
            self._connected = False
            self._active_host = ""

    def stop(self) -> None:
        """Publie offline et arrête proprement la boucle paho-mqtt."""
        with self._lock:
            self._stop_unlocked()

    def publish_realtime_state(self, record: dict[str, Any]) -> None:
        """Publie les grandeurs temps réel sans rétention (retain=False)."""
        with self._lock:
            client = self._client
            connected = self._connected
        if not client or not connected:
            return
        payload = {oid: record.get(oid) for oid, _, _, _, _ in _REALTIME_ENTITIES}
        client.publish(f"{self._prefix}/state", json.dumps(payload, ensure_ascii=False), qos=0, retain=False)

    def publish_analytics_state(self, analytics_data: dict[str, Any]) -> None:
        """Publie les métriques analytiques sans rétention (retain=False)."""
        with self._lock:
            client = self._client
            connected = self._connected
        if not client or not connected:
            return
        payload = {oid: analytics_data.get(oid) for oid, _, _, _, _ in _ANALYTICS_ENTITIES}
        client.publish(f"{self._prefix}/analytics", json.dumps(payload, ensure_ascii=False), qos=0, retain=False)


mqtt_bridge = MqttBridgeService()
