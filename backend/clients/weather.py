"""Service météo Open-Meteo (best_match AROME + ECMWF IFS, irradiance façade inclinée et cache TTL 10 min)."""
from datetime import datetime
import time
from typing import Any
from urllib.parse import urlencode

from database import db_log, get_sys_db

_HOURLY_FIELDS = (
    "temperature_2m",
    "relative_humidity_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "shortwave_radiation",
    "global_tilted_irradiance",
)
_DAILY_FIELDS = (
    "temperature_2m_min",
    "temperature_2m_max",
    "shortwave_radiation_sum",
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "sunshine_duration",
)


def _read_house_solar_geometry() -> tuple[int, int]:
    try:
        conn = get_sys_db()
        try:
            row = conn.execute(
                "SELECT solar_tilt_deg, solar_azimuth_deg FROM house_profile WHERE id = 1"
            ).fetchone()
            if row:
                return int(row["solar_tilt_deg"]), int(row["solar_azimuth_deg"])
        finally:
            conn.close()
    except Exception:
        return (90, 0)
    return (90, 0)


def _format_unix_dates(raw_times: list[Any]) -> list[str]:
    dates: list[str] = []
    for item in raw_times:
        if isinstance(item, (int, float)):
            dates.append(datetime.fromtimestamp(int(item)).strftime("%Y-%m-%d"))
        elif item is not None:
            dates.append(str(item)[:10])
    return dates


def _extract_future_daily_series(
    daily: dict[str, Any],
) -> tuple[list[float], list[float], list[float], list[str]]:
    raw_mins = daily.get("temperature_2m_min") or []
    raw_maxs = daily.get("temperature_2m_max") or []
    raw_dates = _format_unix_dates(daily.get("time") or [])
    start_idx = 2 if len(raw_mins) >= 9 and len(raw_maxs) >= 9 else 0

    mins: list[float] = []
    maxs: list[float] = []
    means: list[float] = []
    dates: list[str] = []
    limit = min(len(raw_mins), len(raw_maxs))
    for i in range(start_idx, limit):
        if raw_mins[i] is None or raw_maxs[i] is None:
            continue
        mn = float(raw_mins[i])
        mx = float(raw_maxs[i])
        mins.append(mn)
        maxs.append(mx)
        means.append(round((mn + mx) / 2.0, 1))
        if i < len(raw_dates):
            dates.append(raw_dates[i])
    return mins, maxs, means, dates


class WeatherService:
    """Client météo unique du conteneur via Open-Meteo (past_days=2, forecast_days=7, unixtime)."""

    CACHE_TTL_S = 600.0

    def __init__(self) -> None:
        self.last_weather: dict[str, Any] = {
            "weather_temp_ext": 10.7,
            "weather_humidity": 66.0,
            "weather_wind_kmh": 13.7,
            "weather_gusts_kmh": 21.0,
            "weather_solar_wm2": 0.0,
            "weather_solar_tilted_wm2": 0.0,
            "solar_tilt_deg": 90,
            "solar_azimuth_deg": 0,
            "forecast_daily_means": [7.0, 6.0, 8.0, 6.5, 6.5, 7.0, 7.5],
            "forecast_daily_mins": [3.5, 2.8, 4.2, 3.0, 3.1, 3.8, 4.0],
            "forecast_daily_maxs": [10.5, 9.2, 11.8, 10.0, 9.9, 10.2, 11.0],
            "forecast_daily_dates": [],
            "hourly": {},
            "daily": {},
            "last_update_epoch": 0,
        }
        self.last_fetch_ts: float = 0.0
        self.last_coords: tuple[str, str, int, int] = ("", "", 90, 0)

    def invalidate_cache(self) -> None:
        """Force le rafraîchissement au prochain appel (ex: changement d'orientation façade)."""
        self.last_fetch_ts = 0.0

    def build_forecast_params(
        self,
        lat: float,
        lon: float,
        tilt_deg: int = 90,
        azimuth_deg: int = 0,
    ) -> dict[str, Any]:
        """Construit les paramètres officiels Open-Meteo /v1/forecast (Lot 1)."""
        return {
            "latitude": lat,
            "longitude": lon,
            "past_days": 2,
            "forecast_days": 7,
            "timezone": "auto",
            "timeformat": "unixtime",
            "tilt": int(tilt_deg),
            "azimuth": int(azimuth_deg),
            "current": ",".join(_HOURLY_FIELDS),
            "hourly": ",".join(_HOURLY_FIELDS),
            "daily": ",".join(_DAILY_FIELDS),
        }

    def _parse_payload(
        self,
        payload: dict[str, Any],
        tilt_deg: int,
        azimuth_deg: int,
        now_ts: float,
    ) -> dict[str, Any]:
        cur = payload.get("current", {}) or {}
        daily = payload.get("daily", {}) or {}
        hourly = payload.get("hourly", {}) or {}
        mins, maxs, means, dates = _extract_future_daily_series(daily)
        prev = self.last_weather
        return {
            "weather_temp_ext": float(cur.get("temperature_2m", prev["weather_temp_ext"]) or prev["weather_temp_ext"]),
            "weather_humidity": float(cur.get("relative_humidity_2m", prev["weather_humidity"]) or prev["weather_humidity"]),
            "weather_wind_kmh": float(cur.get("wind_speed_10m", prev["weather_wind_kmh"]) or prev["weather_wind_kmh"]),
            "weather_gusts_kmh": float(cur.get("wind_gusts_10m", prev["weather_gusts_kmh"]) or 0.0),
            "weather_solar_wm2": float(cur.get("shortwave_radiation", prev["weather_solar_wm2"]) or 0.0),
            "weather_solar_tilted_wm2": float(cur.get("global_tilted_irradiance", prev["weather_solar_tilted_wm2"]) or 0.0),
            "solar_tilt_deg": tilt_deg,
            "solar_azimuth_deg": azimuth_deg,
            "forecast_daily_means": means or prev.get("forecast_daily_means", []),
            "forecast_daily_mins": mins or prev.get("forecast_daily_mins", []),
            "forecast_daily_maxs": maxs or prev.get("forecast_daily_maxs", []),
            "forecast_daily_dates": dates or prev.get("forecast_daily_dates", []),
            "hourly": hourly,
            "daily": daily,
            "last_update_epoch": int(now_ts),
        }

    async def fetch_current(self, lat: str, lon: str, force: bool = False) -> dict[str, Any]:
        """Récupère les observations et prévisions Open-Meteo (past_days=2, forecast_days=7)."""
        import clients as _clients_pkg

        now = time.time()
        tilt_deg, azimuth_deg = _read_house_solar_geometry()
        cache_key = (str(lat).strip(), str(lon).strip(), tilt_deg, azimuth_deg)
        if not force and cache_key == self.last_coords and (now - self.last_fetch_ts) < self.CACHE_TTL_S:
            return self.last_weather

        try:
            f_lat, f_lon = float(cache_key[0]), float(cache_key[1])
            if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0):
                return self.last_weather
        except (ValueError, TypeError):
            return self.last_weather

        params = self.build_forecast_params(f_lat, f_lon, tilt_deg=tilt_deg, azimuth_deg=azimuth_deg)
        url = f"https://api.open-meteo.com/v1/forecast?{urlencode(params)}"
        try:
            async with _clients_pkg.borrow_http_client(timeout=4.0) as client:
                resp = await client.get(url, timeout=4.0)
                resp.raise_for_status()
                self.last_weather = self._parse_payload(resp.json(), tilt_deg, azimuth_deg, now)
                self.last_fetch_ts = now
                self.last_coords = cache_key
        except Exception as exc:
            self.last_fetch_ts = now - (self.CACHE_TTL_S - 60.0)
            db_log("WARNING", "OPEN_METEO", f"Repli sur cache météo ({exc})")
        return self.last_weather


weather_service = WeatherService()
