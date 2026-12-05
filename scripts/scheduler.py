#!/usr/bin/env python3
"""
FranklinWH Automation Scheduler - v4.0

Master scheduler that runs all automation tasks on their configured intervals.
This allows the Docker container to be fully self-contained - no external
cron or Task Scheduler needed.

v4.0 changes:
- Anonymous opt-in telemetry: daily submission to private GitHub repo
- GET/POST /api/telemetry-consent endpoints for dashboard modal

v3.5.0 changes:
- Manual override API: POST /api/override, DELETE /api/override, GET /api/override
- Override writes state file + immediately switches mode via library
- Supports configurable duration (1h, 2h, 4h, 8h, until_cancel)

v3.2.0 changes:
- Configurable check interval via CHECK_INTERVAL_MINUTES
- Schedule-aware peak transition checks pinned to exact times
- Guarantees mode switches happen before peak starts and after peak ends

Tasks:
- smart_decision.py: Every N minutes (configurable, default 15)
  + Pinned checks at PEAK_START - buffer and PEAK_END + 1 min
- generate_dashboard_data.py: Every 1 minute (dashboard updates)
- collect_weather_db.py: Every 15 minutes (if WEATHER_ENABLED) — writes to SQLite
- collect_pv_output.py: Every hour (if PVOUTPUT_ENABLED)
- collect_solar_enphase.py: Every 5 minutes per array (SQLite + dashboard JSON)
- daily_status_report.py: Daily at 4:30 PM (if EMAIL_ENABLED)
- generate_weekly_charts.py: Weekly on Sunday at 2:00 AM
- calculate_daily_savings.py: Daily at 00:05 AM (previous day)
- telemetry_reporter.py: Daily at 6:00 AM (if opted in, retry at 7:00 AM)

API:
- Internal HTTP server on port 8101 for dashboard operations
- POST /api/save-layout: Save solar array layout JSON
- POST /api/override: Activate manual mode override
- DELETE /api/override: Cancel active override
- GET /api/override: Get current override status
- POST /api/diagnostic-bundle: Generate sanitized diagnostic bundle for issue reporting
- GET /api/telemetry-consent: Get current telemetry consent status
- POST /api/telemetry-consent: Set telemetry consent (from dashboard modal)
"""
import schedule
import time
import subprocess
import sys
import os
import settings
import json
import asyncio
import threading
from datetime import datetime, timedelta
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
import csv
import io

# Add script directory to path for imports
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

# Import config to check enabled features
try:
    from config import config, configure_logging, VERSION
    CONFIG_LOADED = True
except ImportError:
    print("Warning: Could not load config, using defaults")
    CONFIG_LOADED = False
    VERSION = '0.0.0'

try:
    from rate_schedule import load_rate_schedule, schedule_available
    RATE_SCHEDULE_AVAILABLE = True
except ImportError:
    RATE_SCHEDULE_AVAILABLE = False


def log(message: str):
    """Print timestamped log message and store in DB."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_line = f"[{timestamp}] {message}"
    print(log_line, flush=True)

    # Write to DB
    try:
        import db as db_mod
        db_mod.store.scheduler_log(timestamp=timestamp, message=message)
    except Exception:
        pass


def run_script(script_name: str, description: str):
    """Run a Python script and log the result."""
    return run_script_with_args(script_name, [], description)


def _error_summary(stderr: str, max_lines: int = 3, max_chars: int = 300) -> list:
    """Last useful lines of a failed script's stderr.

    For a traceback: the innermost 'File ...' frame and the exception line.
    Otherwise: the last few non-empty lines. Each line is capped at max_chars.
    """
    lines = [l.rstrip() for l in stderr.strip().splitlines() if l.strip()]
    if not lines:
        return []
    if any(l.startswith('Traceback (most recent call last)') for l in lines):
        frames = [l.strip() for l in lines if l.lstrip().startswith('File "')]
        picked = ([frames[-1]] if frames else []) + [lines[-1].strip()]
    else:
        picked = [l.strip() for l in lines[-max_lines:]]
    return [l[:max_chars] for l in picked]


def run_script_with_args(script_name: str, args: list, description: str,
                         timeout: int = 300):
    """Run a Python script with optional arguments and log the result."""
    script_path = SCRIPT_DIR / script_name
    
    if not script_path.exists():
        log(f"WARNING: {description}: Script not found ({script_name})")
        return False
    
    log(f">> {description}: Starting...")
    
    try:
        result = subprocess.run(
            [sys.executable, str(script_path)] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(SCRIPT_DIR)
        )
        
        if result.returncode == 0:
            log(f"OK {description}: Completed successfully")
            if result.stdout.strip():
                # Print last line of output as summary
                last_line = result.stdout.strip().split('\n')[-1]
                log(f"  -> {last_line}")
            return True
        else:
            log(f"FAIL {description}: Failed (exit code {result.returncode})")
            if result.stderr.strip():
                # The cause is at the END of stderr (a traceback's last lines, or
                # the last message after INFO noise); the first 200 characters
                # used to show only "Traceback (most recent call last):".
                for line in _error_summary(result.stderr):
                    log(f"  -> Error: {line}")
            elif result.stdout.strip():
                # Some scripts print errors to stdout
                last_line = result.stdout.strip().split('\n')[-1]
                log(f"  -> Error: {last_line[:200]}")
            return False
            
    except subprocess.TimeoutExpired:
        log(f"FAIL {description}: Timed out after {timeout}s")
        return False
    except Exception as e:
        log(f"FAIL {description}: Exception - {e}")
        return False


def job_smart_decision():
    """Core automation - runs on configurable interval + peak transitions."""
    run_script("smart_decision.py", "Smart Decision")


def job_smart_decision_peak_start():
    """Critical pre-peak check - ensures mode is correct before peak begins."""
    log("--- PEAK TRANSITION CHECK: Pre-peak ---")
    run_script("smart_decision.py", "Smart Decision [pre-peak]")


def job_smart_decision_peak_end():
    """Critical post-peak check - restores home mode after peak ends."""
    log("--- PEAK TRANSITION CHECK: Post-peak ---")
    run_script("smart_decision.py", "Smart Decision [post-peak]")


_EB_WATCH_LAST_TRIGGER = None


def _read_soc_modbus():
    """Direct Modbus SOC read (register 1037, %x10). None on any failure."""
    try:
        from pymodbus.client import ModbusTcpClient
        c = ModbusTcpClient(host=config.MODBUS_HOST, port=config.MODBUS_PORT, timeout=3)
        if not c.connect():
            return None
        try:
            r = c.read_holding_registers(1037, count=1)
            if r.isError() or not r.registers:
                return None
            v = r.registers[0]
            return v / 10.0 if 0 < v <= 1000 else None
        finally:
            c.close()
    except Exception:
        return None


def job_eb_watch():
    """EB exit watch (v4.6.3) - runs every minute, normally a no-op.

    smart_decision leaves logs/eb_watch.json while the engine holds Emergency
    Backup toward a target SOC. EB charges ~1%/min but decisions run every
    30 min, so without this EB overshot its target by up to a full cycle
    (Sep 26: 75% target reached ~14:55, EB ran to 79% until the 15:00 cycle).
    When SOC reaches the target, run one decision cycle early; the engine's
    EB-complete logic then returns TOU. At most one early run per 5 minutes.
    """
    global _EB_WATCH_LAST_TRIGGER
    if not CONFIG_LOADED:
        return
    watch = Path(str(config.LOG_DIR)) / 'eb_watch.json'
    if not watch.exists():
        return
    try:
        w = json.loads(watch.read_text())
        target = float(w['target_soc_pct'])
        written = datetime.fromisoformat(w['written_at'])
    except Exception:
        watch.unlink(missing_ok=True)
        return
    now = datetime.now()
    if now - written > timedelta(hours=3):
        watch.unlink(missing_ok=True)
        return
    if _EB_WATCH_LAST_TRIGGER and now - _EB_WATCH_LAST_TRIGGER < timedelta(minutes=5):
        return
    soc = _read_soc_modbus() if getattr(config, 'MODBUS_ENABLED', False) else None
    if soc is None or soc < target:
        return
    _EB_WATCH_LAST_TRIGGER = now
    log(f"EB watch: SOC {soc:.1f}% >= target {target:.0f}% - running decision cycle early")
    watch.unlink(missing_ok=True)
    run_script("smart_decision.py", "Smart Decision [eb-target]")


def job_dashboard_data():
    """Dashboard data update - runs every minute.

    90s timeout (v4.6.3): the scheduler runs jobs serially, so a hung
    dashboard run used to hold up everything behind it — including the
    :00/:30 decision cycle — for the full 5 minutes."""
    run_script_with_args("generate_dashboard_data.py", [], "Dashboard Data", timeout=90)


def job_weather():
    """Legacy weather collection — DISABLED in v4.0 Iteration 2.
    Replaced by collect_weather_db.py which writes directly to SQLite.
    Kept as stub for backward compatibility if referenced elsewhere.
    """
    pass


def job_pvoutput():
    """PVOutput collection - runs hourly if enabled."""
    if CONFIG_LOADED and config.PVOUTPUT_ENABLED:
        run_script("collect_pv_output.py", "PVOutput Collection")
    else:
        pass  # Silently skip if not enabled


def job_solar_arrays():
    """Solar array data collection - runs every 5 minutes if any arrays configured.

    For Enphase arrays: collect_solar_enphase.py handles both SQLite storage
    and dashboard JSON generation in a single gateway call.
    For SolarEdge arrays: handled by collect_solaredge_panels.py separately.
    """
    if not CONFIG_LOADED:
        return
    
    # Multi-array mode: SOLAR_ARRAYS=house,barn
    solar_arrays = getattr(config, 'SOLAR_ARRAYS', '')
    if solar_arrays:
        for array_id in [a.strip() for a in solar_arrays.split(',') if a.strip()]:
            array_type_key = f'SOLAR_ARRAY_{array_id.upper()}_TYPE'
            array_type = settings.raw(array_type_key, 'enphase')
            if array_type == 'enphase':
                run_script_with_args(
                    "collect_solar_enphase.py",
                    ["--array-id", array_id],
                    f"Solar [{array_id}]"
                )
            elif array_type == 'solaredge':
                # SolarEdge barn collection is handled by collect_solaredge_panels.py
                # (job_solaredge_panels, every 15 min) which writes both
                # solaredge_panel_current.json AND solar_barn.json with real
                # serial numbers and health data. No need to run the old
                # collect_solaredge.py which used synthetic serial numbers.
                pass
            else:
                log(f"  Unknown solar array type '{array_type}' for {array_id}")
    # Legacy fallback: ENPHASE_ENABLED=true
    elif getattr(config, 'ENPHASE_ENABLED', False):
        run_script("collect_solar_enphase.py", "Enphase Solar Collection")


def job_daily_report():
    """Daily status report - runs at 4:30 PM if email enabled."""
    if CONFIG_LOADED and getattr(config, 'EMAIL_ENABLED', False):
        run_script("daily_status_report.py", "Daily Status Report")
    else:
        pass  # Silently skip if not enabled


def job_weekly_charts():
    """Weekly charts - runs Sunday at 2:00 AM."""
    run_script("generate_weekly_charts.py", "Weekly Charts")


def job_daily_savings():
    """Daily savings calculation - runs at 00:05 AM for the previous day."""
    run_script_with_args("calculate_daily_savings.py", ["--yesterday", "--quiet"], "Daily Savings")


def job_forecast_history_morning():
    """Record today's calibrated forecast and fill yesterday's actual."""
    run_script_with_args("record_forecast_history.py", ["morning"], "Forecast History [morning]")


def job_forecast_history_evening():
    """Record tomorrow's forecast as it stands the evening before."""
    run_script_with_args("record_forecast_history.py", ["evening"], "Forecast History [evening]")


def job_solaredge_panels():
    """SolarEdge per-panel data collection - runs every 15 minutes if enabled.
    
    Collects real per-optimizer energy data from the SolarEdge monitoring portal.
    Only 5 HTTP calls per run regardless of panel count. Data logged to CSV
    for health monitoring and anomaly detection.
    """
    if CONFIG_LOADED and getattr(config, 'SOLAREDGE_PANEL_MONITORING', False):
        run_script("collect_solaredge_panels.py", "SolarEdge Panel Monitoring")


def job_collect_solaredge_modbus():
    """SolarEdge inverter-level collector (Modbus TCP) - runs every 5 minutes.

    Reads both barn inverters over local SunSpec Modbus and writes
    solaredge_inverter_readings + solar_barn.json, tracking firmware in
    device_inventory on change. Replaces the broken cloud-portal path for
    live barn production. Inverter-level only — no per-optimizer data over
    Modbus (that remains a portal capability).
    """
    run_script("collect_solaredge_modbus.py", "SolarEdge Modbus Collection")


def job_solar_health():
    """Solar health monitor - runs daily after sunset.
    
    Analyzes all solar arrays (SolarEdge + Enphase) for panel health using
    historical data, recent production trends, and cyclical failure detection.
    Outputs solar_health_report.json for dashboard consumption and maintains
    a persistent watchlist for tracking intermittent failures.
    """
    run_script("solar_health_monitor.py", "Solar Health Monitor")


def job_collect_modbus_db():
    """SQLite Modbus collector - runs every 5 minutes.
    Stores parsed system readings + raw register blocks to franklin.db.
    Independent of existing data_sources.py Modbus reads.
    """
    run_script("collect_modbus.py", "SQLite Modbus Collection")


def job_collect_system_snapshot():
    """Modbus collection — runs every 5 minutes.
    Enphase collection is now handled by job_solar_arrays calling
    the consolidated collect_solar_enphase.py (SQLite + dashboard JSON).
    """
    run_script("collect_modbus.py", "SQLite Modbus Collection")


def job_collect_local():
    """Local connection reading every 5 minutes: the system record when Modbus
    is not configured, otherwise a local/Modbus comparison for reliability
    tracking (v4.7)."""
    run_script("collect_local.py", "Local Connection Collection")


def job_collect_weather_db():
    """SQLite Weather collector - runs every 15 minutes.
    Stores WU observations + updates daily aggregates in franklin.db.
    Sole weather collector — replaces retired collect_weather.py.
    """
    run_script("collect_weather_db.py", "SQLite Weather Collection")


def job_collect_device_inventory():
    """Device inventory collector - runs daily at 3:00 AM.
    Tracks serial numbers, firmware versions, and models across all systems.
    Only writes when something changes (firmware update, new device, etc).
    """
    run_script("collect_device_inventory.py", "Device Inventory Collection")


def job_collect_franklin_cloud():
    """Franklin cloud API collector - runs every 15 minutes.
    Enriches Modbus system_readings with cloud-only fields:
    per-battery SOC, energy totals, signal strength, charging breakdown.
    """
    run_script("collect_franklin_cloud.py", "Franklin Cloud Collection")


def job_collect_pv_output():
    """PVOutput daily collector - runs daily after midnight.
    Collects yesterday's production data from PVOutput.org API.
    Writes to both CSV (backward compat) and SQLite pvoutput_daily table.
    """
    run_script("collect_pv_output.py", "PVOutput Daily Collection")


def job_rollup_daily_energy():
    """Nightly rollup of system_readings into daily_energy_summary.
    Aggregates yesterday's 5-min readings into a single summary row
    for fast dashboard/report queries.
    """
    run_script("rollup_daily_energy.py", "Daily Energy Rollup")


def job_rebuild_system_profile():
    """Weekly rebuild of system_profile.json from database.

    The system profile contains learned charge curves, consumption patterns,
    and solar profiles used by the adaptive engine for time-to-charge
    estimates and gap calculations. Rebuilds from system_readings DB.
    """
    run_script_with_args("system_profile.py", ["--db"], "System Profile Rebuild")


def job_prune_logs():
    """Prune old scheduler_log and intelligence_log DB entries.
    Keeps 30 days of history to prevent unbounded growth.
    """
    try:
        import db as db_mod
        db_mod.prune_old_logs(days=30)
        log("Log pruning complete (30-day retention)")
    except Exception as e:
        log(f"Log pruning error (non-fatal): {e}")


def job_telemetry():
    """Anonymous telemetry — runs daily at 6:00 AM if opted in.

    Submits aggregate usage data to the private GitHub collection repo.
    Failure is silent — never impacts automation.
    """
    try:
        from telemetry_reporter import run_telemetry
        run_telemetry()
    except ImportError:
        pass  # telemetry_reporter.py not present — silently skip
    except Exception as e:
        log(f"  Telemetry error (non-fatal): {e}")


def job_telemetry_retry():
    """Telemetry retry — runs 1 hour after the daily job.

    Only actually retries if the daily run failed.
    """
    try:
        from telemetry_reporter import run_telemetry_retry
        run_telemetry_retry()
    except ImportError:
        pass
    except Exception as e:
        log(f"  Telemetry retry error (non-fatal): {e}")


def format_time(hour: int, minute: int) -> str:
    """Format hour:minute as HH:MM string for schedule library."""
    return f"{hour:02d}:{minute:02d}"


def _register(name, schedule_str):
    """Log a scheduled task and add it to REGISTERED_TASKS."""
    log(f"  - {name}: {schedule_str}")
    REGISTERED_TASKS.append({'name': name, 'schedule': schedule_str})


def setup_schedule():
    """Configure all scheduled tasks."""
    log("=" * 60)
    log("FranklinWH Automation Scheduler v" + VERSION)
    log("=" * 60)
    try:
        for _line in settings.startup_summary():
            log(_line)
    except Exception as _e:
        log(f"Config authority summary unavailable: {_e}")
    try:
        import solar_day as _sd
        _s = _sd.summary()
        _t = _s['today']
        log(f"Solar day: sunrise {_sd.fmt(_t['sunrise'])}, sunset {_sd.fmt(_t['sunset'])}; "
            f"production {_sd.fmt(_t['start'])}-{_sd.fmt(_t['end'])} "
            f"({_t['source']}, {_t['learned_days']} days); solar cap {_s['cap_kw']} kW")
    except Exception as _e:
        log(f"Solar day summary unavailable: {_e}")
    
    # Get scheduling config
    buffer_minutes = config.PEAK_TRANSITION_BUFFER_MINUTES if CONFIG_LOADED else 10
    
    # Show enabled features
    if CONFIG_LOADED:
        log("Enabled features:")
        log(f"  - Solar: {config.SOLAR_ENABLED}")
        log(f"  - TOU: {config.TOU_ENABLED}")
        log(f"  - Dynamic Pricing: {config.DYNAMIC_PRICING_ENABLED}")
        log(f"  - Weather: {config.WEATHER_ENABLED}")
        log(f"  - PVOutput: {config.PVOUTPUT_ENABLED}")
        solar_arrays = getattr(config, 'SOLAR_ARRAYS', '')
        if solar_arrays:
            log(f"  - Solar Arrays: {solar_arrays}")
        elif getattr(config, 'ENPHASE_ENABLED', False):
            log(f"  - Enphase Solar: True (legacy mode)")
        log(f"  - Email: {getattr(config, 'EMAIL_ENABLED', False)}")
        se_panel = getattr(config, 'SOLAREDGE_PANEL_MONITORING', False)
        if se_panel:
            log(f"  - SolarEdge Panel Monitoring: site {getattr(config, 'SOLAREDGE_SITE_ID', 'N/A')}")
        se_modbus = getattr(config, 'SOLAREDGE_MODBUS_ENABLED', False)
        if se_modbus:
            log(f"  - SolarEdge Modbus Collection: every 5 min (site {getattr(config, 'SOLAREDGE_SITE_ID', 'N/A')})")
        adaptive = getattr(config, 'ADAPTIVE_ENGINE_ENABLED', False)
        if adaptive:
            log(f"  - V4.0 Adaptive Engine: ENABLED")
        log(f"  - Home Mode: {config.HOME_MODE}")
    
    # Three-mode strategy notice (v4 with TOU as default)
    if CONFIG_LOADED and getattr(config, 'ADAPTIVE_ENGINE_ENABLED', False):
        log("")
        log("=" * 60)
        log("  V4.0 THREE-MODE STRATEGY — CONFIGURATION REQUIRED")
        log("  " + "-" * 56)
        log("  The v4 engine uses three modes:")
        log("    TOU            = Default (solar -> battery, grid -> home)")
        log("    Self-Consumption = Peak hours (battery powers home)")
        log("    Emergency Backup = Gap-fill only (grid charges battery)")
        log("")
        log("  REQUIRED: In the FranklinWH app, configure your TOU")
        log("  tariff so ALL time periods use 'aPower charges from solar'.")
        log("  Without this, TOU mode will NOT route solar to the battery.")
        log("=" * 60)
        log("")
    
    log("-" * 60)
    log("Scheduling tasks:")
    global REGISTERED_TASKS
    REGISTERED_TASKS = []
    
    # Core automation - clock-aligned at :00 and :30 every hour
    # Fixed at 30-minute intervals to stay within Franklin API rate limits.
    # Clock-aligned ensures predictable timing regardless of container start.
    schedule.every().hour.at(":00").do(job_smart_decision)
    schedule.every().hour.at(":30").do(job_smart_decision)
    _register("Smart Decision (v4.0)", "Every 30 minutes (clock-aligned at :00 and :30)")
    
    # Peak transition checks - pinned to exact times
    if CONFIG_LOADED and config.TOU_ENABLED:
        # Pre-peak check: PEAK_START - buffer minutes
        pre_peak_hour = config.PEAK_START_HOUR
        pre_peak_minute = 60 - buffer_minutes  # e.g., 55 for 5-minute buffer
        if pre_peak_minute >= 60:
            pre_peak_minute -= 60
        else:
            pre_peak_hour -= 1
            if pre_peak_hour < 0:
                pre_peak_hour = 23
        
        pre_peak_time = format_time(pre_peak_hour, pre_peak_minute)
        schedule.every().day.at(pre_peak_time).do(job_smart_decision_peak_start)
        _register("Smart Decision [pre-peak]", f"Daily at {pre_peak_time} ({buffer_minutes}min before peak)")
        
        # Post-peak check: PEAK_END hour + 1 minute
        post_peak_time = format_time(config.PEAK_END_HOUR, 1)
        schedule.every().day.at(post_peak_time).do(job_smart_decision_peak_end)
        _register("Smart Decision [post-peak]", f"Daily at {post_peak_time} (1min after peak ends)")
        
        # Secondary peak period if configured
        if config.PEAK2_START_HOUR and config.PEAK2_END_HOUR:
            pre_peak2_hour = config.PEAK2_START_HOUR
            pre_peak2_minute = 60 - buffer_minutes
            if pre_peak2_minute >= 60:
                pre_peak2_minute -= 60
            else:
                pre_peak2_hour -= 1
                if pre_peak2_hour < 0:
                    pre_peak2_hour = 23
            
            pre_peak2_time = format_time(pre_peak2_hour, pre_peak2_minute)
            schedule.every().day.at(pre_peak2_time).do(job_smart_decision_peak_start)
            _register("Smart Decision [pre-peak2]", f"Daily at {pre_peak2_time}")
            
            post_peak2_time = format_time(config.PEAK2_END_HOUR, 1)
            schedule.every().day.at(post_peak2_time).do(job_smart_decision_peak_end)
            _register("Smart Decision [post-peak2]", f"Daily at {post_peak2_time}")
    
    # Dashboard data - every minute
    schedule.every(1).minutes.do(job_dashboard_data)
    _register("Dashboard Data", "Every 1 minute")

    # EB exit watch - no-op unless the engine is holding EB toward a target
    schedule.every(1).minutes.do(job_eb_watch)
    _register("EB Exit Watch", "Every 1 minute (only acts during engine EB)")
    
    # Weather — legacy collect_weather.py removed in Iteration 2
    # Weather data now comes exclusively from collect_weather_db.py (SQLite)
    # which is scheduled below in the SQLite collectors section
    
    # PVOutput - hourly (if enabled)
    if CONFIG_LOADED and config.PVOUTPUT_ENABLED:
        schedule.every().hour.at(":05").do(job_pvoutput)
        _register("PVOutput Collection", "Hourly at :05")
    
    # Solar arrays - every 5 minutes (if any configured)
    solar_arrays = getattr(config, 'SOLAR_ARRAYS', '') if CONFIG_LOADED else ''
    enphase_legacy = getattr(config, 'ENPHASE_ENABLED', False) if CONFIG_LOADED else False
    if solar_arrays or enphase_legacy:
        schedule.every(5).minutes.do(job_solar_arrays)
        if solar_arrays:
            _register("Solar [house]", f"Every 5 min")
        else:
            _register("Enphase Solar Collection", "Every 5 minutes (legacy)")
    
    # SolarEdge panel monitoring - every 15 minutes (if enabled)
    # Separate from the solar array collection above; this collects real
    # per-optimizer energy + color health data for anomaly detection.
    # The portal path (track 2) is revived (Cognito /services/ energy API).
    # The collector self-gates its solar_barn.json write when Modbus is
    # enabled (Modbus owns production), writing only the health overlay
    # solaredge_panel_current.json, so both jobs run without clobbering.
    se_modbus_enabled = getattr(config, 'SOLAREDGE_MODBUS_ENABLED', False) if CONFIG_LOADED else False
    if CONFIG_LOADED and getattr(config, 'SOLAREDGE_PANEL_MONITORING', False):
        schedule.every(15).minutes.do(job_solaredge_panels)
        _scope = "health overlay only" if se_modbus_enabled else "owns barn JSON"
        _register("SolarEdge Panel Monitoring",
                  f"Every 15 minutes (site {config.SOLAREDGE_SITE_ID}, {_scope})")
    
    # Daily report - 4:30 PM (if email enabled)
    if CONFIG_LOADED and getattr(config, 'EMAIL_ENABLED', False):
        schedule.every().day.at("16:30").do(job_daily_report)
        _register("Daily Status Report", "Daily at 4:30 PM")
    
    # Daily savings - 00:05 AM (calculates previous day's savings with full data)
    schedule.every().day.at("00:05").do(job_daily_savings)
    _register("Daily Savings", "Daily at 00:05 AM (previous day)")

    # Forecast history - durable forecast-vs-actual record (logs prune at 30 days)
    if CONFIG_LOADED and getattr(config, 'FORECAST_ENABLED', False):
        schedule.every().day.at("06:40").do(job_forecast_history_morning)
        schedule.every().day.at("20:40").do(job_forecast_history_evening)
        _register("Forecast History", "Daily at 06:40 (today + yesterday actual) and 20:40 (tomorrow)")
    
    # Solar health monitor - 20:30 (after sunset, full day's data available)
    # Runs for all solar arrays regardless of type (SolarEdge, Enphase, or both)
    solar_arrays = getattr(config, 'SOLAR_ARRAYS', '') if CONFIG_LOADED else ''
    enphase_legacy_health = getattr(config, 'ENPHASE_ENABLED', False) if CONFIG_LOADED else False
    se_panel_health = getattr(config, 'SOLAREDGE_PANEL_MONITORING', False) if CONFIG_LOADED else False
    if solar_arrays or enphase_legacy_health or se_panel_health:
        schedule.every().day.at("20:30").do(job_solar_health)
        _register("Solar Health Monitor", "Daily at 8:30 PM")
    
    # Weekly charts retired — replaced by interactive Analytics tab
    
    # SQLite data collectors
    # Modbus + Enphase run back-to-back in a single job for time-aligned data
    modbus_enabled = getattr(config, 'MODBUS_ENABLED', False) if CONFIG_LOADED else False
    if modbus_enabled and Path(SCRIPT_DIR / "collect_modbus.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every(5).minutes.do(job_collect_system_snapshot)
        _register("SQLite Modbus Collection", "Every 5 min")
    local_enabled = getattr(config, 'LOCAL_ENABLED', True) if CONFIG_LOADED else True
    if local_enabled and Path(SCRIPT_DIR / "collect_local.py").exists():
        schedule.every(5).minutes.do(job_collect_local)
        _register("Local Connection Collection", "Every 5 min")
    if se_modbus_enabled and Path(SCRIPT_DIR / "collect_solaredge_modbus.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every(5).minutes.do(job_collect_solaredge_modbus)
        _register("SolarEdge Modbus Collection", "Every 5 min")
    if Path(SCRIPT_DIR / "collect_weather_db.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        if CONFIG_LOADED and getattr(config, 'WEATHER_ENABLED', False):
            schedule.every(15).minutes.do(job_collect_weather_db)
            _register("SQLite Weather Collection", "Every 15 minutes")
    if Path(SCRIPT_DIR / "collect_device_inventory.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every().day.at("03:00").do(job_collect_device_inventory)
        _register("Device Inventory Collection", "Daily at 3:00 AM")
    if Path(SCRIPT_DIR / "collect_franklin_cloud.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every(15).minutes.do(job_collect_franklin_cloud)
        _register("Franklin Cloud Collection", "Every 15 minutes")
    if Path(SCRIPT_DIR / "collect_pv_output.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        if CONFIG_LOADED and getattr(config, 'PVOUTPUT_ENABLED', False):
            schedule.every().day.at("00:15").do(job_collect_pv_output)
            _register("PVOutput Daily Collection", "Daily at 00:15 AM")
    if Path(SCRIPT_DIR / "rollup_daily_energy.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every().day.at("00:10").do(job_rollup_daily_energy)
        _register("Daily Energy Rollup", "Daily at 00:10 AM")
    if Path(SCRIPT_DIR / "db.py").exists():
        schedule.every().day.at("03:30").do(job_prune_logs)
        _register("Log Pruning", "Daily at 3:30 AM (30-day retention)")

    if Path(SCRIPT_DIR / "system_profile.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        schedule.every().sunday.at("03:00").do(job_rebuild_system_profile)
        _register("System Profile Rebuild", "Weekly Sunday at 3:00 AM (from DB)")
    
    # Anonymous telemetry — daily at 6:00 AM + retry at 7:00 AM
    # Only runs if user has opted in (consent file or .env)
    schedule.every().day.at("06:00").do(job_telemetry)
    schedule.every().day.at("07:00").do(job_telemetry_retry)
    telemetry_status = 'unknown'
    try:
        from telemetry_reporter import get_consent_status
        telemetry_status = get_consent_status().get('status', 'unknown')
    except ImportError:
        telemetry_status = 'not installed'
    _register("Telemetry", f"Daily at 6:00 AM (status: {telemetry_status})")
    
    log("-" * 60)
    log("Scheduler ready. Running initial tasks...")
    
    # Clean up startup grace flag so first smart_decision run observes only
    # This prevents aggressive mode switches on container restart
    try:
        grace_flag = Path(str(config.LOG_DIR)) / "startup_grace.flag" if CONFIG_LOADED else SCRIPT_DIR.parent / "logs" / "startup_grace.flag"
        if grace_flag.exists():
            grace_flag.unlink()
            log("Startup grace flag reset — first decision cycle will observe only")
    except Exception as e:
        log(f"Warning: Could not reset startup grace flag: {e}")
    
    # Run core tasks immediately on startup
    # Rebuild system profile FIRST so smart_decision loads fresh data
    if Path(SCRIPT_DIR / "system_profile.py").exists() and Path(SCRIPT_DIR / "db.py").exists():
        job_rebuild_system_profile()
    job_smart_decision()
    job_dashboard_data()
    
    log("-" * 60)
    log("Initial tasks complete. Entering scheduled loop...")
    log("=" * 60)


# ===== Internal API Server =====
API_PORT = int(os.getenv('API_PORT', '8101'))
DOCKER_START_TIME = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
REGISTERED_TASKS = []
DATA_DIR = SCRIPT_DIR.parent / (os.getenv('DATA_DIR', '') or 'data')
WEB_DIR_PATH = SCRIPT_DIR.parent / (os.getenv('WEB_DIR', '') or 'web')
# Handle absolute Docker paths
if os.getenv('DATA_DIR', '').startswith('/'):
    DATA_DIR = Path(os.getenv('DATA_DIR'))
if os.getenv('WEB_DIR', '').startswith('/'):
    WEB_DIR_PATH = Path(os.getenv('WEB_DIR'))


if CONFIG_LOADED:
    OVERRIDE_FILE = Path(str(config.LOG_DIR)) / "override.json"
else:
    OVERRIDE_FILE = SCRIPT_DIR.parent / "logs" / "override.json"


async def _do_mode_switch(mode_name: str) -> bool:
    """Switch the gateway to the specified mode and confirm it on the hardware.

    v4.7: goes through the shared DataSourceManager, so overrides use the
    same channel order as the engine (local connection, then the cloud with
    saved-token reuse) and only report success when the aGate confirms.

    Args:
        mode_name: 'emergency_backup', 'self_consumption', or 'time_of_use'
    """
    if mode_name not in ('emergency_backup', 'self_consumption', 'time_of_use'):
        raise ValueError(f"Unknown mode: {mode_name}")
    from data_sources import DataSourceManager
    mgr = DataSourceManager()
    ok = await mgr.switch_mode(mode_name)
    log(f"  Mode switch to {mode_name}: {'confirmed' if ok else 'FAILED'}")
    return ok


def _refresh_dashboard_data():
    """Rebuild power_dashboard_data.json now (after an override switch) so the
    mode badge updates within seconds instead of at the next minute tick."""
    try:
        subprocess.run([sys.executable, str(SCRIPT_DIR / 'generate_dashboard_data.py')],
                       capture_output=True, timeout=60, cwd=str(SCRIPT_DIR))
    except Exception as e:
        log(f"  Dashboard refresh after switch failed: {e}")


def switch_mode_sync(mode_name: str) -> bool:
    """Synchronous wrapper for mode switching."""
    try:
        return asyncio.run(_do_mode_switch(mode_name))
    except Exception as e:
        log(f"  Mode switch error: {e}")
        return False


def write_override(data: dict):
    """Write override state to file."""
    OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(OVERRIDE_FILE, 'w') as f:
        json.dump(data, f, indent=2)
    # An override start, end or expiry changes the aGate mode outside the engine.
    # Clear the engine's re-issue cooldown so its next decision is sent even when
    # it matches the engine's last switch (12-02: EB override cancelled 4 min after
    # an engine TOU switch; "time_of_use already sent" left the aGate in EB).
    try:
        (OVERRIDE_FILE.parent / "last_mode_switch.txt").unlink(missing_ok=True)
    except Exception:
        pass


def read_override() -> dict:
    """Read current override state."""
    try:
        if OVERRIDE_FILE.exists():
            with open(OVERRIDE_FILE, 'r') as f:
                return json.load(f)
    except Exception:
        pass
    return {'active': False}


def _read_latest_soc() -> float:
    """Read latest SOC for override SOC checks, with cloud fallback.

    Resolution order:
      1. Most recent system_readings row within last 30 minutes with non-NULL soc_pct
      2. Direct Franklin cloud API call (cached for 30 sec to avoid hammering)

    Returns SOC percentage or None if both sources unavailable.
    """
    # Try DB first
    try:
        import sqlite3
        db_path = SCRIPT_DIR.parent / 'data' / 'franklin.db'
        if db_path.exists():
            conn = sqlite3.connect(str(db_path), timeout=5)
            # Container runs PST but SQLite date('now') is UTC — compute cutoff in Python
            cutoff = (datetime.now() - timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
            row = conn.execute(
                "SELECT soc_pct FROM system_readings "
                "WHERE soc_pct IS NOT NULL AND timestamp >= ? "
                "ORDER BY id DESC LIMIT 1",
                (cutoff,)
            ).fetchone()
            conn.close()
            if row and row[0] is not None:
                return float(row[0])
    except Exception:
        pass

    # DB miss or stale — try cloud API with 30 sec cache
    try:
        from local_gateway import LocalGateway
        gw = LocalGateway()
        if gw.enabled:
            soc = gw.read().get('soc_pct')
            if soc is not None:
                return float(soc)
    except Exception:
        pass

    return _read_soc_from_cloud()


# Module-level cache for cloud SOC fallback
_soc_cloud_cache = {'value': None, 'ts': 0.0}
_SOC_CLOUD_CACHE_TTL = 30.0


def _read_soc_from_cloud() -> float:
    """Cloud API fallback for SOC. Cached for 30 sec to avoid hammering."""
    now_ts = time.time()
    cached = _soc_cloud_cache.get('value')
    if cached is not None and (now_ts - _soc_cloud_cache.get('ts', 0)) < _SOC_CLOUD_CACHE_TTL:
        return cached

    try:
        username = getattr(config, 'FRANKLIN_USERNAME', '')
        password = getattr(config, 'FRANKLIN_PASSWORD', '')
        gateway_id = getattr(config, 'FRANKLIN_GATEWAY_ID', '')
        if not all([username, password, gateway_id]):
            return None

        from cloud_token import make_client

        async def _fetch():
            client = make_client(username, password, gateway_id)
            return await client.get_stats()

        stats = asyncio.run(_fetch())
        if stats and hasattr(stats, 'current'):
            soc = float(stats.current.battery_soc)
            _soc_cloud_cache['value'] = soc
            _soc_cloud_cache['ts'] = now_ts
            return soc
    except Exception as e:
        log(f"  Cloud SOC fallback failed: {e}")
    return None


# =============================================================================
# v4.6 Settings API — read-only configuration views + validation
# =============================================================================
# Backed by the Phase 1 config tables (config_store) and the Phase 2 canonical
# rate resolver (rate_config). Read-only by design for v4.6: the page shows
# the truth and flags conflicts; editing comes with the guided setup (v4.7+).

try:
    import config_store as _cfgstore
    import rate_config as _rateconf
    _V46_SETTINGS_AVAILABLE = True
except ImportError:
    _V46_SETTINGS_AVAILABLE = False

_ARRAY_SECRET_KEYS = ('password', 'api_key', 'email')


def _v46_unavailable():
    return {'available': False,
            'reason': 'v4.6 config modules not present (config_store/rate_config)'}


def settings_config_payload():
    """app_config grouped by category, secrets redacted, plus migration state."""
    if not _V46_SETTINGS_AVAILABLE:
        return _v46_unavailable()
    try:
        # Every registry setting with the value that applies, including the
        # ones left at their built-in default (no row). Listing only stored
        # rows showed defaulted settings as null on the dashboard.
        import config_review
        store = config_review._store_rows()
        if not store:
            return {'available': False,
                    'reason': 'app_config empty — run migrate_v46.py'}
        eff = settings.effective_settings(store)
        categories = {}
        for e in eff:
            categories.setdefault(e['category'] or 'other', []).append({
                'key': e['key'], 'value': settings.coerce(e['value'], e['type'], None),
                'type': e['type'], 'source': e['source'], 'stored': e['stored'],
                'secret': False, 'description': e['help'], 'updated_at': e['updated_at'],
            })
        st = _cfgstore.app_state
        return {
            'available': True,
            'authority': st.get('config.authority') or 'env',
            'review_completed_at': st.get('review.completed_at'),
            'review_completed_version': st.get('review.completed_version'),
            'store_written_at': config_review.store_written_at(),
            'schema_version': st.get('schema_version'),
            'migrated_at': st.get('migration.phase1_completed_at'),
            'categories': categories,
            'counts': {
                'total': len(eff),
                'set': sum(1 for e in eff if e['stored']),
                'defaults': sum(1 for e in eff if not e['stored']),
                'from_env': sum(1 for e in eff if e['stored'] and e['source'] == 'env'),
                'user_edited': sum(1 for e in eff if e['stored'] and e['source'] == 'user'),
                'orphans': len(settings.orphan_store_keys(store)),
            },
        }
    except Exception as e:
        return {'available': False, 'reason': str(e)}


def settings_arrays_payload():
    """solar_arrays with credentials masked for the wire."""
    if not _V46_SETTINGS_AVAILABLE:
        return _v46_unavailable()
    try:
        out = []
        for a in _cfgstore.solar_arrays.all(enabled_only=False):
            cfg = {k: ('********' if k in _ARRAY_SECRET_KEYS and v else v)
                   for k, v in (a.get('config') or {}).items()}
            out.append({
                'array_id': a['array_id'], 'name': a['name'],
                'type': a['array_type'],
                'charges_battery': a['charges_battery'],
                'exports': a['exports'],
                'gateway_id': a['gateway_id'],
                'capacity_kw': a['capacity_kw'],
                'capacity_kwp': a['capacity_kwp'],
                'enabled': a['enabled'],
                'config': cfg,
            })
        return {'available': True, 'arrays': out}
    except Exception as e:
        return {'available': False, 'reason': str(e)}


def settings_rate_plan_payload():
    """Active plan, seasons with merged tier rates, windows, today's resolution."""
    if not _V46_SETTINGS_AVAILABLE:
        return _v46_unavailable()
    try:
        plan = _cfgstore.rate_plans.get_active_plan()
        if not plan:
            return {'available': False,
                    'reason': 'no rate plan imported — run migrate_v46.py'}
        pid = plan['id']
        seasons = []
        for s in _cfgstore.rate_plans.get_seasons(pid):
            windows = _cfgstore.rate_plans.get_windows(pid, s['id'])
            seasons.append({
                'name': s['name'], 'months': s['months'],
                'tier_rates_cents': _cfgstore.rate_plans.get_tier_rates(pid, s['id']),
                'windows': [{'tier': w['tier'], 'start': w['start_time'],
                             'end': w['end_time'], 'days': w['days']}
                            for w in windows],
            })
        today = datetime.now().strftime('%Y-%m-%d')
        res = _rateconf.resolve_rates(today)
        win = _rateconf.peak_window_for_date(today)
        return {
            'available': True,
            'plan': {'name': plan['name'],
                     'export_capable': bool(plan['export_capable']),
                     'net_metering': plan['net_metering'],
                     'default_tier': plan['default_tier'],
                     'imported_at': plan['imported_at']},
            'base_tier_rates_cents': _cfgstore.rate_plans.get_tier_rates(pid, None),
            'seasons': seasons,
            'today': {
                'date': today,
                'label': res.label if res else None,
                'season': res.season if res else None,
                'tier_rates_cents': res.tier_rates_cents if res else None,
                'source': res.source if res else None,
                'peak_window': ({'start': win.start, 'end': win.end,
                                 'days': win.days_mode()} if win else None),
            },
        }
    except Exception as e:
        return {'available': False, 'reason': str(e)}


def settings_recommendations_payload():
    """The v4.6 validation checks: config-correctness conflicts and warnings.

    Severities: 'conflict' (active disagreement driving behavior),
    'warning' (probable misconfiguration), 'info' (worth knowing), 'ok'.
    """
    if not _V46_SETTINGS_AVAILABLE:
        return _v46_unavailable()
    recs = []

    def add(severity, code, title, detail):
        recs.append({'severity': severity, 'code': code,
                     'title': title, 'detail': detail})

    try:
        cfg = _cfgstore.app_config
        if not cfg.get_row('battery.capacity_kwh'):
            add('warning', 'not_migrated', 'Configuration not migrated',
                'app_config is empty — run migrate_v46.py to populate the '
                'v4.6 configuration store.')
            return {'available': True, 'recommendations': recs}

        # --- #26: engine peak window vs legacy env ---
        try:
            from config import config as _envcfg
            conflict = _rateconf.check_env_window_conflict(
                _envcfg.PEAK_START_HOUR, _envcfg.PEAK_END_HOUR)
            if conflict:
                add('conflict', 'peak_window_env_mismatch',
                    'Legacy env peak window disagrees with rate schedule', conflict)
            else:
                w = _rateconf.peak_window_for_date(datetime.now())
                if w:
                    add('ok', 'peak_window',
                        f'Engine peak window: {w.start}-{w.end}',
                        f'Engine follows the rate schedule window '
                        f'({w.source}{", season=" + w.season if w.season else ""}); '
                        f'legacy env values agree.')
        except Exception as e:
            add('info', 'peak_window_check_failed',
                'Peak window check unavailable', str(e))

        # --- #21 Item A: SOLAR_EXPORT strategy vs plan/NEM ---
        # Registry settings resolve through settings.get, so a setting at its
        # built-in default (no row) is still seen.
        solar_export = bool(settings.get('solar.export'))
        nem = {'net_metering': 'nem2', 'net_billing': 'nem3'}.get(
            settings.get('billing.export_compensation') or '', '')
        plan = _cfgstore.rate_plans.get_active_plan()
        export_capable = bool(plan and plan['export_capable'])
        strategy = ('export-friendly (continuous-target subsystem SKIPPED; '
                    'engine ensures peak coverage via charging-gap path, '
                    'surplus exports)') if solar_export else \
                   ('self-consumption / storage optimization '
                    '(continuous-target subsystem ACTIVE; grid charging '
                    'capped at the taper ceiling)')
        add('info', 'engine_path',
            f'Active charging strategy: '
            f'{"export-friendly" if solar_export else "self-consumption"}',
            f'solar.export={solar_export} selects the engine path: {strategy}. '
            f'This is a STRATEGY flag, not a capability flag (#21).')
        if export_capable and nem in ('nem1', 'nem2', '1:1', 'nem 1.0', 'nem 2.0') \
                and not solar_export:
            add('warning', 'export_strategy_mismatch',
                'Export-capable on 1:1 net metering but export strategy is off',
                f'Plan is export-capable with {nem or "1:1"} net metering, but '
                f'solar.export=false keeps the engine in self-consumption mode. '
                f'If export credits are near-retail, solar.export=true may be '
                f'better economics. (NEM 3.0 users: false is correct.)')
        elif solar_export and plan and not export_capable:
            add('warning', 'export_without_capability',
                'Export strategy enabled on a non-export plan',
                'solar.export=true but the rate plan is marked non-export — '
                'the engine will skip headroom management for export credits '
                'the plan cannot earn.')

        # --- #18 family: season coverage / overlap ---
        if plan:
            covered = {}
            for s in _cfgstore.rate_plans.get_seasons(plan['id']):
                for m in s.get('months', []):
                    covered.setdefault(m, []).append(s['name'])
            if covered:
                missing = [m for m in range(1, 13) if m not in covered]
                overlaps = {m: n for m, n in covered.items() if len(n) > 1}
                if missing:
                    add('warning', 'season_gap',
                        f'Months not covered by any season: {missing}',
                        'Base tier rates and year-round windows apply in these '
                        'months — verify that is intended.')
                if overlaps:
                    add('warning', 'season_overlap',
                        f'Months claimed by multiple seasons: {sorted(overlaps)}',
                        f'{overlaps} — first match wins; fix the season month '
                        f'lists in the rate schedule.')
                if not missing and not overlaps:
                    add('ok', 'seasons',
                        'Season definitions cover all 12 months with no overlap',
                        f'{len(covered and set(sum(covered.values(), [])))} season(s) '
                        f'validated.')

        # --- arrays: unreviewed classification ---
        arrays = _cfgstore.solar_arrays.all(enabled_only=False)
        unreviewed = [a['array_id'] for a in arrays
                      if a['charges_battery'] is None or a['exports'] is None]
        if unreviewed:
            add('warning', 'arrays_unreviewed',
                f'Array classification needs review: {", ".join(unreviewed)}',
                'charges_battery and/or exports is unset for these arrays. '
                'The engine must know which array feeds the battery.')

        # --- battery capacity consistency ---
        cap = settings.get('battery.capacity_kwh')
        count = settings.get('battery.count')
        if cap and count:
            try:
                from system_profile import APOWER_KWH_PER_UNIT_RANGE as _rng, measured_capacity_kwh
            except Exception:
                _rng, measured_capacity_kwh = (12.5, 15.5), None
            per_unit = cap / count
            if not (_rng[0] <= per_unit <= _rng[1]):
                add('warning', 'capacity_mismatch',
                    f'battery.capacity_kwh ({cap}) vs battery.count ({count})',
                    f'{per_unit:.1f} kWh per unit is outside the usual {_rng[0]}–{_rng[1]} kWh '
                    f'for an aPower (original 13.6 kWh rated; aPower 2 15 kWh rated, about '
                    f'14.2 kWh usable). Verify the count or the capacity.')
            meas = measured_capacity_kwh() if measured_capacity_kwh else None
            if meas:
                diff = (cap - meas['kwh']) / meas['kwh'] * 100.0
                detail = (f"Your battery delivered {meas['kwh']} kWh per 100% SOC over "
                          f"{meas['n']} evenings (range {meas['low']}–{meas['high']}); "
                          f"configured {cap} kWh.")
                if diff > 5:
                    add('warning', 'capacity_measured',
                        f'Configured capacity is {diff:.0f}% above what the battery delivers',
                        detail + ' Too high makes the engine plan on energy that isn\'t '
                        'there; set it to the measured value.')
                elif diff < -8:
                    add('info', 'capacity_measured',
                        f'Configured capacity is {-diff:.0f}% below what the battery delivers',
                        detail + ' Conservative (the engine charges a little more than '
                        'needed); the measured value is more accurate.')
                else:
                    add('ok', 'capacity_measured',
                        f'Battery capacity matches measured ({meas["kwh"]} kWh)', detail)

        # --- solar capacity semantics (battery-connected only) ---
        solar_cap = settings.get('solar.capacity_kw')
        bc = [a for a in arrays if a['charges_battery'] == 1]
        if solar_cap and bc:
            bc_kw = sum(a['capacity_kw'] or 0 for a in bc)
            bc_kwp = sum(a['capacity_kwp'] or 0 for a in bc)
            ceiling = max(bc_kw, bc_kwp)
            if ceiling and solar_cap > ceiling * 1.25:
                add('warning', 'solar_capacity_semantic',
                    f'solar.capacity_kw ({solar_cap}) exceeds battery-connected '
                    f'capacity ({ceiling})',
                    f'solar.capacity_kw should describe ONLY the battery-connected '
                    f'array ({", ".join(a["array_id"] for a in bc)} = {bc_kw} kW AC '
                    f'/ {bc_kwp} kWp DC). A larger value usually means '
                    f'separately-metered arrays were summed in — the engine then '
                    f'overestimates chargeable solar.')

        # --- settings at their built-in default (same count as the dashboard
        # and the commit summary) ---
        import config_review
        eff = settings.effective_settings(config_review._store_rows())
        defaults = [e['key'] for e in eff if not e['stored']]
        reviewed = _cfgstore.app_state.get('review.completed_at')
        if defaults:
            add('info', 'unreviewed_defaults',
                f'{len(defaults)} of {len(eff)} settings use the built-in default' +
                (f' (reviewed {reviewed})' if reviewed else ' (never explicitly set)'),
                ', '.join(sorted(defaults)))

        if not any(r['severity'] in ('conflict', 'warning') for r in recs):
            add('ok', 'all_clear', 'No configuration conflicts detected',
                'All validation checks passed.')
    except Exception as e:
        add('info', 'validation_error', 'Validation run incomplete', str(e))

    order = {'conflict': 0, 'warning': 1, 'info': 2, 'ok': 3}
    recs.sort(key=lambda r: order.get(r['severity'], 9))
    return {'available': True, 'recommendations': recs}


class APIHandler(BaseHTTPRequestHandler):
    """Handles dashboard save and override operations."""

    def log_message(self, format, *args):
        log(f"  API: {args[0]}")

    def _cors_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors_headers()
        self.end_headers()

    def _json_response(self, code, data):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self._cors_headers()
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/api/override':
            self._get_override()
        elif path == '/api/telemetry-consent':
            self._get_telemetry_consent()
        elif path.startswith('/api/system-readings'):
            self._get_system_readings()
        elif path == '/api/db-stats':
            self._get_db_stats()
        elif path == '/api/docker-start':
            self._json_response(200, {'docker_start': DOCKER_START_TIME})
        elif path == '/api/version':
            self._json_response(200, {'version': VERSION})
        elif path == '/api/scheduler-tasks':
            self._json_response(200, {'tasks': REGISTERED_TASKS})
        elif path.startswith('/api/scheduler-logs'):
            self._get_log_entries('scheduler')
        elif path.startswith('/api/intelligence-logs'):
            self._get_log_entries('intelligence')
        elif path == '/api/engine-metrics':
            self._get_engine_metrics()
        elif path.startswith('/api/chart-data'):
            self._get_chart_data()
        elif path.startswith('/api/decision-log'):
            self._get_decision_log()
        elif path.startswith('/api/chart-dates'):
            self._get_chart_dates()
        elif path.startswith('/api/peak-config'):
            self._get_peak_config()
        elif path == '/api/v1/settings/config':
            self._json_response(200, settings_config_payload())
        elif path == '/api/v1/settings/arrays':
            self._json_response(200, settings_arrays_payload())
        elif path == '/api/v1/settings/rate-plan':
            self._json_response(200, settings_rate_plan_payload())
        elif path == '/api/v1/settings/recommendations':
            self._json_response(200, settings_recommendations_payload())
        elif path == '/api/v1/review':
            try:
                import config_review
                self._json_response(200, config_review.review_payload())
            except Exception as e:
                self._json_response(200, {'available': False, 'reason': str(e)})
        elif path == '/api/v1/regions':
            import regions
            self._json_response(200, {'scheme': 'iso3166-1', 'countries': [
                {'code': c, 'name': n} for c, n in regions.ordered()]})
        elif path == '/api/v1/review/status':
            try:
                import config_commit
                self._json_response(200, config_commit.status())
            except Exception as e:
                self._json_response(500, {'error': str(e)})
        elif path.startswith('/api/data-export/available'):
            self._get_data_export_available()
        elif path.startswith('/api/data-export'):
            self._get_data_export()
        else:
            self._json_response(404, {'error': 'Not found'})

    def do_POST(self):
        if self.path == '/api/save-layout':
            self._save_layout()
        elif self.path == '/api/override':
            self._set_override()
        elif self.path == '/api/override/cancel':
            self._cancel_override()
        elif self.path == '/api/diagnostic-bundle':
            self._generate_diagnostic_bundle()
        elif self.path == '/api/telemetry-consent':
            self._set_telemetry_consent()
        elif self.path == '/api/v1/review/commit':
            self._review_commit()
        elif self.path == '/api/v1/review/rollback':
            self._review_rollback()
        elif self.path == '/api/v1/review/test':
            self._review_test()
        else:
            self._json_response(404, {'error': 'Not found'})

    # ---- v4.7 configuration review: commit / rollback / live tests ----------

    def _read_json_body(self, limit=256 * 1024):
        length = int(self.headers.get('Content-Length', 0) or 0)
        if length > limit:
            raise ValueError('request too large')
        body = self.rfile.read(length) if length else b'{}'
        data = json.loads(body or b'{}')
        if not isinstance(data, dict):
            raise ValueError('expected a JSON object')
        return data

    def _review_commit(self):
        try:
            payload = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as e:
            self._json_response(400, {'ok': False, 'reason': f'Bad request: {e}'})
            return
        try:
            import config_commit
            edits = payload.get('edits') or {}
            choices = payload.get('choices') or {}
            if not isinstance(edits, dict) or not isinstance(choices, dict):
                raise config_commit.CommitRefused(400, 'edits and choices must be objects')
            result = config_commit.commit(edits, choices, dry_run=bool(payload.get('dry_run')))
            self._json_response(200, result)
            try:
                self._log_commit(result)
            except Exception as le:
                log(f"Review commit: done (summary log failed: {le})")
        except Exception as e:
            code = getattr(e, 'code', 500)
            reason = getattr(e, 'reason', str(e))
            errors = getattr(e, 'errors', [])
            log(f"Review commit refused ({code}): {reason}" +
                (f" [{'; '.join(errors[:5])}]" if errors else ''))
            self._json_response(code, {'ok': False, 'reason': reason, 'errors': errors})

    def _log_commit(self, result):
        s = result['summary']
        if result.get('dry_run'):
            log(f"Review commit dry run: {s['settings_written']} settings, "
                f"{len(s['arrays'])} arrays, {s['rate_edits']} rate edits")
        else:
            log(f"REVIEW COMMITTED: {s['settings_written']} settings written, "
                f"{s['settings_at_default']} at default, arrays {', '.join(s['arrays']) or '-'}, "
                f"{s['rate_edits']} rate edits, {len(s['differ_from_env'])} differ from .env; "
                f"snapshot {s['snapshot']}; authority {s['previous_authority']} -> store; "
                f"restarting")

    def _review_rollback(self):
        try:
            import config_commit
            result = config_commit.rollback_to_env()
            log(f"REVIEW ROLLBACK: authority {result['previous_authority']} -> env "
                f"(store data kept); restarting")
            self._json_response(200, result)
        except Exception as e:
            log(f"Review rollback failed: {e}")
            self._json_response(500, {'ok': False, 'reason': str(e)})

    def _review_test(self):
        try:
            args = self._read_json_body(limit=8 * 1024)
        except (ValueError, json.JSONDecodeError) as e:
            self._json_response(400, {'ok': False, 'message': f'Bad request: {e}'})
            return
        allowed = ('test', 'host', 'ip', 'array_id', 'station_id', 'system_ids', 'site_id',
                   'lat', 'lon', 'modbus')
        args = {k: str(v)[:200] for k, v in args.items() if k in allowed and v is not None}
        # The LAN address this page was opened on (the NAS/host) is on the
        # aGate's subnet in a typical home network: a discovery hint.
        try:
            lan = (self.headers.get('Host') or '').split(':')[0].strip()
            if lan.count('.') == 3:
                args['hint'] = lan
                import local_gateway
                local_gateway.save_lan_hint(lan)
        except Exception:
            pass
        try:
            r = subprocess.run([sys.executable, str(SCRIPT_DIR / 'review_tests.py'), json.dumps(args)],
                               capture_output=True, text=True, timeout=45, cwd=str(SCRIPT_DIR))
            lines = [l for l in r.stdout.strip().splitlines() if l.startswith('{')]
            result = json.loads(lines[-1]) if lines else {
                'ok': False, 'message': 'The test did not report a result', 'ms': 0}
        except subprocess.TimeoutExpired:
            result = {'ok': False, 'message': 'Timed out after 45 s', 'ms': 45000}
        except Exception as e:
            result = {'ok': False, 'message': f'Test could not run: {type(e).__name__}', 'ms': 0}
        log(f"  Review test {args.get('test')}: {'PASS' if result.get('ok') else 'FAIL'} "
            f"({result.get('ms', 0)} ms)")
        self._json_response(200, result)

    def do_DELETE(self):
        if self.path == '/api/override':
            self._cancel_override()
        else:
            self._json_response(404, {'error': 'Not found'})

    def _get_override(self):
        """Return current override status."""
        ov = read_override()
        # Check if expired by time
        if ov.get('active') and ov.get('expires_at'):
            expires = datetime.fromisoformat(ov['expires_at'])
            if datetime.now() >= expires:
                ov = {'active': False}
                write_override(ov)
        # Check if SOC exit condition met
        if ov.get('active') and ov.get('exit_soc_pct'):
            soc = _read_latest_soc()
            if soc is not None:
                exit_soc = ov['exit_soc_pct']
                mode = ov.get('mode', '')
                # EB charges up → exit when SOC reaches target
                # SC discharges down → exit when SOC drops to target
                if mode == 'emergency_backup' and soc >= exit_soc:
                    log(f"  Override SOC target reached: {soc:.1f}% >= {exit_soc:.0f}%")
                    ov = {'active': False}
                    write_override(ov)
                elif mode in ('self_consumption', 'time_of_use') and soc <= exit_soc:
                    log(f"  Override SOC target reached: {soc:.1f}% <= {exit_soc:.0f}%")
                    ov = {'active': False}
                    write_override(ov)
        self._json_response(200, ov)

    def _set_override(self):
        """Activate a manual override.

        Supported `duration` values in payload:
          - 'until_soc'      → no expires_at, exit on `exit_soc_pct` reached
          - 'custom'         → expires_at from `duration_minutes` (1..1440)
          - 'until_time'     → expires_at from `until_time` (HH:MM, today/tomorrow)
          - 'until_cancel'   → no expires_at, exit only on manual cancel
        """
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            payload = json.loads(body)

            mode = payload.get('mode')
            duration = payload.get('duration', 'until_cancel')
            exit_soc_pct = payload.get('exit_soc_pct')

            if mode not in ('emergency_backup', 'self_consumption', 'time_of_use'):
                self._json_response(400, {'error': f'Invalid mode: {mode}'})
                return

            # Calculate expiry based on duration type
            expires_at = None
            duration_minutes = None
            until_time = None

            if duration == 'until_soc' or duration == 'until_cancel':
                # No expiry — exits on SOC condition or manual cancel
                pass
            elif duration == 'custom':
                try:
                    duration_minutes = int(payload.get('duration_minutes'))
                except (TypeError, ValueError):
                    self._json_response(400, {'error': 'duration_minutes must be an integer'})
                    return
                if not (1 <= duration_minutes <= 1440):
                    self._json_response(400, {'error': 'duration_minutes must be 1-1440 (24h cap)'})
                    return
                expires_at = (datetime.now() + timedelta(minutes=duration_minutes)).isoformat()
            elif duration == 'until_time':
                until_time = payload.get('until_time', '')
                import re as _re
                if not _re.match(r'^([01]\d|2[0-3]):([0-5]\d)$', str(until_time)):
                    self._json_response(400, {'error': 'until_time must be HH:MM (00-23:00-59)'})
                    return
                hh, mm = map(int, until_time.split(':'))
                target = datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0)
                if target <= datetime.now():
                    target += timedelta(days=1)
                expires_at = target.isoformat()
            else:
                self._json_response(400, {'error': f'Invalid duration: {duration}'})
                return

            # Write override state
            ov = {
                'active': True,
                'mode': mode,
                'duration': duration,
                'started_at': datetime.now().isoformat(),
                'expires_at': expires_at,
            }
            if duration_minutes is not None:
                ov['duration_minutes'] = duration_minutes
            if until_time is not None:
                ov['until_time'] = until_time

            # SOC-based exit condition
            if exit_soc_pct is not None:
                try:
                    exit_soc_pct = float(exit_soc_pct)
                    if 0 < exit_soc_pct <= 100:
                        ov['exit_soc_pct'] = exit_soc_pct
                except (ValueError, TypeError):
                    pass

            write_override(ov)

            # Build human-readable label for log
            if duration == 'custom':
                hh = duration_minutes // 60
                mm = duration_minutes % 60
                dur_label = f"{hh}h {mm}m" if hh else f"{mm}m"
            elif duration == 'until_time':
                dur_label = f"until {until_time}"
            else:
                dur_label = duration
            label = f"{mode} for {dur_label}"
            if ov.get('exit_soc_pct'):
                label += f" or until SOC {'≥' if mode == 'emergency_backup' else '≤'} {ov['exit_soc_pct']:.0f}%"
            log(f"  Override activated: {label}")

            # Switch mode immediately in background
            def do_switch():
                success = switch_mode_sync(mode)
                if success:
                    log(f"  Override mode switch OK: {mode}")
                else:
                    log(f"  Override mode switch FAILED: {mode}")
                _refresh_dashboard_data()

            threading.Thread(target=do_switch, daemon=True).start()

            self._json_response(200, {'status': 'ok', 'override': ov})

        except json.JSONDecodeError:
            self._json_response(400, {'error': 'Invalid JSON'})
        except Exception as e:
            log(f"  Override error: {e}")
            self._json_response(500, {'error': str(e)})

    def _get_engine_metrics(self):
        """Latest engine decision snapshot (written by smart_decision each cycle)."""
        try:
            p = OVERRIDE_FILE.parent / 'engine_metrics.json'
            if not p.exists():
                self._json_response(200, {'available': False})
                return
            with open(p) as f:
                snap = json.load(f)
            snap['available'] = True
            snap['override'] = read_override()
            self._json_response(200, snap)
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _cancel_override(self):
        """Cancel active override and resume automation."""
        try:
            write_override({'active': False})
            log(f"  Override cancelled")

            # Run a smart decision immediately to restore correct mode
            def decide_then_refresh():
                run_script("smart_decision.py", "Smart Decision [override cancelled]")
                _refresh_dashboard_data()

            threading.Thread(target=decide_then_refresh, daemon=True).start()

            self._json_response(200, {'status': 'ok', 'override': {'active': False}})
        except Exception as e:
            log(f"  Override cancel error: {e}")
            self._json_response(500, {'error': str(e)})

    def _generate_diagnostic_bundle(self):
        """Generate a sanitized diagnostic bundle for issue reporting."""
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length) if length > 0 else b'{}'
            payload = json.loads(body) if body else {}

            hours = min(payload.get('hours', 24), 168)  # Cap at 1 week
            description = payload.get('description', '')[:500]  # Cap description

            # Import and configure the diagnostic bundle generator
            from diagnostic_bundle import (
                generate_bundle, generate_github_url, build_summary,
                BASE_DIR as DB_BASE, LOG_DIR as DB_LOG, DATA_DIR as DB_DATA,
                WEB_DIR as DB_WEB
            )
            import diagnostic_bundle as db

            # Point diagnostic_bundle at our actual paths
            db.BASE_DIR = SCRIPT_DIR.parent
            db.LOG_DIR = OVERRIDE_FILE.parent  # Same as config.LOG_DIR
            db.DATA_DIR = DATA_DIR
            db.WEB_DIR = WEB_DIR_PATH

            # Generate the bundle — output into the logs directory
            # nginx serves /logs/ from the container's /logs/ mount (= host logs dir)
            output_dir = OVERRIDE_FILE.parent  # Same as config.LOG_DIR
            output_dir.mkdir(parents=True, exist_ok=True)

            zip_path = generate_bundle(
                hours=hours,
                max_log_lines=500,
                output_dir=output_dir,
            )

            # Build summary for preview
            summary = build_summary(hours)

            # Build GitHub issue URL
            github_url = generate_github_url(
                user_description=description,
                hours=hours,
            )

            # Return download URL (relative to web root) + metadata
            filename = zip_path.name
            download_url = f"logs/{filename}"

            log(f"  Diagnostic bundle generated: {filename} ({zip_path.stat().st_size / 1024:.1f} KB)")

            self._json_response(200, {
                'status': 'ok',
                'filename': filename,
                'download_url': download_url,
                'github_url': github_url,
                'summary': summary,
                'size_kb': round(zip_path.stat().st_size / 1024, 1),
            })

        except json.JSONDecodeError:
            self._json_response(400, {'error': 'Invalid JSON'})
        except ImportError as e:
            log(f"  Diagnostic bundle import error: {e}")
            self._json_response(500, {'error': f'diagnostic_bundle.py not found: {e}'})
        except Exception as e:
            log(f"  Diagnostic bundle error: {e}")
            import traceback
            traceback.print_exc()
            self._json_response(500, {'error': str(e)})

    def _get_telemetry_consent(self):
        """Return current telemetry consent status.

        Includes grid_region from Modbus (if available) so the dashboard
        can pre-select the country dropdown on the consent modal.
        """
        try:
            from telemetry_reporter import get_consent_status, _read_modbus_telemetry, _infer_grid_region
            status = get_consent_status()

            # If status is unknown (first load), try to detect grid region
            # from Modbus so the dashboard can pre-select the country picker
            if status.get('status') == 'unknown':
                try:
                    modbus_data = _read_modbus_telemetry()
                    if modbus_data:
                        freq = modbus_data.get('grid_frequency_hz')
                        volt = modbus_data.get('grid_voltage')
                        if freq:
                            status['grid_region'] = _infer_grid_region(freq, volt)
                except Exception:
                    pass

            self._json_response(200, status)
        except ImportError:
            self._json_response(200, {
                'status': 'unavailable',
                'consented': None,
                'source': None,
                'install_uuid': None,
            })
        except Exception as e:
            log(f"  Telemetry consent GET error: {e}")
            self._json_response(500, {'error': str(e)})

    def _set_telemetry_consent(self):
        """Set telemetry consent from dashboard modal.

        Accepts: {consent: bool, region: str|null}
        Region is the country code from the dropdown (e.g., "US", "CA", "AU").
        """
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length) if length > 0 else b'{}'
            payload = json.loads(body) if body else {}

            consent = payload.get('consent')
            if consent is None:
                self._json_response(400, {'error': 'Missing "consent" field (true/false)'})
                return

            region = payload.get('region')  # Country code or None

            from telemetry_reporter import set_consent
            record = set_consent(consented=bool(consent), source='dashboard', region=region)

            log(f"  Telemetry consent set: {'opted in' if consent else 'opted out'}"
                f"{' (region=' + region + ')' if region else ''}")
            self._json_response(200, {
                'status': 'ok',
                'consented': record['consented'],
                'install_uuid': record['install_uuid'],
            })

        except json.JSONDecodeError:
            self._json_response(400, {'error': 'Invalid JSON'})
        except ImportError as e:
            log(f"  Telemetry consent import error: {e}")
            self._json_response(500, {'error': 'telemetry_reporter.py not found'})
        except Exception as e:
            log(f"  Telemetry consent error: {e}")
            self._json_response(500, {'error': str(e)})

    def _get_system_readings(self):
        """Return recent system_readings from SQLite as JSON.
        Query params: ?limit=N (default 50, max 500)
        """
        try:
            import db as db_mod

            limit = 50
            if '?' in self.path:
                from urllib.parse import urlparse, parse_qs
                params = parse_qs(urlparse(self.path).query)
                limit = min(int(params.get('limit', ['50'])[0]), 500)

            rows = db_mod.get_recent_readings(limit=limit)
            rows.reverse()
            self._json_response(200, {'readings': rows, 'count': len(rows)})
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_db_stats(self):
        """Return database table row counts and size."""
        try:
            import db as db_mod
            stats = db_mod.db_stats()
            self._json_response(200, stats)
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_log_entries(self, log_type: str):
        """Return recent log entries from DB as JSON.
        Query params: ?limit=N (default 100, max 5000)
        """
        try:
            import db as db_mod

            limit = 100
            if '?' in self.path:
                from urllib.parse import urlparse, parse_qs
                params = parse_qs(urlparse(self.path).query)
                limit = min(int(params.get('limit', ['100'])[0]), 5000)

            if log_type == 'scheduler':
                rows = db_mod.get_recent_scheduler_logs(limit=limit)
            elif log_type == 'intelligence':
                rows = db_mod.get_recent_intelligence_logs(limit=limit)
            else:
                self._json_response(400, {'error': f'Unknown log type: {log_type}'})
                return

            rows.reverse()
            self._json_response(200, {'entries': rows, 'count': len(rows), 'type': log_type})
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_chart_data(self):
        """Return system_readings + enphase_readings for charting.
        Query params:
          ?date=YYYY-MM-DD           (single day)
          ?start=YYYY-MM-DD&end=YYYY-MM-DD (date range)
        """
        try:
            import db as db_mod
            from urllib.parse import urlparse, parse_qs

            params = parse_qs(urlparse(self.path).query)
            date_str = params.get('date', [None])[0]
            start_str = params.get('start', [None])[0]
            end_str = params.get('end', [None])[0]

            if start_str and end_str:
                date_clause = "timestamp >= ? AND timestamp < date(?, '+1 day')"
                date_params = (start_str, end_str)
                weather_clause = "date BETWEEN ? AND ?"
                weather_params = (start_str, end_str)
                resp_date = f"{start_str}..{end_str}"
            elif date_str:
                date_clause = "timestamp >= ? AND timestamp < date(?, '+1 day')"
                date_params = (date_str, date_str)
                weather_clause = "date = ?"
                weather_params = (date_str,)
                resp_date = date_str
            else:
                self._json_response(400, {'error': 'Missing ?date= or ?start=&end='})
                return

            readings = db_mod.query(
                "SELECT timestamp, soc_pct, solar_kw, grid_kw, battery_kw, "
                "home_load_kw, mode, grid_connected "
                f"FROM system_readings WHERE {date_clause} ORDER BY timestamp",
                date_params
            )

            import panel_specs
            enphase = db_mod.query(
                "SELECT timestamp, inverter_sum_w, meter_w, curtailed_w "
                "FROM enphase_readings "
                f"WHERE {date_clause} AND array_id = ? ORDER BY timestamp",
                list(date_params) + [panel_specs.first_array('enphase', 'house')]
            )

            weather = db_mod.query(
                "SELECT timestamp, temp_f, humidity, solar_radiation_wm2 "
                f"FROM weather_observations WHERE {date_clause} ORDER BY timestamp",
                date_params
            )

            weather_daily = db_mod.query(
                f"SELECT date, temp_high, temp_low, temp_avg, humidity_avg, "
                "solar_radiation_high, precip_total, observation_count "
                f"FROM weather_daily WHERE {weather_clause} ORDER BY date",
                weather_params
            )

            self._json_response(200, {
                'date': resp_date,
                'system_readings': [dict(r) for r in readings] if readings else [],
                'enphase_readings': [dict(r) for r in enphase] if enphase else [],
                'weather_observations': [dict(r) for r in weather] if weather else [],
                'weather_daily': [dict(r) for r in weather_daily] if weather_daily else [],
            })
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_decision_log(self):
        """Return intelligence_log entries for charting.
        Query params:
          ?date=YYYY-MM-DD or ?start=YYYY-MM-DD&end=YYYY-MM-DD
          ?filter=decisions (default) | all
        """
        try:
            import db as db_mod
            from urllib.parse import urlparse, parse_qs

            params = parse_qs(urlparse(self.path).query)
            date_str = params.get('date', [None])[0]
            start_str = params.get('start', [None])[0]
            end_str = params.get('end', [None])[0]
            filt = params.get('filter', ['decisions'])[0]

            if start_str and end_str:
                date_clause = "timestamp >= ? AND timestamp < date(?, '+1 day')"
                date_params = (start_str, end_str)
            elif date_str:
                date_clause = "timestamp >= ? AND timestamp < date(?, '+1 day')"
                date_params = (date_str, date_str)
            else:
                self._json_response(400, {'error': 'Missing ?date= or ?start=&end='})
                return

            if filt == 'all':
                where = date_clause
            else:
                # Action: lines carry the mode actually chosen (the Decision:
                # text alone doesn't say it; the dashboard pairs them)
                where = (f"{date_clause} AND (message LIKE '%Decision:%' "
                         f"OR message LIKE 'Action:%')")

            rows = db_mod.query(
                f"SELECT timestamp, message FROM intelligence_log "
                f"WHERE {where} ORDER BY timestamp",
                date_params
            )

            self._json_response(200, {
                'date': date_str or f"{start_str}..{end_str}",
                'decisions': [dict(r) for r in rows] if rows else [],
            })
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_chart_dates(self):
        """Return list of dates that have system_readings data."""
        try:
            import db as db_mod

            rows = db_mod.query(
                "SELECT date(timestamp) as d, COUNT(*) as cnt "
                "FROM system_readings WHERE soc_pct IS NOT NULL "
                "GROUP BY d ORDER BY d DESC LIMIT 90"
            )

            self._json_response(200, {
                'dates': [{'date': r['d'], 'readings': r['cnt']} for r in rows] if rows else [],
            })
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_peak_config(self):
        """Return TOU peak configuration for chart rendering.

        Loads from rate_schedule.json for multi-window support.
        Falls back to config.py single-window values.
        """
        try:
            tou_enabled = getattr(config, 'TOU_ENABLED', False) if CONFIG_LOADED else False
            result = {
                'tou_enabled': tou_enabled,
                'peak_start_hour': getattr(config, 'PEAK_START_HOUR', 17) if CONFIG_LOADED else 17,
                'peak_end_hour': getattr(config, 'PEAK_END_HOUR', 20) if CONFIG_LOADED else 20,
                'peak_days': getattr(config, 'PEAK_DAYS', 'weekdays') if CONFIG_LOADED else 'weekdays',
                'peak_windows': [],
                'rate_schedule_name': '',
            }

            if RATE_SCHEDULE_AVAILABLE:
                try:
                    json_path = DATA_DIR / 'rate_schedule.json'
                    if schedule_available(str(json_path)):   # store plan or JSON (T044)
                        schedule = load_rate_schedule(str(json_path))
                        result['rate_schedule_name'] = schedule.name
                        peak_windows = [w for w in schedule.windows if w.tier == 'peak']
                        result['peak_windows'] = [
                            {
                                'start_hour': w.start.hour,
                                'start_minute': w.start.minute,
                                'end_hour': w.end.hour,
                                'end_minute': w.end.minute,
                                'days': w.days,
                            }
                            for w in peak_windows
                        ]
                        # Three-tier rate plan support — emit partial-peak
                        # windows alongside peak windows so analytics graphs
                        # can render them as a distinct band. Older two-tier
                        # plans produce an empty list, which the frontend
                        # hides gracefully.
                        partial_peak_windows = [w for w in schedule.windows if w.tier == 'partial_peak']
                        result['partial_peak_windows'] = [
                            {
                                'start_hour': w.start.hour,
                                'start_minute': w.start.minute,
                                'end_hour': w.end.hour,
                                'end_minute': w.end.minute,
                                'days': w.days,
                            }
                            for w in partial_peak_windows
                        ]
                        if peak_windows:
                            result['peak_start_hour'] = peak_windows[0].start.hour
                            result['peak_end_hour'] = peak_windows[0].end.hour
                except Exception as e:
                    print(f"Warning: Rate schedule load for peak-config failed: {e}")

            self._json_response(200, result)
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_data_export_available(self):
        """Return which data categories have rows + billing period presets."""
        try:
            import db as db_mod

            categories = {}
            checks = {
                'energy': [
                    ('daily_energy_summary', 'SELECT COUNT(*) as c FROM daily_energy_summary'),
                    ('daily_savings', 'SELECT COUNT(*) as c FROM daily_savings'),
                ],
                'solar': [
                    ('enphase_readings', 'SELECT COUNT(*) as c FROM enphase_readings'),
                    ('solaredge_readings', 'SELECT COUNT(*) as c FROM solaredge_readings'),
                ],
                'weather': [
                    ('weather_daily', 'SELECT COUNT(*) as c FROM weather_daily'),
                ],
                'system': [
                    ('system_readings', 'SELECT COUNT(*) as c FROM system_readings'),
                ],
            }

            for cat, tables in checks.items():
                total = 0
                table_counts = {}
                for tbl, sql in tables:
                    try:
                        row = db_mod.query(sql)
                        cnt = row[0]['c'] if row else 0
                        table_counts[tbl] = cnt
                        total += cnt
                    except Exception:
                        table_counts[tbl] = 0
                if total > 0:
                    categories[cat] = {'row_count': total, 'tables': table_counts}

            date_range = {}
            try:
                r = db_mod.query(
                    "SELECT MIN(date) as min_d, MAX(date) as max_d "
                    "FROM daily_energy_summary"
                )
                if r and r[0]['min_d']:
                    date_range = {'min': r[0]['min_d'], 'max': r[0]['max_d']}
            except Exception:
                pass

            billing_presets = []
            try:
                rows = db_mod.query(
                    "SELECT period_start, period_end, billing_period "
                    "FROM billing_periods ORDER BY period_start DESC LIMIT 24"
                )
                if rows:
                    billing_presets = [dict(r) for r in rows]
            except Exception:
                pass

            self._json_response(200, {
                'categories': categories,
                'date_range': date_range,
                'billing_presets': billing_presets,
            })
        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _get_data_export(self):
        """Return summary JSON or CSV for a date range and category.

        Query params:
          ?category=energy|solar|weather|system
          ?start=YYYY-MM-DD&end=YYYY-MM-DD
          ?format=summary|csv
        """
        try:
            import db as db_mod
            from urllib.parse import urlparse, parse_qs

            params = parse_qs(urlparse(self.path).query)
            category = params.get('category', ['energy'])[0]
            start_str = params.get('start', [None])[0]
            end_str = params.get('end', [None])[0]
            fmt = params.get('format', ['summary'])[0]

            if not start_str or not end_str:
                self._json_response(400, {'error': 'Missing ?start=&end='})
                return

            if category == 'energy':
                self._export_energy(db_mod, start_str, end_str, fmt)
            else:
                self._json_response(400, {'error': f'Category "{category}" not yet implemented'})

        except ImportError:
            self._json_response(503, {'error': 'Database not available'})
        except Exception as e:
            self._json_response(500, {'error': str(e)})

    def _export_energy(self, db_mod, start_str, end_str, fmt):
        """Energy & Billing data export — summary JSON or CSV."""
        energy_rows = db_mod.query(
            "SELECT date, device_id, solar_kwh, grid_import_kwh, grid_export_kwh, "
            "battery_charge_kwh, battery_discharge_kwh, home_load_kwh, generator_kwh, "
            "peak_solar_kw, peak_load_kw, peak_grid_kw, peak_battery_kw, "
            "soc_min, soc_max, soc_avg, soc_end, reading_count "
            "FROM daily_energy_summary "
            "WHERE date BETWEEN ? AND ? ORDER BY date",
            (start_str, end_str)
        )
        energy = [dict(r) for r in energy_rows] if energy_rows else []

        savings_rows = db_mod.query(
            "SELECT date, solar_ratio, total_charged_kwh, solar_charged_kwh, "
            "grid_charged_kwh, peak_discharge_kwh, post_peak_discharge_kwh, "
            "peak_savings, post_peak_savings, total_savings, "
            "rate_type, peak_rate, off_peak_rate "
            "FROM daily_savings "
            "WHERE date BETWEEN ? AND ? ORDER BY date",
            (start_str, end_str)
        )
        savings = [dict(r) for r in savings_rows] if savings_rows else []
        savings_by_date = {s['date']: s for s in savings}

        billing_rows = db_mod.query(
            "SELECT period_start, period_end, billing_period, billing_days, "
            "total_usage_kwh, total_generation_kwh, total_net_kwh, total_charges "
            "FROM billing_periods "
            "WHERE period_end >= ? AND period_start <= ? ORDER BY period_start",
            (start_str, end_str)
        )
        billing = [dict(r) for r in billing_rows] if billing_rows else []

        if fmt == 'csv':
            self._export_energy_csv(energy, savings_by_date, start_str, end_str)
            return

        totals = {
            'days': len(energy),
            'solar_kwh': 0, 'grid_import_kwh': 0, 'grid_export_kwh': 0,
            'battery_charge_kwh': 0, 'battery_discharge_kwh': 0,
            'home_load_kwh': 0, 'generator_kwh': 0,
            'total_savings': 0, 'peak_savings': 0,
            'solar_charged_kwh': 0, 'grid_charged_kwh': 0,
            'peak_discharge_kwh': 0,
            'soc_min': None, 'soc_max': None,
        }

        weekly = {}
        monthly = {}

        for row in energy:
            d = row['date']
            totals['solar_kwh'] += row.get('solar_kwh') or 0
            totals['grid_import_kwh'] += row.get('grid_import_kwh') or 0
            totals['grid_export_kwh'] += row.get('grid_export_kwh') or 0
            totals['battery_charge_kwh'] += row.get('battery_charge_kwh') or 0
            totals['battery_discharge_kwh'] += row.get('battery_discharge_kwh') or 0
            totals['home_load_kwh'] += row.get('home_load_kwh') or 0
            totals['generator_kwh'] += row.get('generator_kwh') or 0

            smin = row.get('soc_min')
            smax = row.get('soc_max')
            if smin is not None:
                if totals['soc_min'] is None or smin < totals['soc_min']:
                    totals['soc_min'] = smin
            if smax is not None:
                if totals['soc_max'] is None or smax > totals['soc_max']:
                    totals['soc_max'] = smax

            sav = savings_by_date.get(d, {})
            totals['total_savings'] += sav.get('total_savings') or 0
            totals['peak_savings'] += sav.get('peak_savings') or 0
            totals['solar_charged_kwh'] += sav.get('solar_charged_kwh') or 0
            totals['grid_charged_kwh'] += sav.get('grid_charged_kwh') or 0
            totals['peak_discharge_kwh'] += sav.get('peak_discharge_kwh') or 0

            try:
                dt = datetime.strptime(d, '%Y-%m-%d')
                iso_week = dt.strftime('%Y-W%V')
                mo = dt.strftime('%Y-%m')
            except Exception:
                iso_week = 'unknown'
                mo = 'unknown'

            for bucket, key in [(weekly, iso_week), (monthly, mo)]:
                if key not in bucket:
                    bucket[key] = {
                        'days': 0, 'solar_kwh': 0, 'grid_import_kwh': 0,
                        'grid_export_kwh': 0, 'home_load_kwh': 0,
                        'battery_charge_kwh': 0, 'battery_discharge_kwh': 0,
                        'total_savings': 0,
                    }
                b = bucket[key]
                b['days'] += 1
                b['solar_kwh'] += row.get('solar_kwh') or 0
                b['grid_import_kwh'] += row.get('grid_import_kwh') or 0
                b['grid_export_kwh'] += row.get('grid_export_kwh') or 0
                b['home_load_kwh'] += row.get('home_load_kwh') or 0
                b['battery_charge_kwh'] += row.get('battery_charge_kwh') or 0
                b['battery_discharge_kwh'] += row.get('battery_discharge_kwh') or 0
                b['total_savings'] += sav.get('total_savings') or 0

        totals = {k: round(v, 2) if isinstance(v, float) else v for k, v in totals.items()}
        for bk in [weekly, monthly]:
            for key in bk:
                bk[key] = {k: round(v, 2) if isinstance(v, float) else v for k, v in bk[key].items()}

        avg_daily = {}
        if totals['days'] > 0:
            n = totals['days']
            avg_daily = {
                'solar_kwh': round(totals['solar_kwh'] / n, 2),
                'grid_import_kwh': round(totals['grid_import_kwh'] / n, 2),
                'home_load_kwh': round(totals['home_load_kwh'] / n, 2),
                'total_savings': round(totals['total_savings'] / n, 2),
            }

        self._json_response(200, {
            'category': 'energy',
            'start': start_str,
            'end': end_str,
            'totals': totals,
            'avg_daily': avg_daily,
            'weekly': weekly,
            'monthly': monthly,
            'billing': billing,
            'daily': energy[:500],
            'daily_savings': savings[:500],
        })

    def _export_energy_csv(self, energy, savings_by_date, start_str, end_str):
        """Stream merged energy + savings CSV."""
        output = io.StringIO()
        writer = csv.writer(output)

        header = [
            'date', 'solar_kwh', 'grid_import_kwh', 'grid_export_kwh',
            'battery_charge_kwh', 'battery_discharge_kwh', 'home_load_kwh',
            'generator_kwh', 'peak_solar_kw', 'peak_load_kw',
            'soc_min', 'soc_max', 'soc_avg', 'soc_end', 'reading_count',
            'solar_ratio', 'solar_charged_kwh', 'grid_charged_kwh',
            'peak_discharge_kwh', 'post_peak_discharge_kwh',
            'peak_savings', 'post_peak_savings', 'total_savings',
            'rate_type', 'peak_rate', 'off_peak_rate',
        ]
        writer.writerow(header)

        for row in energy:
            d = row['date']
            sav = savings_by_date.get(d, {})
            writer.writerow([
                d,
                row.get('solar_kwh', ''),
                row.get('grid_import_kwh', ''),
                row.get('grid_export_kwh', ''),
                row.get('battery_charge_kwh', ''),
                row.get('battery_discharge_kwh', ''),
                row.get('home_load_kwh', ''),
                row.get('generator_kwh', ''),
                row.get('peak_solar_kw', ''),
                row.get('peak_load_kw', ''),
                row.get('soc_min', ''),
                row.get('soc_max', ''),
                row.get('soc_avg', ''),
                row.get('soc_end', ''),
                row.get('reading_count', ''),
                sav.get('solar_ratio', ''),
                sav.get('solar_charged_kwh', ''),
                sav.get('grid_charged_kwh', ''),
                sav.get('peak_discharge_kwh', ''),
                sav.get('post_peak_discharge_kwh', ''),
                sav.get('peak_savings', ''),
                sav.get('post_peak_savings', ''),
                sav.get('total_savings', ''),
                sav.get('rate_type', ''),
                sav.get('peak_rate', ''),
                sav.get('off_peak_rate', ''),
            ])

        csv_data = output.getvalue().encode('utf-8')
        filename = f"energy_export_{start_str}_to_{end_str}.csv"

        self.send_response(200)
        self.send_header('Content-Type', 'text/csv')
        self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Content-Length', str(len(csv_data)))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(csv_data)

    def _save_layout(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            payload = json.loads(body)

            array_id = payload.get('array_id', 'default')
            layout = payload.get('layout', {})

            # Validate
            if not array_id or not isinstance(layout, dict):
                self._json_response(400, {'error': 'Invalid payload'})
                return

            # Sanitize array_id (alphanumeric + underscore only)
            safe_id = ''.join(c for c in array_id if c.isalnum() or c == '_')
            if not safe_id:
                self._json_response(400, {'error': 'Invalid array_id'})
                return

            # Save to data directory
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            layout_file = DATA_DIR / f"enphase_array_layout_{safe_id}.json"
            with open(layout_file, 'w') as f:
                json.dump(layout, f, indent=2)

            log(f"  Layout saved: {layout_file.name} "
                f"({len(layout.get('arrays', [{}])[0].get('rows', []))} rows)")

            # Trigger a fresh collection so layout takes effect immediately
            solar_arrays = getattr(config, 'SOLAR_ARRAYS', '') if CONFIG_LOADED else ''
            if solar_arrays and safe_id in solar_arrays:
                array_type = settings.raw(
                    f'SOLAR_ARRAY_{safe_id.upper()}_TYPE', 'enphase')
                if array_type == 'enphase':
                    threading.Thread(
                        target=run_script_with_args,
                        args=("collect_solar_enphase.py",
                              ["--array-id", safe_id],
                              f"Solar [{safe_id}] (layout refresh)"),
                        daemon=True
                    ).start()

            self._json_response(200, {'status': 'ok', 'file': layout_file.name})

        except json.JSONDecodeError:
            self._json_response(400, {'error': 'Invalid JSON'})
        except Exception as e:
            log(f"  API error: {e}")
            self._json_response(500, {'error': str(e)})


def start_api_server():
    """Start the internal API server in a background thread."""
    try:
        server = HTTPServer(('0.0.0.0', API_PORT), APIHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True, name='api-server')
        thread.start()
        log(f"  API server listening on port {API_PORT}")
    except Exception as e:
        log(f"  WARNING: Could not start API server: {e}")


def _restart_if_requested():
    """v4.7: re-exec this process in place after a review commit/rollback.

    Called from the main loop between jobs, so no decision or collector run is
    cut off (they run synchronously in this thread). Background helper threads
    (mode switches, layout refreshes) get up to 2 minutes to finish. The
    container keeps running throughout, so this does not depend on the compose
    restart policy; the new process reads config.authority fresh.
    """
    try:
        import config_commit
    except Exception:
        return
    reason = config_commit.restart_pending()
    if not reason:
        return
    deadline = time.time() + 120
    while time.time() < deadline:
        busy = [t.name for t in threading.enumerate()
                if t is not threading.main_thread() and t.name != 'api-server' and t.is_alive()]
        if not busy:
            break
        time.sleep(2)
    log(f"Restarting scheduler in place ({reason}); "
        f"config.authority -> {settings.read_authority_flag()}")
    try:
        import db as db_mod
        db_mod.close()
    except Exception:
        pass
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable] + sys.argv)


def main():
    """Main entry point."""
    if CONFIG_LOADED:
        configure_logging()
    try:
        import db as db_mod
        db_mod.init_db()
    except Exception:
        pass
    try:
        # v4.6 config tables (app_config, solar_arrays, rate_*, app_state) exist
        # from the first start, so a fresh install's review and derived settings
        # read empty tables rather than missing ones (T037). Idempotent.
        import config_store
        config_store.init_config_schema()
    except Exception:
        pass
    start_api_server()
    setup_schedule()
    
    # Run the scheduler loop
    while True:
        try:
            schedule.run_pending()
            _restart_if_requested()
            time.sleep(10)  # Check every 10 seconds
        except KeyboardInterrupt:
            log("Scheduler stopped by user")
            break
        except Exception as e:
            log(f"Scheduler error: {e}")
            time.sleep(60)  # Wait a minute before retrying


if __name__ == "__main__":
    main()
