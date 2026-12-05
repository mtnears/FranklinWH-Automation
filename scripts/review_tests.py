#!/usr/bin/env python3
"""
review_tests.py — live connection tests for the configuration review (v4.7)

    python3 review_tests.py '{"test": "modbus", "host": "192.168.1.50"}'

Prints one JSON line: {"ok": bool, "message": str, "ms": int}.
Run by scheduler.py (POST /api/v1/review/test) in a subprocess with a hard
timeout, so a hung connection can never block the API.

Secrets come from the environment (.env) and never leave this process: every
message is scrubbed of secret values before it is printed. Non-secret values
the user may have just edited in the review (an IP, a station ID, system IDs)
are passed in, so a test checks what the user is about to commit.

Tests: local, modbus, envoy, franklin, solaredge, solaredge_site, pvoutput, weather.
"""

import json
import os
import re
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402

TIMEOUT = 10
_HOST_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9.\-]*$')


def _secret_values():
    vals = set()
    names = [n for e in settings.REGISTRY if e.cls == settings.SECRET for n in e.env]
    names += [n for n, (_, fld) in settings.LEGACY_ARRAY_ALIASES.items()
              if settings.ARRAY_FIELDS[fld][0] == settings.SECRET]
    for n, v in os.environ.items():
        m = settings._ARRAY_RE.match(n)
        if m and settings.ARRAY_FIELDS[m.group(2)][0] == settings.SECRET:
            names.append(n)
    for n in names:
        v = os.environ.get(n)
        if v and len(v) >= 4:
            vals.add(v)
    return vals


def scrub(text: str) -> str:
    text = str(text)
    for v in sorted(_secret_values(), key=len, reverse=True):
        text = text.replace(v, '••••')
    return re.sub(r'(api_?key=)[^&\s]+', r'\1••••', text, flags=re.I)[:300]


def _need_host(v, what):
    v = (v or '').strip()
    if not v:
        raise ValueError(f'No {what} set')
    if not _HOST_RE.match(v):
        raise ValueError(f'{v!r} is not an IP address or host name')
    return v


# =============================================================================
# Tests — each returns a message on success or raises
# =============================================================================

def t_modbus(a):
    host = _need_host(a.get('host') or settings.raw('MODBUS_HOST', ''), 'aGate IP')
    port = int(settings.raw('MODBUS_PORT', '502') or 502)
    from pymodbus.client import ModbusTcpClient
    c = ModbusTcpClient(host=host, port=port, timeout=5)
    if not c.connect():
        raise RuntimeError(f'No answer from {host}:{port}. Check the IP, that the aGate is on '
                           'your home network (some are installed on cellular only, so it '
                           'appears in the Franklin app but not on your router), and that the '
                           'installer has enabled Modbus TCP.')
    try:
        r = c.read_holding_registers(1037, count=1)
        if r.isError() or not r.registers:
            raise RuntimeError(f'Connected to {host}:{port}, but the aGate refused the read '
                               f'({r}). Is this the aGate?')
        soc = r.registers[0] / 10.0
    finally:
        c.close()
    return f'aGate at {host}:{port} answered. Battery {soc:.1f}%.'


def t_envoy(a):
    import requests
    import urllib3
    urllib3.disable_warnings()
    ip = _need_host(a.get('ip'), 'gateway IP')
    aid = (a.get('array_id') or '').strip().lower()
    r = requests.get(f'https://{ip}/info', verify=False, timeout=TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f'{ip} answered HTTP {r.status_code} on /info. Is this an Envoy?')
    sn = re.search(r'<sn>([^<]+)</sn>', r.text)
    sw = re.search(r'<software>([^<]+)</software>', r.text)
    msg = f"Envoy at {ip}: serial {sn.group(1) if sn else '?'}" + \
          (f", firmware {sw.group(1)}" if sw else '') + '.'
    default_tok = f'/app/data/enphase_token_{aid}.txt' if aid else '/app/data/enphase_token.txt'
    tok_path = Path(settings.raw(f'SOLAR_ARRAY_{aid.upper()}_TOKEN_FILE', default_tok) if aid
                    else default_tok)
    if tok_path.exists() and len(tok_path.read_text().strip()) > 50:
        t = requests.get(f'https://{ip}/api/v1/production', verify=False, timeout=TIMEOUT,
                         headers={'Authorization': f'Bearer {tok_path.read_text().strip()}'})
        if t.status_code == 200:
            w = t.json().get('wattsNow')
            msg += ' Token accepted' + (f', producing {w} W now.' if w is not None else '.')
        elif t.status_code == 401:
            msg += (' Token rejected (401). The collector fetches a new one with the '
                    'Enlighten login in .env.')
        else:
            msg += f' Token check returned HTTP {t.status_code}.'
    else:
        msg += ' No token cached yet; the collector creates one on its first run.'
    return msg


def t_franklin(a):
    import asyncio
    user = os.environ.get('FRANKLIN_USERNAME', '')
    pw = os.environ.get('FRANKLIN_PASSWORD', '')
    gw = os.environ.get('FRANKLIN_GATEWAY_ID', '')
    def _placeholder(v):
        return not v or v.startswith('your_') or 'example.com' in v
    missing = [n for n, v in (('FRANKLIN_USERNAME', user), ('FRANKLIN_PASSWORD', pw),
                              ('FRANKLIN_GATEWAY_ID', gw)) if _placeholder(v)]
    if missing:
        raise ValueError('Not set in .env (still empty or the template value): '
                         + ', '.join(missing)
                         + '. FRANKLIN_GATEWAY_ID is the aGate serial number from the Franklin '
                           'app (device info). After editing .env run '
                           '"docker compose up -d --force-recreate", then test again.')
    from franklinwh import Client, TokenFetcher

    async def go():
        client = Client(TokenFetcher(user, pw), gw)
        return await client.get_stats()
    try:
        stats = asyncio.run(asyncio.wait_for(go(), timeout=25))
    except Exception as e:
        msg = str(e)
        if 'appUserOrInstallerLogin' in msg or 'Bad Gateway' in msg or re.search(r'Server error .5\d\d', msg):
            code = re.search(r"\b(5\d\d)\b", msg)
            raise RuntimeError(
                "Franklin's cloud login is not answering"
                + (f' (server error {code.group(1)})' if code else '')
                + '. This is on Franklin\'s side, not your account. The automation does not need '
                  'it while the local connection works; the cloud is only a last-resort fallback.')
        if re.search(r'\b181\b', msg) or 'without permission' in msg:
            raise RuntimeError(
                f'Logged in, but this account has no access to aGate •••• {gw[-4:]}. Check '
                'FRANKLIN_GATEWAY_ID in .env against the aGate serial in the Franklin app, and '
                'that this login is the owner (or a user with full access) of that system.')
        raise
    if not stats:
        raise RuntimeError('Logged in, but the gateway returned no data')
    soc = getattr(getattr(stats, 'current', None), 'battery_soc', None)
    return (f'Franklin cloud login OK; aGate •••• {gw[-4:]} answered' +
            (f', battery {soc:.0f}%.' if isinstance(soc, (int, float)) else '.'))


def _solaredge_site():
    for aid in settings.array_ids():
        if (settings.raw(f'SOLAR_ARRAY_{aid.upper()}_TYPE', '') or '').lower() == 'solaredge':
            s = settings.raw(f'SOLAR_ARRAY_{aid.upper()}_SITE_ID', '')
            if s:
                return s
    return settings.raw('SOLAREDGE_SITE_ID', '')


def t_solaredge(a):
    user = os.environ.get('SOLAREDGE_USERNAME', '')
    pw = os.environ.get('SOLAREDGE_PASSWORD', '')
    if not user or not pw:
        raise ValueError('SOLAREDGE_USERNAME / SOLAREDGE_PASSWORD not set in .env')
    import collect_solaredge_panels as se
    cached = se.TOKEN_CACHE.exists()
    token, _uuid = se.get_se_token(user, pw)
    if not token:
        raise RuntimeError('Portal login returned no token')
    exp = se._jwt_claims(token).get('exp')
    hrs = f', valid {max(0, int((exp - time.time()) / 3600))} h' if exp else ''
    msg = f"SolarEdge portal login OK ({'cached/refreshed token' if cached else 'new token'}{hrs})."
    key = os.environ.get('SOLAREDGE_API_KEY') or ''
    for n, v in os.environ.items():
        m = settings._ARRAY_RE.match(n)
        if not key and m and m.group(2) == 'API_KEY' and v:
            key = v
    site = (a.get('site_id') or _solaredge_site() or '').strip()
    if key and site:
        import requests
        r = requests.get(f'https://monitoringapi.solaredge.com/site/{site}/details',
                         params={'api_key': key}, timeout=TIMEOUT)
        if r.status_code == 200:
            name = (r.json().get('details') or {}).get('name', '?')
            msg += f' Monitoring API key OK for site {site} ({name}).'
        else:
            msg += f' Monitoring API key check: HTTP {r.status_code} for site {site}.'
    return msg


def t_solaredge_site(a):
    """A SolarEdge array card: the monitoring API (site ID + API key) and, when
    local Modbus is on, each inverter's SunSpec status."""
    import requests
    aid = (a.get('array_id') or '').strip().lower()
    key = (os.environ.get(f'SOLAR_ARRAY_{aid.upper()}_API_KEY') if aid else None) or \
        os.environ.get('SOLAREDGE_API_KEY', '')
    if not key:
        raise ValueError('No SolarEdge API key in .env for this array')
    site = (a.get('site_id') or (settings.raw(f'SOLAR_ARRAY_{aid.upper()}_SITE_ID', '') if aid else '')
            or _solaredge_site() or '').strip()
    if not site:
        raise ValueError('No site ID set on this array card')
    r = requests.get(f'https://monitoringapi.solaredge.com/site/{site}/details',
                     params={'api_key': key}, timeout=TIMEOUT)
    if r.status_code in (401, 403):
        raise RuntimeError(f'API key rejected for site {site} (HTTP {r.status_code})')
    if r.status_code != 200:
        raise RuntimeError(f'Monitoring API: HTTP {r.status_code} for site {site}')
    d = r.json().get('details') or {}
    msg = (f"Site {site} \u201c{d.get('name', '?')}\u201d OK: {d.get('peakPower', '?')} kW peak, "
           f"status {d.get('status', '?')}, last update {d.get('lastUpdateTime', '?')}.")
    modbus = str(a.get('modbus') if a.get('modbus') not in (None, '')
                 else settings.raw('SOLAREDGE_MODBUS_ENABLED', 'false')).strip().lower() == 'true'
    if not modbus:
        return msg + ' Local Modbus is off, so the inverters were not checked.'
    import logging
    logging.disable(logging.WARNING)
    import collect_solaredge_modbus as sem
    parts, bad = [], 0
    invs = sem.load_inverters()
    if not invs:
        raise RuntimeError(msg + ' Modbus is on but no inverters are set '
                                 '(Integrations: SolarEdge Modbus inverters).')
    for inv in invs:
        d = sem.read_inverter(inv)
        if not d:
            bad += 1
            parts.append(f"{inv['name']} ({inv['ip']}:{inv['port']}) no answer")
            continue
        w = d.get('ac_power_w')
        parts.append(f"{inv['name']} {d.get('model') or ''} {d.get('status') or '?'}"
                     + (f', {w / 1000:.2f} kW' if isinstance(w, (int, float)) else ''))
    msg += ' Modbus: ' + '; '.join(parts) + '.'
    if bad:
        raise RuntimeError(msg)
    return msg


def t_pvoutput(a):
    import requests
    key = os.environ.get('PVOUTPUT_API_KEY', '')
    if not key:
        raise ValueError('PVOUTPUT_API_KEY not set in .env')
    ids = settings.coerce(a.get('system_ids') or settings.raw('PVOUTPUT_SYSTEM_IDS', ''), 'list', [])
    if not ids:
        raise ValueError('No PVOutput system IDs set')
    out, bad = [], []
    for entry in ids:
        sid = str(entry).partition(':')[0].strip()   # '<id>' or '<id>:<array>'
        r = requests.get('https://pvoutput.org/service/r2/getsystem.jsp', timeout=TIMEOUT,
                         headers={'X-Pvoutput-Apikey': key, 'X-Pvoutput-SystemId': str(sid)})
        if r.status_code == 200:
            out.append(f"{sid} “{r.text.split(',')[0]}”")
        else:
            bad.append(f'{sid}: HTTP {r.status_code} {r.text.strip()[:80]}')
    if bad:
        raise RuntimeError('; '.join(bad + [f'OK: {x}' for x in out]))
    return 'PVOutput key OK for ' + ', '.join(out) + '.'


def t_weather(a):
    import requests
    key = os.environ.get('WEATHER_API_KEY', '')
    if not key:
        raise ValueError('WEATHER_API_KEY not set in .env')
    station = (a.get('station_id') or settings.raw('WEATHER_STATION_ID', '') or '').strip()
    if not station:
        raise ValueError('No station ID set')
    r = requests.get('https://api.weather.com/v2/pws/observations/current', timeout=TIMEOUT,
                     params={'stationId': station, 'format': 'json', 'units': 'e', 'apiKey': key})
    if r.status_code == 204:
        raise RuntimeError(f'Key accepted, but station {station} has no current observation '
                           '(offline, or the ID is wrong)')
    if r.status_code != 200:
        raise RuntimeError(f'HTTP {r.status_code} for station {station}'
                           + (' (key rejected)' if r.status_code == 401 else ''))
    obs = (r.json().get('observations') or [{}])[0]
    temp = (obs.get('imperial') or {}).get('temp')
    where = obs.get('neighborhood') or ''
    msg = (f"Station {station}{' (' + where + ')' if where else ''} OK: {temp}°F at "
           f"{obs.get('obsTimeLocal', '?')}." if temp is not None else f'Station {station} OK.')
    # Distance from the site location on the page (or settings)
    try:
        slat = float(a.get('lat') if a.get('lat') not in (None, '') else settings.raw('FORECAST_LATITUDE'))
        slon = float(a.get('lon') if a.get('lon') not in (None, '') else settings.raw('FORECAST_LONGITUDE'))
        olat, olon = float(obs['lat']), float(obs['lon'])
    except (TypeError, ValueError, KeyError):
        return msg + ' (Distance not checked: site location or station position unknown.)'
    km = _km(slat, slon, olat, olon)
    msg += f' {km:.1f} km from your site.'
    if km > FAR_KM:
        msg += (f' That is more than {FAR_KM} km away: check the station ID, or the site '
                f'latitude/longitude on this step. A distant station still works, but its '
                f'weather is less representative of yours.')
    return msg


FAR_KM = 15


def _km(lat1, lon1, lat2, lon2) -> float:
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def t_local(a):
    """Local connection: handshake + one reading. With no address set, look
    for the aGate on the configured subnets and report what was found."""
    import local_gateway as lg
    if not lg.LIB_AVAILABLE:
        raise RuntimeError('The local connection package is not installed in this image. '
                           'Rebuild with the current requirements.txt.')
    host = (a.get('host') or '').strip() or settings.raw('LOCAL_HOST', '') \
        or settings.raw('MODBUS_HOST', '') or lg.found_host()
    found_note = ''
    if not host:
        extra = [a.get('hint')] if a.get('hint') else None
        for hint in lg.subnet_hints(extra):
            hosts = lg.discover(hint)
            if hosts:
                host = hosts[0]
                lg.save_found_host(host)
                found_note = f'Found the aGate at {host}. '
                break
        if not host:
            raise RuntimeError('No aGate address set and none found on the local network. '
                               'Enter the aGate IP and test again. If the aGate is on '
                               'cellular only, connect it to your network first.')
    host = _need_host(host, 'aGate IP')
    gw = lg.LocalGateway(host=host, enabled=True)
    try:
        flow = gw.probe()
    except Exception as e:
        raise RuntimeError(f'No local connection to {host}: {e}. Check the IP; the aGate '
                           'must be on the same network as this server. Some aGates are '
                           'installed on cellular only: if it is missing from your router\'s '
                           'client list, connect it to Wi-Fi or Ethernet in the Franklin app.')
    mode = lg.MODE_LABEL.get(flow.get('mode'), flow.get('mode_name') or '?')
    progs = ', '.join(p['name'] for p in flow.get('programmes', []) if p.get('name'))
    soc = flow.get('soc_pct')
    return (f"{found_note}aGate at {host} answered on the local connection. "
            f"Battery {soc:.1f}%, mode {mode}" + (f'. Modes available: {progs}.' if progs else '.'))


TESTS = {'local': t_local, 'modbus': t_modbus, 'envoy': t_envoy, 'franklin': t_franklin,
         'solaredge': t_solaredge, 'solaredge_site': t_solaredge_site,
         'pvoutput': t_pvoutput, 'weather': t_weather}


def run(args: dict) -> dict:
    name = args.get('test')
    fn = TESTS.get(name)
    if not fn:
        return {'ok': False, 'message': f'Unknown test {name!r}', 'ms': 0}
    t0 = time.time()
    try:
        socket.setdefaulttimeout(TIMEOUT + 5)
        msg = fn(args)
        return {'ok': True, 'message': scrub(msg), 'ms': int((time.time() - t0) * 1000)}
    except Exception as e:
        return {'ok': False, 'message': scrub(f'{type(e).__name__}: {e}' if not isinstance(
            e, (ValueError, RuntimeError)) else str(e)), 'ms': int((time.time() - t0) * 1000)}


if __name__ == '__main__':
    try:
        a = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    except json.JSONDecodeError:
        a = {}
    print(json.dumps(run(a)), flush=True)
