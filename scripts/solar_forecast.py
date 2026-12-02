#!/usr/bin/env python3
"""
solar_forecast.py — Solar Production Forecasting for FranklinWH v4.0

Predicts how much solar energy will reach the battery today so the engine
can decide how much grid charging is needed (the "morning gap calculation").

IMPORTANT: Only the house array (Enphase, 6.96 kWp) feeds the battery.
The barn ground-mount (SolarEdge, 21.3 kWp) is on a separate meter and
does NOT contribute to battery charging. It only matters for aggregated
NEM2 billing, not for charging decisions.

Forecast sources (priority order):
  1. Open-Meteo API (free, no key, 10k calls/day) — hourly global
     tilted irradiance already corrected for tilt/azimuth, converted
     to estimated production via array kWp and system efficiency
  2. Weather-calibrated clear-sky model — uses local weather history
     from SQLite (weather_daily + weather_observations tables) to
     estimate production quality
  3. Learned profile fallback — system_profile.py historical averages

The gap calculation:
  target_kwh = capacity * target_soc%
  forecast_solar_to_battery = mode-aware (see below)
  gap = target_kwh - current_kwh - forecast_solar_to_battery - tou_drift
  morning_ceiling = current_kwh + max(0, gap)

Mode-aware solar model:
  - Non-export (TOU mode): Grid powers home, solar goes to battery directly.
    net_solar ≈ 85% of forecast (small losses for inverter/transients).
  - Export (SC mode): Solar powers home first, surplus charges battery.
    net_solar = sum(max(0, solar_hour - consumption_hour))

If gap <= 0: solar alone will fill the battery. Do NOT grid charge.
If gap > 0:  grid charge only this much, leaving room for free solar.

Part of the v4.0 Adaptive Decision Engine.
"""

import json
import logging
import os
import settings
import math
from datetime import datetime, timedelta, date
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict
from pathlib import Path

try:
    import urllib.request
    import urllib.error
    HAS_URLLIB = True
except ImportError:
    HAS_URLLIB = False

logger = logging.getLogger('solar_forecast')

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

OPEN_METEO_BASE_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_MIN_INTERVAL_SEC = 300   # 5 min between API calls (generous limit)
OPEN_METEO_SYSTEM_EFFICIENCY = 0.85 # Inverter + wiring + temperature derating
OPEN_METEO_TIMEOUT_SEC = 10         # per attempt (was 30: a stalled server ate the cycle)
# Fallback servers. api.open-meteo.com is geo-routed; when the nearest node
# stalls (Nov 2026: the US node accepted connections then never answered),
# Open-Meteo's other API servers answer the same /v1/forecast request when
# addressed as api.open-meteo.com. Their addresses are looked up at run time
# (no hardcoded IPs) and the certificate is still checked for
# api.open-meteo.com. Verified 2026-11-17: all four returned the forecast.
OPEN_METEO_FALLBACK_HOSTS = (
    'satellite-api.open-meteo.com',
    'ensemble-api.open-meteo.com',
    'air-quality-api.open-meteo.com',
    'archive-api.open-meteo.com',
)

FORECAST_CACHE_MAX_AGE_MIN = 60         # Re-fetch hourly
CALIBRATION_MIN_DAYS = 14               # Minimum paired data points

# Learned hourly calibration (v4.7.1). Forecast = Open-Meteo raw x factor per
# STANDARD-time hour, factor = actual / raw over the last 7 usable days. One
# step covers the site's level (inverter clipping, soiling, temperature) and
# its shape (terrain and tree shading), and follows the season as the sun path
# changes. Replaces weather-score x yesterday factors for Open-Meteo, which
# counted cloud twice: the raw forecast already includes cloud cover.
# Backtest Oct 8 - Nov 13 2026, error in solar left from 1 pm to peak:
# 1.76 -> 1.04 kWh (Oct), 1.35 -> 0.79 (Nov); whole day 3.1 -> 1.4 / 3.2 -> 1.6.
# 7 days beat 14 in November (the shade edge moves). Standard time, not clock
# time: at DST changes the clock moves an hour against the sun and the shade.
# Until 3 usable days exist (new installs) the weather calibration is used.
SHAPE_WINDOW_DAYS = 7
SHAPE_LOOKBACK_DAYS = 21                # how far back to look for usable days
SHAPE_MIN_DAYS = 3                      # fewer usable days -> weather calibration
SHAPE_MIN_DAY_KWH = 2.0                 # skip near-zero (storm) raw forecast days
SHAPE_MIN_HOUR_KWH = 0.2                # summed raw kWh needed per hour
SHAPE_CLAMP = (0.05, 3.0)

# LAST-RESORT fallbacks only (logged when used). Real values come from
# settings: the battery-charging array and site location in the store.
HOUSE_ARRAY_KWP = 6.96                  # 16x Hyundai 435W
HOUSE_ARRAY_TILT = 18                   # 4:12 roof pitch (~18.4°)
HOUSE_ARRAY_AZIMUTH = 0                 # Due south (180° true; 0=S, -90=E, 90=W)

DEFAULT_LATITUDE = 38.91
DEFAULT_LONGITUDE = -120.84

# Legacy sun schedule by month for ~39°N. Superseded by solar_day.py
# (computed sunrise/sunset + learned production offsets); kept only as a
# fallback if solar_day is unavailable.
SUN_SCHEDULE = {
    1: (7.3, 17.2), 2: (6.9, 17.8), 3: (7.2, 19.4),
    4: (6.4, 19.8), 5: (5.9, 20.3), 6: (5.7, 20.5),
    7: (5.9, 20.4), 8: (6.3, 19.9), 9: (6.7, 19.2),
    10: (7.1, 18.5), 11: (6.6, 17.1), 12: (7.1, 16.9),
}

# Clear-sky efficiency by month (fraction of nameplate kWp)
CLEAR_SKY_EFFICIENCY = {
    1: 0.48, 2: 0.55, 3: 0.65, 4: 0.75, 5: 0.82, 6: 0.85,
    7: 0.84, 8: 0.80, 9: 0.72, 10: 0.60, 11: 0.50, 12: 0.44,
}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ArrayConfig:
    """Solar array physical parameters."""
    name: str
    latitude: float
    longitude: float
    declination: int        # Tilt degrees
    azimuth: int            # 0=south, -90=east, 90=west
    kwp: float
    feeds_battery: bool = True

    def api_path(self) -> str:
        return f"{self.declination}/{self.azimuth}/{self.kwp}"


@dataclass
class HourlyForecast:
    """Single hour forecast."""
    hour: int
    watts: float
    watt_hours: float
    source: str = 'api'
    shape: float = 1.0      # learned hourly factor applied (1.0 = none)
    raw_wh: Optional[float] = None  # provider value before any calibration


@dataclass
class DayForecast:
    """Complete day forecast."""
    date: date
    hourly: List[HourlyForecast] = field(default_factory=list)
    total_kwh: float = 0.0
    source: str = 'unknown'
    calibration_factor: float = 1.0
    weather_score: float = -1.0
    raw_api_kwh: float = 0.0
    fetched_at: Optional[str] = None
    # Hour N means N:00-N+1:00. Entries cached before v4.7.1 are converted
    # on load (see from_dict); the field marks files already converted.
    hour_basis: str = 'start'
    temp_f: Dict[int, float] = field(default_factory=dict)  # forecast air temp by clock hour

    def mean_temp_f(self, from_hour: int, until_hour: int) -> Optional[float]:
        v = [t for h, t in self.temp_f.items() if from_hour <= h < until_hour]
        return sum(v) / len(v) if v else None

    def kwh_between(self, from_hour: int, until_hour: int) -> float:
        return sum(h.watt_hours / 1000.0 for h in self.hourly
                   if from_hour <= h.hour < until_hour)

    def remaining_kwh(self, until_hour: int = 17) -> float:
        return self.kwh_between(datetime.now().hour, until_hour)

    def to_dict(self) -> dict:
        return {
            'date': self.date.isoformat(),
            'total_kwh': round(self.total_kwh, 2),
            'raw_api_kwh': round(self.raw_api_kwh, 2),
            'source': self.source,
            'calibration_factor': round(self.calibration_factor, 3),
            'weather_score': round(self.weather_score, 3) if self.weather_score is not None and self.weather_score >= 0 else -1,
            'fetched_at': self.fetched_at,
            'hour_basis': self.hour_basis,
            **({'temp_f': {str(h): round(t, 1) for h, t in self.temp_f.items()}} if self.temp_f else {}),
            'hourly': [{'hour': h.hour, 'watts': round(h.watts, 1),
                        'watt_hours': round(h.watt_hours, 1), 'source': h.source,
                        **({'shape': round(h.shape, 3)} if h.shape != 1.0 else {}),
                        **({'raw_wh': round(h.raw_wh, 1)} if h.raw_wh is not None else {})}
                       for h in self.hourly],
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'DayForecast':
        hourly = [HourlyForecast(h['hour'], h['watts'], h['watt_hours'],
                                 h.get('source', 'cached'), h.get('shape', 1.0),
                                 h.get('raw_wh'))
                  for h in data.get('hourly', [])]
        basis = data.get('hour_basis')
        if basis is None:
            # Cached before v4.7.1. Open-Meteo entries held the preceding-hour
            # average under the END hour: move each back one hour. Other
            # sources (clear-sky) already used start-of-hour.
            if str(data.get('source', '')).startswith('open_meteo'):
                hourly = [HourlyForecast(h.hour - 1, h.watts, h.watt_hours, h.source, h.shape, h.raw_wh)
                          for h in hourly if h.hour >= 1]
            basis = 'start'
        return cls(
            date=date.fromisoformat(data['date']), hourly=hourly,
            total_kwh=data.get('total_kwh', 0),
            raw_api_kwh=data.get('raw_api_kwh', 0),
            source=data.get('source', 'cached'),
            calibration_factor=data.get('calibration_factor', 1.0),
            weather_score=data.get('weather_score') if data.get('weather_score') is not None else -1,
            fetched_at=data.get('fetched_at'),
            hour_basis=basis,
            temp_f={int(h): float(t) for h, t in (data.get('temp_f') or {}).items()},
        )


@dataclass
class MorningPlan:
    """The morning gap calculation result — primary output for the decision engine."""
    timestamp: str
    current_soc_pct: float
    target_soc_pct: float
    battery_capacity_kwh: float
    current_kwh: float
    target_kwh: float

    forecast_total_kwh: float
    forecast_remaining_kwh: float
    forecast_to_battery_kwh: float
    expected_consumption_kwh: float

    gap_kwh: float
    morning_ceiling_pct: float
    morning_ceiling_kwh: float

    forecast_source: str
    weather_score: float
    recommendation: str

    def to_dict(self) -> dict:
        return asdict(self)

    def to_log_str(self) -> str:
        return (f"Plan: solar_rem={self.forecast_remaining_kwh:.1f}kWh, "
                f"consumption={self.expected_consumption_kwh:.1f}kWh, "
                f"net_to_bat={self.forecast_to_battery_kwh:.1f}kWh, "
                f"gap={self.gap_kwh:.1f}kWh, "
                f"ceiling={self.morning_ceiling_pct:.0f}% "
                f"[{self.forecast_source}]")


# ---------------------------------------------------------------------------
# Default array configuration
# ---------------------------------------------------------------------------

def _charging_array() -> dict:
    """The battery-charging array from settings (store solar_arrays under store
    authority). Returns {} when it cannot be determined."""
    try:
        if settings.authority() == 'store':
            for a in settings._snap()['arrays']:
                if a.get('charges_battery') == 1:
                    return a
        else:
            import config_store
            rows = config_store.solar_arrays.battery_connected()
            if rows:
                return rows[0]
    except Exception:
        pass
    return {}


_fallback_warned = set()


def _warn_fallback(what: str, value):
    if what not in _fallback_warned:
        _fallback_warned.add(what)
        logger.warning(f"solar forecast: {what} not configured - using fallback {value}. "
                       f"Set it in the configuration review.")


def get_default_arrays() -> List[ArrayConfig]:
    """The battery-charging array for the forecast, entirely from settings
    (store under store authority). Module constants are last-resort fallbacks
    and are logged when used."""
    import solar_day
    lat, lon, loc_src = solar_day.location()
    if loc_src != 'settings':
        _warn_fallback('site location', f'{lat},{lon}')
    arr = _charging_array()
    kwp = settings.raw('FORECAST_HOUSE_KWP')
    if kwp in (None, '') and arr.get('capacity_kwp'):
        kwp = arr['capacity_kwp']
    if kwp in (None, ''):
        kwp = HOUSE_ARRAY_KWP
        _warn_fallback('battery-charging array DC size', kwp)
    tilt = settings.raw('FORECAST_HOUSE_TILT')
    if tilt in (None, ''):
        tilt = HOUSE_ARRAY_TILT
        _warn_fallback('array tilt', tilt)
    az = settings.raw('FORECAST_HOUSE_AZIMUTH')
    if az in (None, ''):
        az = HOUSE_ARRAY_AZIMUTH
        _warn_fallback('array azimuth', az)
    return [ArrayConfig(
        name=arr.get('array_id') or 'battery_array',
        latitude=lat, longitude=lon,
        declination=int(float(tilt)),
        azimuth=int(float(az)),
        kwp=float(kwp),
        feeds_battery=True,
    )]


# ---------------------------------------------------------------------------
# Open-Meteo API
# ---------------------------------------------------------------------------

class OpenMeteoAPI:
    """Open-Meteo solar forecast — free, no key, 10k calls/day.

    Returns global_tilted_irradiance (GTI) in W/m², already corrected for
    the configured tilt and azimuth. Conversion to estimated production:
      watts = gti_wm2 * array_kwp * system_efficiency
    Since GTI is normalized to 1000 W/m² at STC (same basis as kWp rating),
    the multiplication gives estimated real power output in kW, scaled to W.
    """

    def __init__(self, arrays: List[ArrayConfig]):
        self.arrays = [a for a in arrays if a.feeds_battery]
        self._last_fetch: Optional[datetime] = None

    def _build_url(self, array: ArrayConfig) -> str:
        return (
            f"{OPEN_METEO_BASE_URL}"
            f"?latitude={array.latitude}&longitude={array.longitude}"
            f"&hourly=global_tilted_irradiance,temperature_2m&temperature_unit=fahrenheit"
            f"&tilt={array.declination}&azimuth={array.azimuth}"
            f"&forecast_days=2"
            f"&timezone=auto"
        )

    @staticmethod
    def _get_via(ip: str, host: str, path: str) -> dict:
        """GET https://host/path, but connect to `ip` (SNI, Host header and
        certificate check all stay `host`)."""
        import http.client, socket, ssl

        class _Conn(http.client.HTTPSConnection):
            def connect(self_inner):
                sock = socket.create_connection((ip, 443), self_inner.timeout)
                self_inner.sock = self_inner._context.wrap_socket(sock, server_hostname=host)

        conn = _Conn(host, 443, timeout=OPEN_METEO_TIMEOUT_SEC,
                     context=ssl.create_default_context())
        try:
            conn.request('GET', path, headers={'Accept': 'application/json',
                                               'User-Agent': 'FranklinWH-Automation/4.7'})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise urllib.error.HTTPError(f"https://{host}{path}", resp.status,
                                             resp.reason, resp.headers, None)
            return json.loads(body.decode())
        finally:
            conn.close()

    def _get_json(self, url: str) -> dict:
        """Fetch from api.open-meteo.com; on a timeout, connection failure or
        5xx, retry through Open-Meteo's other servers. Raises the first error
        if every server fails."""
        import socket
        from urllib.parse import urlsplit
        req = urllib.request.Request(url)
        req.add_header('Accept', 'application/json')
        req.add_header('User-Agent', 'FranklinWH-Automation/4.7')
        try:
            with urllib.request.urlopen(req, timeout=OPEN_METEO_TIMEOUT_SEC) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise          # bad request / rate limit: other servers won't help
            first = e
        except Exception as e:  # timeout, TLS stall, connection refused, DNS
            first = e
        parts = urlsplit(url)
        host = parts.hostname
        path = parts.path + ('?' + parts.query if parts.query else '')
        for fb in OPEN_METEO_FALLBACK_HOSTS:
            try:
                ip = socket.getaddrinfo(fb, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            except Exception:
                continue
            try:
                data = self._get_via(ip, host, path)
                logger.warning(f"Open-Meteo: primary failed ({first}); "
                               f"served by fallback {fb} ({ip})")
                return data
            except Exception as e:
                logger.debug(f"Open-Meteo fallback {fb} ({ip}) failed: {e}")
        raise first

    def fetch(self) -> Optional[Dict[str, DayForecast]]:
        if not HAS_URLLIB or not self.arrays:
            return None

        # Rate limit
        if self._last_fetch:
            elapsed = (datetime.now() - self._last_fetch).total_seconds()
            if elapsed < OPEN_METEO_MIN_INTERVAL_SEC:
                logger.debug(f"Rate limit: {elapsed:.0f}s < {OPEN_METEO_MIN_INTERVAL_SEC}s")
                return None

        # Open-Meteo supports one location per call; sum across arrays
        combined_gti: Dict[str, Dict[int, float]] = {}  # date -> {hour: gti_sum}
        temps: Dict[str, Dict[int, float]] = {}  # date -> {hour: °F}, instantaneous (no shift)
        any_success = False

        for array in self.arrays:
            url = self._build_url(array)
            logger.info(f"Open-Meteo: {array.name} ({array.kwp}kWp) → {url}")

            try:
                data = self._get_json(url)
                self._last_fetch = datetime.now()

                if not data or 'hourly' not in data:
                    logger.warning("Open-Meteo: no hourly data in response")
                    continue

                hourly = data['hourly']
                times = hourly.get('time', [])
                gti_values = hourly.get('global_tilted_irradiance', [])

                if not times or not gti_values or len(times) != len(gti_values):
                    logger.warning("Open-Meteo: mismatched time/GTI arrays")
                    continue

                any_success = True

                # Air temperature (instant value at the stamp), first array only:
                # feeds the engine's peak-need forecast (heating/cooling load).
                if not temps:
                    for ts_str, tf in zip(times, hourly.get('temperature_2m', []) or []):
                        if tf is None:
                            continue
                        try:
                            t0 = datetime.fromisoformat(ts_str)
                            temps.setdefault(t0.strftime('%Y-%m-%d'), {})[t0.hour] = float(tf)
                        except (ValueError, TypeError):
                            continue

                for ts_str, gti in zip(times, gti_values):
                    try:
                        # Open-Meteo radiation is a PRECEDING-hour mean: the
                        # value stamped 13:00 covers 12:00-13:00. File it under
                        # the hour it covers (before v4.7.1 the whole forecast
                        # ran an hour late, overstating late-afternoon solar).
                        ts = datetime.fromisoformat(ts_str) - timedelta(hours=1)
                        dk = ts.strftime('%Y-%m-%d')
                        h = ts.hour
                        # Convert GTI (W/m²) to estimated watts for this array
                        # kWp is rated at 1000 W/m² STC, so: watts = gti * kwp * efficiency
                        watts = max(0.0, float(gti)) * array.kwp * OPEN_METEO_SYSTEM_EFFICIENCY
                        combined_gti.setdefault(dk, {}).setdefault(h, 0.0)
                        combined_gti[dk][h] += watts
                    except (ValueError, TypeError):
                        continue

            except urllib.error.HTTPError as e:
                logger.warning(f"Open-Meteo HTTP {e.code}: {e.reason}")
            except Exception as e:
                logger.error(f"Open-Meteo error: {e}")

        if not any_success:
            return None

        # Build DayForecast objects
        forecasts = {}
        now_str = datetime.now().isoformat()
        today_key = date.today().isoformat()
        for dk in sorted(combined_gti.keys()):
            # The preceding-hour fix moves the response's first stamp (00:00)
            # to 23:00 the day before. Never return a past day: it would
            # overwrite that day's cached forecast, which the learned
            # calibration needs.
            if dk < today_key:
                continue
            hourly = []
            for hour in range(24):
                watts = combined_gti[dk].get(hour, 0.0)
                # For hourly data, watts avg over 1 hour = watt_hours
                hourly.append(HourlyForecast(
                    hour=hour, watts=round(watts, 1),
                    watt_hours=round(watts, 1), source='api',
                    raw_wh=round(watts, 1),
                ))

            dt = datetime.strptime(dk, '%Y-%m-%d').date()
            total_kwh = sum(h.watt_hours for h in hourly) / 1000.0
            forecasts[dk] = DayForecast(
                date=dt, hourly=hourly,
                total_kwh=round(total_kwh, 2),
                raw_api_kwh=round(total_kwh, 2),
                source='open_meteo',
                fetched_at=now_str,
                temp_f=temps.get(dk, {}),
            )

        today_kwh = forecasts.get(date.today().isoformat(), DayForecast(date=date.today())).total_kwh
        logger.info(f"Open-Meteo: {len(forecasts)} days, today={today_kwh:.1f} kWh")
        return forecasts


# ---------------------------------------------------------------------------
# Weather Calibration
# ---------------------------------------------------------------------------

class WeatherCalibration:
    """Adjusts forecasts using local weather observations.

    Weather data sources (all from SQLite via db module):
      1. weather_daily table — long-term daily aggregates (imported history + live)
      2. weather_observations table — 15-minute readings from collect_weather_db.py,
         aggregated into daily summaries for recent days
      3. Weather Underground API — live current conditions for "today" (fallback)

    Any user with WEATHER_ENABLED=true and a WU API key will start building
    history immediately via collect_weather_db.py. After 14 days of paired
    weather + solar data, the calibration model activates automatically.

    Users without WU still get Open-Meteo API (which has its own weather
    model) — the calibration just adds local fine-tuning on top.
    """

    def __init__(self, house_kwp: float = HOUSE_ARRAY_KWP,
                 wu_station_id: str = None, wu_api_key: str = None,
                 db_module=None):
        self._db = db_module                        # db.py module (required source)
        self.wu_station_id = wu_station_id or settings.raw('WEATHER_STATION_ID', '')
        self.wu_api_key = wu_api_key or os.getenv('WEATHER_API_KEY', '')
        self.house_kwp = house_kwp
        self._weather: Dict[str, dict] = {}
        self._model: Optional[dict] = None

    def load_weather(self) -> int:
        """Load weather from SQLite database.

        Sources: weather_daily table (long-term history),
        then weather_observations for recent days to fill gaps.
        Requires db module — fails visibly if unavailable.
        """
        if not self._db:
            logger.warning("Weather: no db module — calibration disabled")
            return 0

        count = 0

        # Source 1: weather_daily table (all historical data)
        count += self._load_daily_from_db()

        # Source 2: weather_observations (recent, overrides stale daily rows)
        count_obs = self._load_observations_from_db()
        if count_obs > 0:
            logger.info(f"Weather observations (DB): {count_obs} days aggregated")

        logger.info(f"Weather: {len(self._weather)} total days loaded")
        return len(self._weather)

    def _load_daily_from_db(self) -> int:
        """Load from weather_daily SQLite table."""
        if not self._db:
            return 0
        try:
            rows = self._db.get_weather_daily_all()
            count = 0
            for row in rows:
                d = row.get('date', '').strip()
                if not d:
                    continue
                self._weather[d] = {
                    'temp_high': row.get('temp_high') or 0,
                    'temp_low': row.get('temp_low') or 0,
                    'humidity_avg': row.get('humidity_avg') or 0,
                    'precip_total': row.get('precip_total') or 0,
                    'pressure_max': row.get('pressure_max') or 0,
                    'source': 'weather_daily_db',
                }
                count += 1
            if count > 0:
                logger.info(f"weather_daily (DB): {count} days")
            return count
        except Exception as e:
            logger.error(f"weather_daily DB error: {e}")
            return 0

    def _load_observations_from_db(self) -> int:
        """Load recent weather_observations from DB, aggregate to daily.

        Only overrides dates not already covered by weather_daily,
        or recent dates where observations may be more current.
        """
        if not self._db:
            return 0
        try:
            recent_start = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
            today = datetime.now().strftime('%Y-%m-%d')
            new_days = 0
            d = datetime.strptime(recent_start, '%Y-%m-%d')
            end = datetime.strptime(today, '%Y-%m-%d')
            while d <= end:
                date_str = d.strftime('%Y-%m-%d')
                agg = self._db.get_weather_observations_daily_agg(date_str)
                if agg and agg.get('observation_count', 0) > 0:
                    daily = {
                        'temp_high': agg.get('temp_high') or 0,
                        'temp_low': agg.get('temp_low') or 0,
                        'humidity_avg': agg.get('humidity_avg') or 0,
                        'precip_total': agg.get('precip_total') or 0,
                        'pressure_max': agg.get('pressure_max') or 0,
                        'source': 'weather_observations_db',
                    }
                    if date_str not in self._weather or self._weather[date_str].get('source') != 'weather_daily_db':
                        self._weather[date_str] = daily
                        new_days += 1
                d += timedelta(days=1)
            return new_days
        except Exception as e:
            logger.error(f"weather_observations DB error: {e}")
            return 0

    def weather_score(self, weather: dict = None, date_str: str = None) -> float:
        """Weather conditions → 0.0-1.0 solar quality score."""
        if weather is None and date_str:
            weather = self._weather.get(date_str)
        if weather is None:
            return 0.5

        humidity = weather.get('humidity_avg', 50)
        precip = weather.get('precip_total', 0)
        temp_high = weather.get('temp_high', 60)
        temp_low = weather.get('temp_low', 40)
        pressure = weather.get('pressure_max', 30.0)

        # Humidity: low=clear, high=cloudy
        f_hum = max(0.15, 1.0 - 0.85 * max(0, humidity - 40) / 55.0) if humidity > 40 else 1.0

        # Precipitation: any rain = significant clouds
        if precip <= 0:
            f_precip = 1.0
        elif precip < 0.05:
            f_precip = 0.75
        elif precip < 0.2:
            f_precip = 0.5
        elif precip < 0.5:
            f_precip = 0.3
        else:
            f_precip = 0.15

        # Temp range: wide=clear (sun heats day, radiative cooling at night)
        temp_range = temp_high - temp_low
        if temp_range >= 25:
            f_temp = 1.0
        elif temp_range >= 18:
            f_temp = 0.85
        elif temp_range >= 12:
            f_temp = 0.6
        elif temp_range >= 6:
            f_temp = 0.4
        else:
            f_temp = 0.2

        # Barometric pressure: high=clear, low=storm
        if pressure >= 30.20:
            f_pres = 1.0
        elif pressure >= 30.00:
            f_pres = 0.85
        elif pressure >= 29.80:
            f_pres = 0.55
        else:
            f_pres = 0.25

        score = 0.35 * f_hum + 0.30 * f_precip + 0.20 * f_temp + 0.15 * f_pres
        return max(0.05, min(1.0, score))

    def build_model(self, solar_daily: List[dict]) -> Optional[dict]:
        """Build calibration from paired weather + house solar production data."""
        pairs = []
        for entry in solar_daily:
            d = entry.get('date', '')
            kwh = entry.get('kwh', 0)
            if d not in self._weather or kwh < 0.3:
                continue
            dt = datetime.strptime(d, '%Y-%m-%d').date()
            clear_sky = self._clear_sky_kwh(dt)
            if clear_sky < 0.5:
                continue
            ws = self.weather_score(self._weather[d])
            pairs.append({
                'weather_score': ws,
                'production_ratio': min(kwh / clear_sky, 1.5),
            })

        if len(pairs) < CALIBRATION_MIN_DAYS:
            logger.info(f"Calibration: {len(pairs)}/{CALIBRATION_MIN_DAYS} paired days (insufficient)")
            return None

        # Linear regression: production_ratio = slope * weather_score + intercept
        n = len(pairs)
        sx = sum(p['weather_score'] for p in pairs)
        sy = sum(p['production_ratio'] for p in pairs)
        sxy = sum(p['weather_score'] * p['production_ratio'] for p in pairs)
        sx2 = sum(p['weather_score'] ** 2 for p in pairs)
        denom = n * sx2 - sx ** 2

        if abs(denom) < 1e-10:
            slope, intercept = 0.0, sy / n
        else:
            slope = (n * sxy - sx * sy) / denom
            intercept = (sy - slope * sx) / n

        y_mean = sy / n
        ss_tot = sum((p['production_ratio'] - y_mean) ** 2 for p in pairs)
        ss_res = sum((p['production_ratio'] - (slope * p['weather_score'] + intercept)) ** 2 for p in pairs)
        r2 = 1 - (ss_res / ss_tot) if ss_tot > 0 else 0

        self._model = {'slope': round(slope, 4), 'intercept': round(intercept, 4),
                       'r_squared': round(r2, 4), 'samples': n}
        logger.info(f"Calibration: ratio = {slope:.3f}*score + {intercept:.3f} (R²={r2:.3f}, n={n})")
        return self._model

    def correction_factor(self, weather: dict = None, date_str: str = None) -> float:
        """Get production correction factor for given weather conditions."""
        ws = self.weather_score(weather, date_str)
        if self._model:
            factor = self._model['slope'] * ws + self._model['intercept']
        else:
            factor = ws  # No model — raw weather score as rough proxy
        return max(0.05, min(1.5, factor))

    def _clear_sky_kwh(self, dt: date) -> float:
        """Clear-sky kWh budget for the house array (south-facing baseline)."""
        month = dt.month
        eff = CLEAR_SKY_EFFICIENCY.get(month, 0.65)
        try:
            import solar_day
            sunrise, sunset = solar_day.sun_times(dt)
        except Exception:
            sunrise, sunset = SUN_SCHEDULE.get(month, (7.0, 18.0))
        return self.house_kwp * eff * (sunset - sunrise)

    def get_today_weather(self) -> Optional[dict]:
        """Get today's weather — from loaded data, DB observations, or live WU API."""
        today = datetime.now().strftime('%Y-%m-%d')

        # Check loaded data first
        if today in self._weather:
            return self._weather[today]

        # Try DB observations for today (partial day aggregate)
        if self._db:
            try:
                agg = self._db.get_weather_observations_daily_agg(today)
                if agg and agg.get('observation_count', 0) > 0:
                    daily = {
                        'temp_high': agg.get('temp_high') or 60,
                        'temp_low': agg.get('temp_low') or 40,
                        'humidity_avg': agg.get('humidity_avg') or 50,
                        'precip_total': agg.get('precip_total') or 0,
                        'pressure_max': agg.get('pressure_max') or 30.0,
                        'source': 'weather_observations_db',
                    }
                    self._weather[today] = daily
                    return daily
            except Exception as e:
                logger.debug(f"DB today weather: {e}")

        # Try live WU API if configured
        if self.wu_station_id and self.wu_api_key and HAS_URLLIB:
            live = self._fetch_wu_current()
            if live:
                self._weather[today] = live
                return live

        return None

    def _fetch_wu_current(self) -> Optional[dict]:
        """Fetch current conditions from Weather Underground API.

        Uses the same API endpoint as collect_weather_db.py.
        Returns a daily-summary-format dict for weather_score().
        """
        try:
            url = (f"https://api.weather.com/v2/pws/observations/current"
                   f"?stationId={self.wu_station_id}&format=json&units=e"
                   f"&apiKey={self.wu_api_key}")
            req = urllib.request.Request(url)
            req.add_header('User-Agent', 'FranklinWH-Automation/4.1')

            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())

            obs_list = data.get('observations', [])
            if not obs_list:
                return None

            obs = obs_list[0]
            imp = obs.get('imperial', {})

            # Build a partial daily summary from current conditions
            # Not as good as end-of-day aggregates, but usable for scoring
            temp = imp.get('temp', 60)
            return {
                'temp_high': temp,              # Current temp as proxy for high
                'temp_low': temp - 10,          # Rough estimate
                'humidity_avg': obs.get('humidity', 50),
                'precip_total': imp.get('precipTotal', 0) or 0,
                'pressure_max': imp.get('pressure', 30.0) or 30.0,
                'source': 'wu_live',
            }
        except Exception as e:
            logger.debug(f"WU API fetch: {e}")
            return None


# ---------------------------------------------------------------------------
# Clear-Sky Fallback
# ---------------------------------------------------------------------------

class ClearSkyFallback:
    """Hourly clear-sky estimate for when the API is unavailable."""

    def __init__(self, kwp: float = HOUSE_ARRAY_KWP):
        self.kwp = kwp

    def estimate(self, dt: date = None) -> DayForecast:
        if dt is None:
            dt = date.today()
        month = dt.month
        eff = CLEAR_SKY_EFFICIENCY.get(month, 0.65)
        # Shape: this install's learned production window for the date.
        # Energy: the astronomical-day budget (same basis as calibration).
        try:
            import solar_day
            astro_rise, astro_set = solar_day.sun_times(dt)
            sd = solar_day.solar_day(dt)
            sunrise, sunset = sd.start, sd.end
            budget_scale = (astro_set - astro_rise) / max(0.5, sunset - sunrise)
        except Exception:
            sunrise, sunset = SUN_SCHEDULE.get(month, (7.0, 18.0))
            budget_scale = 1.0
        solar_noon = (sunrise + sunset) / 2.0
        half_day = (sunset - sunrise) / 2.0

        hourly = []
        for hour in range(24):
            h_mid = hour + 0.5
            if h_mid < sunrise or h_mid > sunset or half_day <= 0:
                watts = 0.0
            else:
                x = (h_mid - solar_noon) / half_day
                watts = (self.kwp * 1000.0 * eff * budget_scale
                         * max(0, math.cos(x * math.pi / 2.0))) if abs(x) < 1.0 else 0.0

            hourly.append(HourlyForecast(hour=hour, watts=max(0, watts),
                                         watt_hours=max(0, watts), source='clear_sky'))

        total = sum(h.watt_hours for h in hourly) / 1000.0
        return DayForecast(date=dt, hourly=hourly, total_kwh=round(total, 2),
                           raw_api_kwh=round(total, 2), source='clear_sky',
                           fetched_at=datetime.now().isoformat())


# ---------------------------------------------------------------------------
# Main Engine
# ---------------------------------------------------------------------------

class SolarForecastEngine:
    """Combines all forecast sources. Main interface for adaptive_engine.py.

    All forecasts are for the HOUSE ARRAY ONLY (battery-connected).
    """

    def __init__(self, arrays: List[ArrayConfig] = None,
                 cache_dir: str = None, solar_profile=None,
                 db_module=None):
        self.arrays = arrays or get_default_arrays()
        self.cache_dir = cache_dir or os.getenv('DATA_DIR', '/app/data')
        self.solar_profile = solar_profile

        self._api = OpenMeteoAPI(self.arrays)
        self._calibration = WeatherCalibration(
            house_kwp=self.arrays[0].kwp if self.arrays else HOUSE_ARRAY_KWP,
            db_module=db_module,
        )
        self._clear_sky = ClearSkyFallback(self.arrays[0].kwp if self.arrays else HOUSE_ARRAY_KWP)
        self._cache: Dict[str, DayForecast] = {}
        self._initialized = False

    def initialize(self):
        if self._initialized:
            return
        if self._calibration._db:
            self._calibration.load_weather()
        if self.solar_profile and hasattr(self.solar_profile, 'solar'):
            recent = getattr(self.solar_profile.solar, 'recent_daily_kwh', [])
            if recent:
                self._calibration.build_model(recent)
        self._load_cache()
        self._initialized = True

    def get_today_forecast(self, force_refresh: bool = False) -> DayForecast:
        if not self._initialized:
            self.initialize()

        today_str = date.today().isoformat()

        # Check cache
        cached = self._cache.get(today_str)
        if cached and cached.fetched_at and not force_refresh:
            try:
                age = (datetime.now() - datetime.fromisoformat(cached.fetched_at)).total_seconds() / 60
                if age < FORECAST_CACHE_MAX_AGE_MIN and cached.source.startswith('open_meteo'):
                    return cached
            except (ValueError, TypeError):
                pass

        # Try API
        api_result = self._api.fetch()
        if api_result and today_str in api_result:
            forecast = api_result[today_str]
            if self._apply_learned(forecast):
                self._set_weather_score(forecast)
            else:
                self._apply_calibration(forecast)     # new install: not enough history
            # Later days too (CT plans overnight drains from tomorrow's total)
            for dk, fc in api_result.items():
                if dk > today_str:
                    self._apply_learned(fc)
            self._cache.update(api_result)
            self._save_cache()
            return forecast

        # Return cached even if stale (API down). Re-applying the learned
        # factors is idempotent (they work from raw_wh), so a day cached by
        # the previous day's 2-day fetch gets today's factors here.
        if cached:
            if cached.source.startswith('open_meteo'):
                self._apply_learned(cached)
            return cached

        # Fallback: calibrated clear-sky
        forecast = self._clear_sky.estimate()
        self._apply_calibration(forecast)
        if forecast.source == 'clear_sky':
            forecast.source = 'clear_sky+calibrated' if forecast.weather_score >= 0 else 'clear_sky'

        # Last resort: profile
        if forecast.weather_score < 0 and self.solar_profile:
            sp = getattr(self.solar_profile, 'solar', None)
            if sp and hasattr(sp, 'forecast_remaining_kwh'):
                rem = sp.forecast_remaining_kwh()
                if rem > 0:
                    forecast.total_kwh = rem
                    forecast.source = 'profile_fallback'

        self._cache[today_str] = forecast
        return forecast

    def _apply_calibration(self, forecast: DayForecast):
        """Apply weather calibration to a forecast, then correct with actual data.

        Two-layer calibration:
          1. Weather model: correction_factor from weather_score regression
          2. Yesterday actual: compare yesterday's Enphase actual production
             to yesterday's calibrated forecast. If we over- or under-predicted
             yesterday, apply that ratio as a secondary correction today.

        Layer 2 is the key improvement: the weather model maps weather conditions
        to a production ratio vs clear-sky, but then applies that ratio to API
        raw values (a different baseline). This creates hourly shape distortion.
        The yesterday-actual correction compensates: if yesterday we predicted
        19 kWh but actual was 20.4 kWh, today's forecast gets scaled up by 1.07.

        The correction is bounded [0.7, 1.8] and only applies when yesterday
        had meaningful production (>5 kWh) and a valid cached forecast.
        """
        weather = self._calibration.get_today_weather()
        if not weather:
            return

        ws = self._calibration.weather_score(weather)
        correction = self._calibration.correction_factor(weather)
        forecast.weather_score = ws
        forecast.calibration_factor = correction

        for h in forecast.hourly:
            h.watts *= correction
            h.watt_hours *= correction
            h.source = 'calibrated'
        forecast.total_kwh = round(forecast.raw_api_kwh * correction, 2)

        # --- Layer 2: Yesterday actual vs forecast correction ---
        yesterday_factor = self._yesterday_correction_factor()
        if yesterday_factor != 1.0:
            for h in forecast.hourly:
                h.watts *= yesterday_factor
                h.watt_hours *= yesterday_factor
                h.source = 'calibrated+actual'
            forecast.total_kwh = round(forecast.total_kwh * yesterday_factor, 2)
            forecast.calibration_factor = round(correction * yesterday_factor, 4)
            logger.info(
                f"Calibration: weather={correction:.3f} × yesterday={yesterday_factor:.3f} "
                f"= {forecast.calibration_factor:.3f}, total={forecast.total_kwh:.1f}kWh"
            )

    # --- Hourly shape correction (site shading) ---

    @staticmethod
    def _dst_offset(day: date) -> int:
        """1 if local clock time is DST on this day, else 0."""
        import time
        noon = datetime(day.year, day.month, day.day, 12)
        return 1 if time.localtime(time.mktime(noon.timetuple())).tm_isdst > 0 else 0

    @staticmethod
    def _raw_hourly(fc: 'DayForecast') -> Dict[int, float]:
        """A cached day's provider forecast kWh by start-hour, before calibration.

        Uses raw_wh where stored (v4.7.1+). Older entries are reconstructed:
        stored value / (shape factor x day calibration factor)."""
        out: Dict[int, float] = {}
        cf = fc.calibration_factor if fc.calibration_factor and fc.calibration_factor > 0 else 1.0
        for h in fc.hourly:
            if h.raw_wh is not None:
                kwh = h.raw_wh / 1000.0
            else:
                kwh = h.watt_hours / 1000.0
                if h.shape and h.shape > 0:
                    kwh /= h.shape
                kwh /= cf
            if 0 <= h.hour < 24:
                out[h.hour] = out.get(h.hour, 0.0) + kwh
        return out

    def _actual_hourly(self, start: date, end: date) -> Dict[str, Dict[int, float]]:
        """Actual battery-array production, kWh by day and clock hour.

        Enphase inverter totals where present, else the battery system's own
        solar reading (system_readings.solar_kw), so non-Enphase installs work.
        Only hours with at least 6 samples are kept.
        """
        import sqlite3
        out: Dict[str, Dict[int, float]] = {}
        try:
            conn = sqlite3.connect(os.path.join(self.cache_dir, 'franklin.db'), timeout=10)
            lo, hi = start.isoformat(), end.isoformat()
            # Range on the raw timestamp so the index is used (see yesterday factor)
            sources = (
                ("SELECT timestamp, inverter_sum_w / 1000.0 FROM enphase_readings "
                 "WHERE timestamp >= ? AND timestamp < ?"),
                ("SELECT timestamp, solar_kw FROM system_readings "
                 "WHERE timestamp >= ? AND timestamp < ?"),
            )
            for sql in sources:
                acc: Dict[str, Dict[int, list]] = {}
                try:
                    for ts, kw in conn.execute(sql, (lo, hi)):
                        if not ts or len(ts) < 13:
                            continue
                        acc.setdefault(ts[:10], {}).setdefault(int(ts[11:13]), []).append(max(0.0, kw or 0.0))
                except sqlite3.Error:
                    continue
                if acc:
                    for d, hours in acc.items():
                        out[d] = {h: sum(v) / len(v) for h, v in hours.items() if len(v) >= 6}
                    break
            conn.close()
        except Exception as e:
            logger.debug(f"Learned calibration: actual query failed: {e}")
        return out

    def _learned_factors(self, today: date):
        """Per standard-time hour: actual / raw over recent usable days.

        Returns (factors, level, n_days); factors is {} when there are fewer
        than SHAPE_MIN_DAYS usable days. `level` (total actual / total raw)
        covers hours too thin to learn on their own. Cached per run."""
        key = today.isoformat()
        memo = getattr(self, '_learned_memo', None)
        if memo and memo[0] == key:
            return memo[1]
        start = today - timedelta(days=SHAPE_LOOKBACK_DAYS)
        actual = self._actual_hourly(start, today)
        usable = []
        d = today - timedelta(days=1)
        while d >= start and len(usable) < SHAPE_WINDOW_DAYS:
            ds = d.isoformat()
            fc = self._cache.get(ds)
            act = actual.get(ds)
            # Only the day's own same-day Open-Meteo forecast, and complete actuals
            if (fc and fc.source.startswith('open_meteo') and (fc.fetched_at or '')[:10] == ds
                    and act and len(act) >= 20):
                raw = self._raw_hourly(fc)
                if sum(raw.values()) >= SHAPE_MIN_DAY_KWH:
                    usable.append((d, raw, act))
            d -= timedelta(days=1)
        result = ({}, 1.0, len(usable))
        if len(usable) >= SHAPE_MIN_DAYS:
            factors: Dict[int, float] = {}
            ta = tp = 0.0
            for s_ in range(24):
                a = p = 0.0
                for day, raw, act in usable:
                    h = s_ + self._dst_offset(day)
                    a += act.get(h, 0.0)
                    p += raw.get(h, 0.0)
                ta += a
                tp += p
                if p >= SHAPE_MIN_HOUR_KWH:
                    factors[s_] = max(SHAPE_CLAMP[0], min(SHAPE_CLAMP[1], a / p))
            level = max(SHAPE_CLAMP[0], min(SHAPE_CLAMP[1], ta / tp)) if tp > 0 else 1.0
            result = (factors, level, len(usable))
        self._learned_memo = (key, result)
        return result

    def _apply_learned(self, forecast: 'DayForecast') -> bool:
        """Set each hour to raw x learned factor. Idempotent (works from raw_wh).
        Returns False, changing nothing, when there isn't enough history."""
        try:
            factors, level, n = self._learned_factors(date.today())
        except Exception as e:
            logger.warning(f"Learned calibration skipped: {e}")
            return False
        if not factors:
            logger.info(f"Learned calibration: {n} usable day(s), need {SHAPE_MIN_DAYS} "
                        f"- using weather calibration")
            return False
        off = self._dst_offset(forecast.date)
        raw_total = 0.0
        for h in forecast.hourly:
            base = h.raw_wh if h.raw_wh is not None else h.watt_hours
            if h.raw_wh is None:
                h.raw_wh = base
            raw_total += base
            f = factors.get(h.hour - off, level)
            h.watts = base * f
            h.watt_hours = base * f
            h.shape = f
            h.source = 'api+learned'
        forecast.total_kwh = round(sum(h.watt_hours for h in forecast.hourly) / 1000.0, 2)
        forecast.raw_api_kwh = round(raw_total / 1000.0, 2)
        forecast.calibration_factor = round(forecast.total_kwh / forecast.raw_api_kwh, 4) if raw_total > 0 else 1.0
        shown = {f"{s_ + off:02d}": round(v, 2) for s_, v in sorted(factors.items())}
        logger.info(f"Learned calibration ({n}d) {forecast.date}: raw {forecast.raw_api_kwh:.1f} -> "
                    f"{forecast.total_kwh:.1f} kWh, level {level:.2f}, clock-hour factors {shown}")
        return True

    def _set_weather_score(self, forecast: 'DayForecast'):
        """Weather score only (confidence input for CT); no production scaling."""
        try:
            weather = self._calibration.get_today_weather()
            if weather:
                forecast.weather_score = self._calibration.weather_score(weather)
        except Exception as e:
            logger.debug(f"Weather score unavailable: {e}")

    def _yesterday_correction_factor(self) -> float:
        """Compare yesterday's actual production to yesterday's calibrated forecast.

        Queries enphase_readings for yesterday's actual inverter production,
        and compares to the cached forecast for yesterday. Returns a correction
        factor to apply on top of today's weather calibration.

        This grounds the forecast in observed reality rather than relying
        solely on the weather model, which maps weather→clear_sky ratio
        but applies it to API values (different baseline, different hourly shape).

        Returns 1.0 (no correction) when:
          - No DB module available
          - Yesterday's actual < 5 kWh (cloudy day, not useful reference)
          - No cached forecast for yesterday
          - Yesterday's forecast was 0 or missing
          - Correction would be outside [0.7, 1.8] bounds
        """
        yesterday = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')

        # Get yesterday's actual from enphase_readings
        actual_kwh = None
        try:
            import sqlite3
            db_path = os.path.join(self.cache_dir, 'franklin.db')
            conn = sqlite3.connect(db_path, timeout=10)
            # Range on the raw column so idx_enphase_ts is used; date(timestamp)
            # forced a full scan incl. panels_json (11s idle, 1-3 min under load).
            row = conn.execute(
                "SELECT SUM(inverter_sum_w * 5.0 / 60.0) / 1000.0 "
                "FROM enphase_readings WHERE timestamp >= ? AND timestamp < date(?, '+1 day')",
                (yesterday, yesterday)
            ).fetchone()
            conn.close()
            if row and row[0]:
                actual_kwh = row[0]
        except Exception as e:
            logger.debug(f"Yesterday actual query failed: {e}")
            return 1.0

        if actual_kwh is None or actual_kwh < 5.0:
            return 1.0

        # Compare actual production directly against the raw API forecast.
        # The ratio actual/raw_api is the ground truth calibration factor —
        # what fraction of the API prediction actually materialized yesterday.
        #
        # This factor gets applied ON TOP of today's weather calibration in
        # _apply_calibration(). So if the weather model already applied 0.39
        # and yesterday's actual/raw was 0.41, the correction is 0.41/0.39≈1.05.
        #
        # When the weather model is None or broken (R²<0.1), the weather
        # calibration falls back to the weather score (~0.96 for clear days),
        # which barely reduces the API. In that case, the yesterday correction
        # does the heavy lifting: actual/raw ≈ 0.41, divided by weather's 0.96,
        # gives ~0.43 — which brings the final total down from 48 kWh to ~21 kWh.
        cached = self._cache.get(yesterday)
        if not cached:
            return 1.0

        raw_api_kwh = getattr(cached, 'raw_api_kwh', None)
        if not raw_api_kwh or raw_api_kwh < 1.0:
            return 1.0

        # What the weather calibration alone would predict for today
        # (this is what _apply_calibration will apply BEFORE our correction).
        # Must pass today's weather; correction_factor() with no args defaults
        # to weather_score=0.5 which produces a systematically low factor.
        today_weather = self._calibration.get_today_weather()
        today_weather_factor = self._calibration.correction_factor(today_weather)
        if today_weather_factor < 0.05:
            return 1.0

        # forecast_kwh = what we would predict for yesterday's raw API result
        # using today's weather calibration. Compare yesterday's actual to
        # that predicted value to get the correction needed today.
        forecast_kwh = raw_api_kwh * today_weather_factor
        factor = actual_kwh / forecast_kwh

        # Bound to prevent wild corrections
        if factor < 0.7 or factor > 1.8:
            logger.info(
                f"Yesterday correction out of bounds: actual={actual_kwh:.1f}kWh "
                f"vs forecast={forecast_kwh:.1f}kWh → factor={factor:.2f} (clamped)"
            )
            factor = max(0.7, min(1.8, factor))

        if abs(factor - 1.0) > 0.05:
            logger.info(
                f"Yesterday correction: actual={actual_kwh:.1f}kWh "
                f"vs forecast={forecast_kwh:.1f}kWh → factor={factor:.3f}"
            )

        return round(factor, 3)

    def morning_plan(self, current_soc_pct: float, target_soc_pct: float,
                     battery_capacity_kwh: float, peak_start_hour: int = 17,
                     consumption_profile=None, solar_export: bool = True,
                     tou_drift_kwh: float = 0.0) -> MorningPlan:
        """THE CORE ALGORITHM — calculate how much grid charging is needed.

        1. Get solar forecast remaining until peak
        2. Estimate how much solar reaches the battery (mode-aware)
        3. Account for TOU drift (phantom grid→battery charging)
        4. Gap = target − current − net solar − drift
        5. Ceiling = current + gap (leave room for solar)

        Mode-aware solar model:
        - Export systems (solar_export=True): Solar powers home first,
          only surplus above consumption reaches the battery.
        - Non-export systems (solar_export=False): In TOU mode the grid
          powers the home and solar goes directly to the battery. Only a
          small fraction is lost to inverter overhead / momentary loads.
          This dramatically increases net_solar_to_battery vs the old
          surplus-only model that assumed Self-Consumption behavior.
        """
        now = datetime.now()
        forecast = self.get_today_forecast()

        current_kwh = battery_capacity_kwh * current_soc_pct / 100.0
        target_kwh = battery_capacity_kwh * target_soc_pct / 100.0
        forecast_remaining = forecast.remaining_kwh(until_hour=peak_start_hour)

        # Consumption estimate (used for both models, different purposes)
        if consumption_profile and hasattr(consumption_profile, 'expected_kwh'):
            peak_dt = now.replace(hour=peak_start_hour, minute=0, second=0)
            expected_consumption = consumption_profile.expected_kwh(now, peak_dt) if now < peak_dt else 0.0
        else:
            hours_to_peak = max(0, peak_start_hour - now.hour - now.minute / 60.0)
            expected_consumption = 1.2 * hours_to_peak

        current_hour = now.hour
        net_solar_to_battery = 0.0

        if not solar_export:
            # --- NON-EXPORT TOU MODEL ---
            # In TOU mode, the grid powers the home. Solar goes to the battery
            # with only minor losses. The system spends most pre-peak hours in
            # TOU, so nearly all forecast solar reaches the battery.
            #
            # We apply a 15% haircut for:
            #   - Inverter conversion losses (~3-5%)
            #   - Momentary load spikes that pull from solar before grid responds
            #   - Periods when engine switches to SC (e.g., small gap deferral)
            #   - Ramp-up/ramp-down periods at dawn/dusk with low output
            TOU_SOLAR_EFFICIENCY = 0.85

            for h in forecast.hourly:
                if h.hour < current_hour or h.hour >= peak_start_hour:
                    continue
                solar_kwh = h.watt_hours / 1000.0
                if h.hour == current_hour:
                    remaining_frac = 1.0 - (now.minute / 60.0)
                    solar_kwh *= remaining_frac
                net_solar_to_battery += solar_kwh * TOU_SOLAR_EFFICIENCY

        else:
            # --- EXPORT / SELF-CONSUMPTION MODEL (original) ---
            # Solar powers the home first, only surplus charges the battery.
            consumption_per_hour = expected_consumption / max(1, peak_start_hour - current_hour) if peak_start_hour > current_hour else 0.0
            for h in forecast.hourly:
                if h.hour < current_hour or h.hour >= peak_start_hour:
                    continue
                solar_kwh = h.watt_hours / 1000.0
                if h.hour == current_hour:
                    remaining_frac = 1.0 - (now.minute / 60.0)
                    solar_kwh *= remaining_frac
                    hour_consumption = consumption_per_hour * remaining_frac
                else:
                    hour_consumption = consumption_per_hour
                net_solar_to_battery += max(0.0, solar_kwh - hour_consumption)

        # TOU drift: phantom grid→battery charging in TOU mode.
        # The adaptive engine tracks this and passes the estimated
        # drift-kWh from now until peak. Reduces the gap further.
        drift_credit = max(0.0, tou_drift_kwh)

        # The gap (accounting for solar AND drift)
        gap = target_kwh - current_kwh - net_solar_to_battery - drift_credit

        # Set ceiling
        if gap <= 0:
            ceiling_kwh = current_kwh
            ceiling_pct = current_soc_pct
            rec = (f"Solar surplus of {abs(gap):.1f} kWh — skip grid charging. "
                   f"Forecast {forecast_remaining:.1f} kWh solar, "
                   f"{expected_consumption:.1f} kWh consumption, "
                   f"{net_solar_to_battery:.1f} kWh free to battery"
                   f"{f', drift +{drift_credit:.1f} kWh' if drift_credit > 0.1 else ''}.")
        else:
            ceiling_kwh = current_kwh + gap
            ceiling_pct = min(target_soc_pct, ceiling_kwh / battery_capacity_kwh * 100.0)
            ceiling_pct = max(ceiling_pct, current_soc_pct + 5.0)  # Never below current+5%
            ceiling_kwh = battery_capacity_kwh * ceiling_pct / 100.0
            rec = (f"Grid charge {gap:.1f} kWh to {ceiling_pct:.0f}%, "
                   f"then solar fills {net_solar_to_battery:.1f} kWh. "
                   f"Forecast {forecast_remaining:.1f} kWh solar, "
                   f"{expected_consumption:.1f} kWh consumption"
                   f"{f', drift +{drift_credit:.1f} kWh' if drift_credit > 0.1 else ''}.")

        # Low-confidence safety buffer: charge 10% extra
        if forecast.source in ('clear_sky', 'profile_fallback') and gap > 0:
            safety = battery_capacity_kwh * 0.10
            ceiling_kwh = min(target_kwh, ceiling_kwh + safety)
            ceiling_pct = ceiling_kwh / battery_capacity_kwh * 100.0
            rec += " [+10% safety: low forecast confidence]"

        return MorningPlan(
            timestamp=now.isoformat(),
            current_soc_pct=round(current_soc_pct, 1),
            target_soc_pct=round(target_soc_pct, 1),
            battery_capacity_kwh=battery_capacity_kwh,
            current_kwh=round(current_kwh, 2),
            target_kwh=round(target_kwh, 2),
            forecast_total_kwh=round(forecast.total_kwh, 2),
            forecast_remaining_kwh=round(forecast_remaining, 2),
            forecast_to_battery_kwh=round(net_solar_to_battery, 2),
            expected_consumption_kwh=round(expected_consumption, 2),
            gap_kwh=round(gap, 2),
            morning_ceiling_pct=round(ceiling_pct, 1),
            morning_ceiling_kwh=round(ceiling_kwh, 2),
            forecast_source=forecast.source,
            weather_score=round(forecast.weather_score, 3) if forecast.weather_score >= 0 else -1,
            recommendation=rec,
        )

    # --- Cache ---

    def _cache_path(self) -> str:
        return os.path.join(self.cache_dir, 'solar_forecast_cache.json')

    def _save_cache(self):
        try:
            data = {k: v.to_dict() for k, v in self._cache.items()}
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(self._cache_path(), 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning(f"Cache save: {e}")

    def _load_cache(self):
        try:
            p = self._cache_path()
            if os.path.exists(p):
                with open(p) as f:
                    for k, v in json.load(f).items():
                        self._cache[k] = DayForecast.from_dict(v)
        except Exception as e:
            logger.warning(f"Cache load: {e}")

    def get_status(self) -> dict:
        today = self._cache.get(date.today().isoformat())
        return {
            'initialized': self._initialized,
            'cached_days': len(self._cache),
            'today': today.to_dict() if today else None,
            'calibration': self._calibration._model,
            'arrays': [{'name': a.name, 'kwp': a.kwp} for a in self.arrays],
        }


# ---------------------------------------------------------------------------
# Global accessor
# ---------------------------------------------------------------------------

_engine: Optional[SolarForecastEngine] = None


def get_forecast_engine(config=None, solar_profile=None) -> SolarForecastEngine:
    """Get or create the singleton forecast engine.

    Weather data comes from SQLite tables (weather_daily, weather_observations)
    populated by collect_weather_db.py every 15 minutes.

    The db module is required — if unavailable, weather calibration is disabled
    but the engine still works via Open-Meteo API and clear-sky fallback.
    """
    global _engine
    if _engine is not None:
        return _engine

    # Load db module for SQLite weather access
    db_module = None
    try:
        import db as db_mod
        db_mod.init_db()
        db_module = db_mod
    except ImportError:
        logger.warning("db module not available — weather calibration disabled")

    _engine = SolarForecastEngine(
        arrays=get_default_arrays(),
        cache_dir=os.getenv('DATA_DIR', '/app/data'),
        solar_profile=solar_profile,
        db_module=db_module,
    )
    _engine.initialize()
    return _engine


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(name)s] %(message)s', datefmt='%H:%M:%S')

    current_soc = float(sys.argv[1]) if len(sys.argv) > 1 else 40.0

    print("=" * 60)
    print("SOLAR FORECAST ENGINE — Test Run")
    print("=" * 60)

    arrays = get_default_arrays()
    for a in arrays:
        print(f"\nArray: {a.name} ({a.kwp} kWp, tilt={a.declination}°, az={a.azimuth}°)")
        print(f"  Open-Meteo: {OPEN_METEO_BASE_URL}?latitude={a.latitude}&longitude={a.longitude}"
              f"&hourly=global_tilted_irradiance&tilt={a.declination}&azimuth={a.azimuth}"
              f"&forecast_days=2&timezone=auto")

    db_module = None
    try:
        import db as db_mod
        db_mod.init_db()
        db_module = db_mod
    except ImportError:
        print("WARNING: db module not available — weather calibration disabled")

    engine = SolarForecastEngine(arrays=arrays, db_module=db_module)
    engine.initialize()

    # Recent weather scores
    if engine._calibration._weather:
        print(f"\nWeather scores (last 7 days):")
        for i in range(7, 0, -1):
            d = (date.today() - timedelta(days=i)).isoformat()
            w = engine._calibration._weather.get(d)
            if w:
                ws = engine._calibration.weather_score(w)
                print(f"  {d}: score={ws:.2f}  humid={w['humidity_avg']:.0f}%  "
                      f"precip={w['precip_total']:.2f}\"  "
                      f"temp={w['temp_high']:.0f}/{w['temp_low']:.0f}F  "
                      f"pres={w['pressure_max']:.2f}")

    # Today forecast
    print(f"\n--- Today's Forecast ---")
    fc = engine.get_today_forecast()
    print(f"Source: {fc.source}")
    print(f"Total: {fc.total_kwh:.1f} kWh")
    if fc.weather_score >= 0:
        print(f"Weather score: {fc.weather_score:.2f}, Calibration: {fc.calibration_factor:.3f}")
    print(f"\nHourly:")
    for h in fc.hourly:
        if h.watts > 10:
            print(f"  {h.hour:2d}:00  {h.watts:7.1f}W  ({h.watt_hours/1000:.2f} kWh)  [{h.source}]")

    # Morning plan
    print(f"\n--- Morning Plan (SOC={current_soc:.0f}%) ---")
    plan = engine.morning_plan(current_soc, 95.0, 30.0, 17)
    print(f"  Solar → peak: {plan.forecast_remaining_kwh:.1f} kWh")
    print(f"  Consumption: {plan.expected_consumption_kwh:.1f} kWh")
    print(f"  Net → battery: {plan.forecast_to_battery_kwh:.1f} kWh")
    print(f"  Gap: {plan.gap_kwh:.1f} kWh")
    print(f"  Ceiling: {plan.morning_ceiling_pct:.0f}% ({plan.morning_ceiling_kwh:.1f} kWh)")
    print(f"  >>> {plan.recommendation}")
