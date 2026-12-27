# v4.7.2

A small update for everyone on v4.7. If you haven't installed v4.7.1 yet, this includes it; the [v4.7.1 notes](RELEASE_NOTES_v4.7.1.md) cover the bigger changes (evening peak planning, a more accurate solar forecast). Your settings and data carry over.

## What changes for you

- **Fewer gaps in Franklin cloud data.** One of the requests to Franklin's cloud is passed on to your gateway and sometimes takes just over 5 seconds. The app used to give up at 5; it now waits up to 20. On my system about 1 collection in 10 was failing, and none failed in the first day after the change.
- **Rain counted on the right day.** If you use a weather station, the first reading after midnight could carry the previous day's rain total into the new day. Each reading now goes to the day it was taken.
- **SolarEdge Modbus:** the collector no longer fails when an inverter reports no AC power.
- **Franklin app schedules named "Customized Automation"** now show as time-of-use in the history, which is what the aGate reports for them.
- **Optional, for people who run their own weather service:** a setting under Advanced points the app at a weather API on your own network, with Weather Underground as the fallback. Leave it empty otherwise; nothing changes.

## Upgrade

If you track `main`:

```
cd <your FranklinWH-Automation folder>
git pull
docker compose build --no-cache
docker compose down
docker compose up -d
```

Or `git fetch` and `git checkout v4.7.2` in place of `git pull`.

## After upgrading

1. Check the version in Settings → About (4.7.2).
2. Coming from v4.7.0? Go through "After upgrading" in the [v4.7.1 notes](RELEASE_NOTES_v4.7.1.md) too: the battery capacity check, export compensation and the FranklinWH app tariff.
3. **Not behaving?** In Settings, check that your rate plan shows a peak window and that your peak hours match your utility's. If the mode keeps switching back and forth, or the battery isn't charged before peak, send me the details with the in-app issue button or a GitHub issue.
