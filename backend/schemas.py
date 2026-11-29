"""Schémas Pydantic v2 de validation stricte pour les requêtes HTTP de l'API Stove Cockpit Server."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator


def _reject_bool(value: Any) -> Any:
    """Refuse les booléens Python sur les champs numériques (bool hérite de int en Python)."""
    if isinstance(value, bool):
        raise ValueError("Les valeurs booléennes ne sont pas autorisées pour les champs numériques.")
    return value


def _validate_integer_offset(value: Any) -> Any:
    """Valide un offset entier strict (refuse booléens et flottants non entiers)."""
    if isinstance(value, bool):
        raise ValueError("Les valeurs booléennes ne sont pas autorisées pour les champs entiers.")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("La valeur décimale doit représenter un entier.")
        return int(value)
    return value


NoBoolFloat = Annotated[float, BeforeValidator(_reject_bool)]
NoBoolOptionalFloat = Annotated[float | None, BeforeValidator(_reject_bool)]
NoBoolNumericOrStr = Annotated[StrictInt | float | StrictStr | None, BeforeValidator(_reject_bool)]
NoBoolIntOrStr = Annotated[StrictInt | StrictStr | None, BeforeValidator(_reject_bool)]
StrictOptionalOffset = Annotated[int | None, BeforeValidator(_validate_integer_offset)]


class CommandPayload(BaseModel):
    """Commande unitaire d'écriture sur un registre RAM ou EEPROM Micronova."""

    model_config = ConfigDict(extra="ignore")

    reg_key: str = Field(..., min_length=1, pattern=r"^[a-zA-Z0-9_.-]+$", description="Clé du registre Micronova ou RAW_<offset>")
    value: NoBoolFloat = Field(..., ge=-1e12, le=1e12, allow_inf_nan=False, description="Valeur numérique à écrire")
    offset: StrictOptionalOffset = Field(default=None, ge=0, le=65535, description="Offset mémoire personnalisé optionnel")

    @field_validator("reg_key")
    @classmethod
    def validate_reg_key(cls, v: str) -> str:
        """Nettoie et vérifie que la clé de registre n'est pas vide."""
        s = v.strip()
        if not s:
            raise ValueError("Paramètre reg_key ne peut pas être vide")
        return s


class BatchCommandPayload(BaseModel):
    """Lot de 1 à 64 écritures de registres exécutées de façon atomique."""

    model_config = ConfigDict(extra="ignore")
    commands: list[CommandPayload] = Field(..., min_length=1, max_length=64, description="Liste des écritures à exécuter en batch")


class RefillHopperPayload(BaseModel):
    """Charge utile de remplissage de la trémie à granulés."""

    model_config = ConfigDict(extra="ignore")
    bags_added: NoBoolFloat = Field(default=2.0, ge=0.0, le=10.0, description="Nombre de sacs de 15 kg ajoutés")
    target_pct: NoBoolFloat = Field(default=100.0, ge=0.0, le=100.0, description="Niveau cible de la trémie en %")
    level_pct: NoBoolOptionalFloat = Field(default=None, ge=0.0, le=100.0, description="Alias optionnel du niveau cible en %")


class SnapshotCreatePayload(BaseModel):
    """Paramètres de création d'un cliché mémoire des registres du poêle."""

    model_config = ConfigDict(extra="ignore")
    name: StrictStr | None = Field(default="", max_length=120, description="Nom descriptif du snapshot")
    refresh_live: StrictBool = Field(default=False, description="Forcer une lecture temps réel avant capture")


class SettingsPayload(BaseModel):
    """Mise à jour partielle de la configuration système (liaison, marque, météo, stock, Matter, canalisations)."""

    model_config = ConfigDict(extra="ignore")

    setup_completed: bool | StrictInt | StrictStr | None = None
    comm_mode: Literal["simulation", "agua_cloud", "local_gateway"] | None = None
    poll_interval_s: NoBoolNumericOrStr = None
    agua_brand: StrictStr | None = Field(default=None, max_length=128)
    agua_api_url: StrictStr | None = Field(default=None, max_length=512)
    agua_customer_code: StrictStr | None = Field(default=None, max_length=64)
    agua_brand_id: StrictStr | None = Field(default=None, max_length=64)
    agua_brand_header: StrictStr | None = Field(default=None, max_length=128)
    agua_login_api_url: StrictStr | None = Field(default=None, max_length=512)
    agua_email: StrictStr | None = Field(default=None, max_length=256)
    agua_password: StrictStr | None = Field(default=None, max_length=256)
    agua_id_device: StrictStr | None = Field(default=None, max_length=128)
    agua_id_product: StrictStr | None = Field(default=None, max_length=128)
    stove_name: StrictStr | None = Field(default=None, max_length=128)
    hopper_capacity_kg: NoBoolNumericOrStr = None
    local_gateway_url: StrictStr | None = Field(default=None, max_length=512)
    weather_city: StrictStr | None = Field(default=None, max_length=128)
    weather_lat: StrictStr | None = Field(default=None, max_length=32)
    weather_lon: StrictStr | None = Field(default=None, max_length=32)
    pellet_bag_price_eur: NoBoolNumericOrStr = None
    pellet_bags_stock: NoBoolNumericOrStr = None
    pellet_bags_used_season: NoBoolNumericOrStr = None
    webhook_url: StrictStr | None = Field(default=None, max_length=512)
    matter_enabled: bool | StrictInt | StrictStr | None = None
    matter_device_name: StrictStr | None = Field(default=None, max_length=128)
    matter_port: NoBoolIntOrStr = None
    duct_left_name: StrictStr | None = Field(default=None, max_length=64)
    duct_right_name: StrictStr | None = Field(default=None, max_length=64)
    cockpit_ui_mode: StrictStr | None = Field(default=None, max_length=64)
    mqtt_broker_host: StrictStr | None = Field(default=None, max_length=256)
    mqtt_broker_port: NoBoolIntOrStr = None
    mqtt_username: StrictStr | None = Field(default=None, max_length=128)
    mqtt_password: StrictStr | None = Field(default=None, max_length=256)


class HouseProfilePayload(BaseModel):
    """Profil physique du logement (orientation solaire, sondes, ramonage, trémie, Tempo)."""

    model_config = ConfigDict(extra="ignore")

    solar_azimuth_deg: StrictInt | None = Field(default=None, ge=-180, le=180)
    solar_tilt_deg: StrictInt | None = Field(default=None, ge=0, le=90)
    sweeps_per_year_required: StrictInt | None = Field(default=None, ge=1, le=4)
    sweep_tonnage_warn_kg: NoBoolOptionalFloat = Field(default=None, ge=500.0, le=10000.0, allow_inf_nan=False)
    temp_sensor_mode: Literal["round", "floor", "schmitt", "fine"] | None = None
    temp_quant_offset_c: NoBoolOptionalFloat = Field(default=None, ge=-2.0, le=2.0, allow_inf_nan=False)
    hopper_capacity_kg: NoBoolOptionalFloat = Field(default=None, ge=5.0, le=500.0, allow_inf_nan=False)
    has_reserve_sensor: bool | StrictInt | None = None
    tempo_enabled: bool | StrictInt | None = None


class SecondaryHeatingProfilePayload(BaseModel):
    """Profil du chauffage secondaire (Gaz condensation par défaut, Fioul, PAC, Électrique, Aucun)."""

    model_config = ConfigDict(extra="ignore")

    energy_type: Literal["gas", "oil", "pac", "electric", "none"] | None = None
    subtype: StrictStr | None = Field(default=None, max_length=64)
    tariff_plan: StrictStr | None = Field(default=None, max_length=64)
    unit_price_eur: NoBoolOptionalFloat = Field(default=None, ge=0.0, le=10.0, allow_inf_nan=False)
    efficiency_or_cop: dict[str, NoBoolFloat] | None = None
    coverage_scope: Literal["shared", "whole_house", "unconnected_rooms", "none"] | None = None
    setback_temp_c: NoBoolOptionalFloat = Field(default=None, ge=5.0, le=25.0, allow_inf_nan=False)


NotificationCategoryLiteral = Literal[
    "tempo_red_eve",
    "predictive_warning",
    "stock_critical",
    "legal_deadline_30d",
    "advice_weather_mode",
    "advice_chrono",
    "advice_comfort_acoustic",
    "open_window_hint",
]


class NotificationPreferenceItem(BaseModel):
    """Préférence de routage d'une catégorie de notification."""

    model_config = ConfigDict(extra="ignore")

    category: NotificationCategoryLiteral
    push_enabled: bool | StrictInt
    ui_feed_enabled: bool | StrictInt = True
    cooldown_hours: StrictInt = Field(default=24, ge=1, le=720)


class NotificationPreferencesPayload(BaseModel):
    """Mise à jour groupée des préférences de routage des notifications."""

    model_config = ConfigDict(extra="ignore")

    preferences: list[NotificationPreferenceItem] = Field(..., min_length=1, max_length=32)


class AdvisorCardActionPayload(BaseModel):
    """Action utilisateur sur une carte conseil (Appliqué ou Ignoré 7 j)."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["applied", "dismissed"]
    notes: StrictStr | None = Field(default=None, max_length=500)


class AdvisorWhatIfPayload(BaseModel):
    """Paramètres de simulation interactive What-If."""

    model_config = ConfigDict(extra="ignore")

    setpoint_delta_c: NoBoolFloat = Field(default=0.0, ge=-5.0, le=5.0, allow_inf_nan=False)
    mode: Literal["chrono", "p0_continuous", "comfort_clima"] = "chrono"
    fan_front_speed: StrictInt = Field(default=8, ge=0, le=8)
    days: StrictInt = Field(default=30, ge=1, le=90)


class SecondaryOverridePayload(BaseModel):
    """Marquage manuel d'une journée assurée par le chauffage secondaire."""

    model_config = ConfigDict(extra="ignore")

    date_iso: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$", description="Date ISO AAAA-MM-JJ")
    secondary_override: StrictBool = True


class MaintenanceEventCreatePayload(BaseModel):
    """Enregistrement d'une intervention d'entretien ou de ramonage (carnet légal unifié)."""

    model_config = ConfigDict(extra="ignore")

    appliance_scope: Literal["stove", "secondary"] = "stove"
    event_type: Literal["brazier", "exchanger", "sweep", "annual_service", "pac_service", "part"]
    ts_utc: StrictInt | None = Field(default=None, ge=946684800, le=4102444800)
    cat_hours: NoBoolOptionalFloat = Field(default=None, ge=0.0, le=100000.0, allow_inf_nan=False)
    pro_name: StrictStr | None = Field(default=None, max_length=120)
    certificate_ref: StrictStr | None = Field(default=None, max_length=120)
    resets_baseline: bool | StrictInt | None = None
    notes: StrictStr | None = Field(default=None, max_length=500)


class TestConnectionPayload(BaseModel):
    """Paramètres de test de connectivité (Agua Cloud multi-marques, passerelle UART LAN ou simulation)."""

    __test__ = False
    model_config = ConfigDict(extra="ignore")

    comm_mode: Literal["simulation", "agua_cloud", "local_gateway"] = "agua_cloud"
    agua_brand: StrictStr | None = Field(default=None, max_length=128)
    agua_api_url: StrictStr | None = Field(default=None, max_length=512)
    agua_customer_code: StrictStr | None = Field(default=None, max_length=64)
    agua_brand_id: StrictStr | None = Field(default=None, max_length=64)
    agua_brand_header: StrictStr | None = Field(default=None, max_length=128)
    agua_login_api_url: StrictStr | None = Field(default=None, max_length=512)
    agua_email: StrictStr | None = Field(default=None, max_length=256)
    agua_password: StrictStr | None = Field(default=None, max_length=256)
    agua_id_device: StrictStr | None = Field(default=None, max_length=128)
    agua_id_product: StrictStr | None = Field(default=None, max_length=128)
    local_gateway_url: StrictStr | None = Field(default=None, max_length=512)


class SilenceActivatePayload(BaseModel):
    """Paramètres d'activation temporisée du mode Silence intelligent."""

    model_config = ConfigDict(extra="ignore")
    duration_hours: NoBoolFloat = Field(default=2.0, ge=0.1, le=24.0, description="Durée limitée du mode Silence ! en heures (défaut 2H)")


class SilenceDeactivatePayload(BaseModel):
    """Paramètres de désactivation du mode Silence avec éventuelles commandes de substitution."""

    model_config = ConfigDict(extra="ignore")
    override_commands: list[CommandPayload] | None = Field(
        default=None,
        description="Commandes optionnelles à appliquer lors de la désactivation (ex: nouvelle puissance ou ventilation)",
    )


class MatterWebhookPayload(BaseModel):
    """Commande interne transmise par le pont local Matter vers le backend FastAPI."""

    model_config = ConfigDict(extra="ignore")
    action: Literal["set_power", "set_temperature"] = Field(..., description="Action commandée: set_power ou set_temperature")
    state: Literal["ON", "OFF", "on", "off"] | None = Field(default=None, description="État cible: ON ou OFF")
    temperature: NoBoolOptionalFloat = Field(default=None, ge=7.0, le=80.0, description="Consigne de température en °C")


class TestWebhookPayload(BaseModel):
    """URL cible pour l'envoi d'une notification push/webhook de test."""

    __test__ = False
    model_config = ConfigDict(extra="ignore")
    webhook_url: str = Field(..., pattern=r"^https?://[a-zA-Z0-9_.-]+\.[a-zA-Z0-9_.-]+", description="URL de destination webhook / ntfy")


class ClientErrorPayload(BaseModel):
    """Rapport d'erreur JavaScript remonté par l'interface frontend."""

    model_config = ConfigDict(extra="ignore")
    severity: StrictStr = Field(default="ERROR", max_length=16, description="Niveau de sévérité du log")
    source: StrictStr = Field(default="FRONTEND", max_length=64, description="Composant émetteur de l'erreur")
    message: StrictStr = Field(default="Erreur interface", max_length=2000, description="Détail du message d'erreur")


class StoveSetPayload(BaseModel):
    """Consigne simplifiée de pilotage direct (puissance, température ou ventilation par zone)."""

    model_config = ConfigDict(extra="ignore")
    type: Literal["power", "temp", "fan"] = Field(..., description="Type de consigne: power, temp ou fan")
    zone: Literal["salon", "front", "sx", "dx"] | None = Field(default=None, description="Zone cible pour temp/fan: salon, front, sx ou dx")
    value: NoBoolFloat = Field(..., ge=-1e12, le=1e12, description="Valeur de consigne à appliquer")
    label: StrictStr | None = Field(default=None, description="Libellé optionnel (ex: OFF, PS)")


class PelletBatchRazPayload(BaseModel):
    """Réinitialisation du lot de granulés suivi par l'évaluateur de combustion."""

    model_config = ConfigDict(extra="ignore")
    pellet_brand: StrictStr | None = Field(
        default="Nouveau Lot Certifié A1",
        max_length=120,
        description="Nom ou certification du nouveau lot de granulés",
    )


class CalibrationStep1Payload(BaseModel):
    """Démarrage de l'assistant de calibration couplée (étape 1)."""

    model_config = ConfigDict(extra="ignore")
    mode: Literal["COMBINED_BOTH", "CONSUMPTION_ONLY", "COMBUSTION_ONLY"] = Field(
        default="COMBINED_BOTH",
        description="Mode de calibration couplée",
    )


class CalibrationStep3Payload(BaseModel):
    """Déclaration de la charge pesée étalon (étape 3 du wizard de calibration)."""

    model_config = ConfigDict(extra="ignore")
    weighed_bag_kg: NoBoolFloat = Field(
        default=15.0,
        ge=0.5,
        le=100.0,
        allow_inf_nan=False,
        description="Masse pesée du sac étalon en kg (0.5 à 100 kg)",
    )
    aspirated_priming_grams: NoBoolFloat = Field(
        default=0.0,
        ge=0.0,
        le=5000.0,
        allow_inf_nan=False,
        description="Masse de granulés aspirés lors de l'amorçage en grammes (0 à 5000 g)",
    )
