# v4.7.1

An update for everyone on v4.7.0. It brings better planning for evening peaks and a more accurate solar forecast, plus fixes found on the first fresh install of v4.7. Your settings and data carry over; there's nothing to redo.

## What changes for you

- **Fewer evenings that run out at peak.** The engine now estimates how much you'll use tonight from your last 7 evenings, adjusted for the forecast temperature. When that's more than the battery holds at 90%, it charges further, up to 100%, during the cheap hours. On my system, grid use during peak dropped from about 4 kWh a day to 1.5 over the last two weeks of November. What's left is on cold evenings that use more than a full battery holds.
- **No more paying extra to charge late.** If the cheap window before peak is missed, the engine only grid-charges at the shoulder rate when that's still cheaper than peak after battery losses. On PG&E winter rates it isn't, so it now holds and takes the small shortfall at peak. In summer, the late charge still pays and still runs.
- **A more accurate solar forecast.** The forecast ran an hour late on every install (a bug in how Open-Meteo's hourly values were read), and it now learns a per-hour correction from your own production, which also handles shading. If Open-Meteo's main server stalls, the same request goes to their other servers.
- **Overrides end cleanly.** Cancelling a manual override could leave the aGate in the override's mode for a while. The engine now restores its own mode on the next decision.
- **The Decision Engine card works** on every engine path, and the decision log shows the mode actually chosen.
- **Panel health for every array.** Each solar array's card in the configuration review now has optional panel specs (model, rating, install date, warranty degradation). Panel-vs-panel health works for every Enphase array without them; with the rating and install date it also shows the panels' age and expected capacity.
- **Battery capacity check.** Settings → Configuration Health now shows the capacity measured from your own battery. If yours differs from your setting, update it in the configuration review. Two aPower 2 units measure about 28.2–28.5 kWh, not 27.2 and not the 30 on the label.

## Upgrade

```
cd <your FranklinWH-Automation folder>
git fetch
git checkout v4.7.1
docker compose build --no-cache
docker compose down
docker compose up -d
```

If you track `main`, `git pull` instead of the checkout.

## After upgrading

1. Open the dashboard and check the version in Settings → About (4.7.1).
2. **Settings → Configuration Health:** look at the battery capacity line. If it suggests a different value, open the configuration review, change Battery capacity, and commit (outside peak hours).
3. **Non-export systems:** in the review's Billing step, set Export compensation to **No export** if it still shows the default. The rate plan's export flag now follows that setting.
4. **Optional: panel specs.** In the configuration review's Solar arrays step, fill in your panel model, STC (and PTC) watts and install date on each array's card to get age and expected capacity in panel health.
5. **SolarEdge Modbus or PVOutput users:** SolarEdge Modbus needs its inverter list in the review's Integrations step (there's no built-in list any more). PVOutput system IDs can carry the array they watch, e.g. `104523:barn`.
6. **Check your FranklinWH app tariff** (Settings → Tariff Settings): one period, 12:00 AM to 12:00 AM, every day, every month, mode "aPower charges from solar". The engine depends on it; it was in the README but easy to miss.
7. The forecast's learned correction needs a few days of production data before it takes over; until then the previous calibration is used.

## New installs

Start from the README's Quick Start. The `.env` copy step is required (Docker Compose won't start without `.env`), and the guided setup now flags template values you haven't replaced, an aGate that isn't on your network, and a compass-bearing azimuth copied from permit paperwork.
