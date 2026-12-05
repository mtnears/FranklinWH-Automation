#!/usr/bin/env python3
"""
Per-array panel specs (v4.7.1).

Panel model, STC and PTC watts, install date and the warranty degradation
schedule are per-array settings (SOLAR_ARRAY_<ID>_PANEL_MODEL and friends,
stored in the array's config_json and edited on its card in the setup).
Every panel-health consumer reads them here; nothing is hardcoded.

An array without specs still gets the panel-vs-panel ratings. Only the
degradation figures (age, expected capacity remaining) need the specs, and
they are left out when the install date or STC watts are missing.
"""

from datetime import date, datetime
from typing import Dict, List, Optional

import settings

# SOLAR_ARRAY_<ID>_<FIELD> -> key in the spec dict
SPEC_FIELDS = {
    'PANEL_MODEL': 'model',
    'PANEL_W': 'nameplate_w',
    'PANEL_PTC_W': 'ptc_w',
    'INSTALL_DATE': 'install_date',
    'DEGRADATION_Y1_PCT': 'degradation_year1_pct',
    'DEGRADATION_ANNUAL_PCT': 'degradation_annual_pct',
}

# A typical panel warranty schedule, used when the array's own is not set:
# -2% in year one, then -0.5% a year. Generic model data, not an install value.
DEFAULT_Y1_PCT = 2.0
DEFAULT_ANNUAL_PCT = 0.5


def _num(v) -> Optional[float]:
    try:
        f = float(str(v).strip())
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _date(v) -> Optional[str]:
    try:
        return datetime.strptime(str(v).strip(), '%Y-%m-%d').strftime('%Y-%m-%d')
    except (TypeError, ValueError):
        return None


def get_spec(array_id: str) -> Optional[Dict]:
    """The array's panel spec, or None when the install date or STC watts
    are not set (degradation needs both)."""
    if not array_id:
        return None
    prefix = f'SOLAR_ARRAY_{array_id.upper()}_'
    raw = {key: settings.raw(prefix + fld, '') for fld, key in SPEC_FIELDS.items()}
    install = _date(raw['install_date'])
    stc = _num(raw['nameplate_w'])
    if not install or not stc:
        return None
    y1 = _num(raw['degradation_year1_pct'])
    annual = _num(raw['degradation_annual_pct'])
    # The array's MODEL field is the microinverter model on Enphase arrays
    is_enphase = (settings.raw(prefix + 'TYPE', '') or '').strip().lower() == 'enphase'
    micro = (settings.raw(prefix + 'MODEL', '') or '').strip() if is_enphase else ''
    return {
        'model': (raw['model'] or '').strip() or None,
        'nameplate_w': stc,
        'ptc_w': _num(raw['ptc_w']),
        'install_date': install,
        'degradation_year1_pct': y1 if y1 is not None else DEFAULT_Y1_PCT,
        'degradation_annual_pct': annual if annual is not None else DEFAULT_ANNUAL_PCT,
        'microinverter': micro or None,
    }


def age_years(spec: Dict, today: Optional[date] = None) -> float:
    install = datetime.strptime(spec['install_date'], '%Y-%m-%d').date()
    return max(0.0, ((today or date.today()) - install).days / 365.25)


def degradation_factor(spec: Dict, today: Optional[date] = None) -> float:
    """Expected fraction of rated output left at this age (1.0 = new)."""
    age = age_years(spec, today)
    y1 = spec['degradation_year1_pct'] / 100.0
    if age <= 1.0:
        return 1.0 - y1 * age
    return (1.0 - y1) * (1.0 - spec['degradation_annual_pct'] / 100.0 * (age - 1.0))


def rated_w(spec: Dict) -> float:
    """PTC watts when set (closer to real output), else STC."""
    return spec['ptc_w'] or spec['nameplate_w']


def degradation_summary(spec: Optional[Dict], today: Optional[date] = None) -> Dict:
    """Age and expected capacity for the dashboard; {} without a spec."""
    if not spec:
        return {}
    f = degradation_factor(spec, today)
    eff = round(rated_w(spec) * f, 1)
    return {
        'age_years': round(age_years(spec, today), 2),
        'expected_factor': round(f, 4),
        'expected_pct_remaining': round(f * 100, 1),
        'effective_ptc_w': eff,
        'degraded_ptc_w': eff,
    }


def spec_summary(spec: Optional[Dict], today: Optional[date] = None) -> Dict:
    """The panel_spec block the dashboard shows; {} without a spec."""
    if not spec:
        return {}
    out = {
        'model': spec['model'] or 'Panel',
        'nameplate_w': spec['nameplate_w'],
        'ptc_w': spec['ptc_w'],
        'install_date': spec['install_date'],
        'age_years': round(age_years(spec, today), 2),
    }
    if spec.get('microinverter'):
        out['microinverter'] = spec['microinverter']
    return out


def first_array(array_type: str, fallback: str) -> str:
    """The first configured array of a type, else the fallback ID (the
    historical file names: house for Enphase, barn for SolarEdge)."""
    ids = arrays_of_type(array_type)
    return ids[0] if ids else fallback


def array_name(array_id: str) -> str:
    return (settings.raw(f'SOLAR_ARRAY_{array_id.upper()}_NAME', '') or '').strip() \
        or array_id.title()


def site_id(array_id: str) -> str:
    """SolarEdge monitoring site ID for the array ('' when not set; no default)."""
    return ((settings.raw(f'SOLAR_ARRAY_{array_id.upper()}_SITE_ID', '') or '').strip()
            or (settings.raw('SOLAREDGE_SITE_ID', '') or '').strip())


def arrays_of_type(array_type: str) -> List[str]:
    """Configured array IDs of one type (enphase, solaredge), in SOLAR_ARRAYS order."""
    ids = [a.strip().lower() for a in (settings.raw('SOLAR_ARRAYS', '') or '').split(',')
           if a.strip()]
    return [a for a in ids
            if (settings.raw(f'SOLAR_ARRAY_{a.upper()}_TYPE', '') or '').strip().lower()
            == array_type]
