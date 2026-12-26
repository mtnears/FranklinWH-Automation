#!/usr/bin/env python3
"""
weather_source.py — current weather reading for the configured station.

Default source: the Weather Underground PWS API.

Optional: a weather API on your own network (weather.local_api_url). When it is
set it is asked first, and Weather Underground is the fallback when it fails,
answers for another station, or its reading is stale. Unset (the default),
nothing changes: Weather Underground only.

Local API contract:
    GET <base>/v1/current?station=<ID>
    {"station_id": "...", "stale": false, "neighborhood": "...",
     "reading": {"observed_utc": "2026-01-01T20:10:00Z",
                 "observed_local": "2026-01-01T12:10:00-08:00",
                 "temp_f": .., "heat_index_f": .., "dewpoint_f": ..,
                 "wind_chill_f": .., "humidity": .., "pressure_inhg": ..,
                 "wind_speed_mph": .., "wind_gust_mph": .., "wind_dir_degrees": ..,
                 "precip_rate_in_hr": .., "precip_total_in": ..,
                 "solar_radiation_wm2": .., "uv_index": ..}}
Pressure is sea level; precip_total_in is since local midnight; a missing value
is null.
"""

import json
import logging
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger('weather_source')

SOURCE_LOCAL = 'local_api'
SOURCE_WU = 'wu_api'
MAX_AGE_MIN = 15
LOCAL_TIMEOUT = 5
WU_TIMEOUT = 10

READING_FIELDS = (
    'temp_f', 'heat_index_f', 'dewpoint_f', 'wind_chill_f', 'humidity',
    'pressure_inhg', 'wind_speed_mph', 'wind_gust_mph', 'wind_dir_degrees',
    'precip_rate_in_hr', 'precip_total_in', 'solar_radiation_wm2', 'uv_index',
)


def _get_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url)
    req.add_header('User-Agent', 'FranklinWH-Automation')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def fetch_local(base_url: str, station_id: str, now: datetime = None) -> dict:
    """Reading from the local weather API. Raises ValueError when it is unusable."""
    url = f"{base_url.rstrip('/')}/v1/current?station={urllib.parse.quote(station_id)}"
    data = _get_json(url, LOCAL_TIMEOUT)
    if not isinstance(data, dict):
        raise ValueError('unexpected response')
    got = data.get('station_id')
    if got and got.upper() != station_id.upper():
        raise ValueError(f'answered for station {got}')
    reading = data.get('reading') or {}
    if reading.get('temp_f') is None:
        raise ValueError('no temperature in the reading')

    observed = datetime.fromisoformat(
        str(reading.get('observed_utc') or reading.get('observed_local')).replace('Z', '+00:00'))
    if observed.tzinfo is None:
        raise ValueError('observation time has no UTC offset')
    age_min = ((now or datetime.now(timezone.utc)) - observed).total_seconds() / 60.0
    if data.get('stale') or age_min > MAX_AGE_MIN:
        raise ValueError(f'reading is stale ({age_min:.0f} min old)')

    # The station's own wall-clock time, as Weather Underground reports it
    local = reading.get('observed_local')
    local_dt = datetime.fromisoformat(local) if local else observed.astimezone()
    obs = {f: reading.get(f) for f in READING_FIELDS}
    obs.update(station_id=got or station_id,
               obs_time_local=local_dt.strftime('%Y-%m-%d %H:%M:%S'),
               neighborhood=data.get('neighborhood') or '',
               source=SOURCE_LOCAL)
    return obs


def fetch_wu(station_id: str, api_key: str) -> dict:
    """Current observation from Weather Underground. Raises on failure."""
    data = _get_json(
        'https://api.weather.com/v2/pws/observations/current'
        f'?stationId={urllib.parse.quote(station_id)}&format=json&units=e&apiKey={api_key}',
        WU_TIMEOUT)
    obs_list = data.get('observations') or []
    if not obs_list:
        raise ValueError('no observation data in the response')
    o = obs_list[0]
    imp = o.get('imperial') or {}
    return {
        'station_id': o.get('stationID', station_id),
        'obs_time_local': o.get('obsTimeLocal', ''),
        'temp_f': imp.get('temp'),
        'heat_index_f': imp.get('heatIndex'),
        'dewpoint_f': imp.get('dewpt'),
        'wind_chill_f': imp.get('windChill'),
        'humidity': o.get('humidity'),
        'pressure_inhg': imp.get('pressure'),
        'wind_speed_mph': imp.get('windSpeed'),
        'wind_gust_mph': imp.get('windGust'),
        'wind_dir_degrees': o.get('winddir'),
        'precip_rate_in_hr': imp.get('precipRate'),
        'precip_total_in': imp.get('precipTotal'),
        'solar_radiation_wm2': o.get('solarRadiation'),
        'uv_index': o.get('uv'),
        'neighborhood': o.get('neighborhood') or '',
        'source': SOURCE_WU,
    }


def current(station_id: str, api_key: str = '', local_url: str = '') -> Optional[dict]:
    """Latest reading: the local API when configured, else Weather Underground."""
    if not station_id:
        return None
    if local_url:
        try:
            return fetch_local(local_url, station_id)
        except Exception as e:
            logger.warning(f"Local weather API not used ({type(e).__name__}: {e}); "
                           f"{'trying Weather Underground' if api_key else 'no fallback key set'}")
    if not api_key:
        return None
    try:
        return fetch_wu(station_id, api_key)
    except Exception as e:
        logger.error(f"WU API error: {type(e).__name__}: {e}")
        return None
