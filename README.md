# WU Forecast — InkyPi plugin

A Weather Underground forecast plugin for InkyPi, built for a **Waveshare
7.3inch ACeP 7-Color e-Paper HAT (F)** (`epd7in3f`, 800×480, landscape)
on a Raspberry Pi Zero 2 W. It shows, top to bottom:

1. **Current conditions** — big temperature, condition phrase with a
   weather glyph, large humidity percentage (no "Humidity" label),
   location and date, and the last-updated time. The
   temperature/humidity come from your own Personal Weather Station when a
   station ID is configured (only observations from the last 60 minutes are
   returned by WU), otherwise from the area forecast.
2. **7-day forecast** — one column per day: day name, high/low on one
   line (`51°/40°`, high in red, low in blue), weather glyph, short
   condition phrase, precipitation chance plus forecast volume
   (`70% 0.18 in`).
3. **Hourly forecast for today** — up to 8 slots (hour, temperature,
   weather glyph, precipitation chance plus volume) for the remaining
   hours of the current day. No footer — the hourly row runs to the
   bottom edge.

Rendering is done with PIL directly (no Chromium — too heavy for a Pi
Zero 2 W). The plugin returns a full-colour image; InkyPi's Waveshare
backend (`epd7in3f` driver) quantises it to the panel's 7-colour palette
(black, white, green, blue, red, yellow, orange).

## Files

```
wu_forecast/
├── wu_forecast.py    # the plugin (class WUForecast, extends BasePlugin)
├── plugin-info.json  # manifest: id "wu_forecast", class "WUForecast"
├── settings.html     # settings form (API key, lat/lon, station, interval)
└── icon.png          # 512x512 plugin icon (sun/cloud)
```

## Install

1. Copy the folder onto the Pi, into InkyPi's plugins directory:

   ```bash
   scp -r wu_forecast pi@<pi-hostname-or-ip>:~/Downloads/InkyPi/src/plugins/wu_forecast/
   ```

   (If InkyPi lives somewhere else on your Pi, use that path instead of
   `~/Downloads/InkyPi`.)
2. Restart InkyPi so it discovers the new plugin:

   ```bash
   sudo systemctl restart inkypi.service
   ```
3. Open the InkyPi web UI → **Plugins** → **WU Forecast** → add it to a
   playlist (with a schedule).
4. Enter the settings in the plugin instance:
   - **Weather Underground API key** — paste your key here, or set
     `WEATHER_UNDERGROUND_API_KEY` on InkyPi's **API Keys** page (stored in
     InkyPi's `.env`). The value in the plugin settings takes precedence.
     **The key is entered on the Pi. Never paste it into a chat.**
   - **Latitude / Longitude** — default `47.7623` / `-122.2054` (Bothell, WA).
   - **Station ID** (optional) — your PWS station ID (e.g. `KWABOTHE1`) for
     current conditions from your own station. Leave blank to use the area
     forecast instead.
   - **Update interval** — minutes between Weather Underground fetches,
     default `60`.

## How the update interval works

The plugin caches the fetched forecast in `wu_cache.json` next to the
plugin and only re-fetches when the cached data is older than the update
interval. InkyPi itself only calls the plugin on its own refresh cycle
(device setting `plugin_cycle_interval_seconds`, default 3600 s = 1 hour),
and it skips the physical display update entirely when the rendered image
is unchanged. So the effective refresh is the slower of the two: with the
defaults, the panel updates at most once an hour, and only when the
forecast actually changed.

**ACeP refresh note:** this panel does a slow full refresh (roughly
30 seconds, with a visible flash) and has no partial refresh. Don't set
the interval below 15 minutes — it buys nothing and just flashes the
panel more often. One call per cycle is 3 API calls (daily + hourly +
current); at hourly that's ~72/day, far inside the PWS limit of
1500/day (10/min).

## Behaviour notes / caveats

- **Daily forecast is 7-day when the key allows it.** The plugin requests
  `/v3/wx/forecast/daily/7day` and falls back to `/v3/wx/forecast/daily/5day`
  on a 401/403 (some PWS keys are only entitled to 5 days). The layout
  adapts — 5 columns instead of 7.
- **Hourly is best-effort.** The plugin tries
  `/v3/wx/forecast/hourly/3day` (there is no `hourly/5day` endpoint). PWS
  keys are not documented as entitled to hourly, so on a 401/403 it logs
  a warning and renders the daily forecast only, with a note in the
  hourly row.
- **After 3:00 PM local**, Weather Underground nulls the daypart[0]
  index-0 fields and `temperatureMax[0]`; the plugin handles the nulls by
  falling back to the night segment and the calendar-day max/min, so the
  display never blanks or crashes.
- **If the API key is wrong** (401/403 on the daily call) the plugin raises
  an error, which InkyPi shows in the web UI; the panel keeps showing the
  last good image. A failed fetch with a usable cache falls back to the
  cached (stale) data and logs a warning instead.

## Verified

- `python3 -m py_compile` passes on `wu_forecast.py`.
- WU field names checked against the docs: daily 7day (dev.wunderground.com),
  hourly 3day (developer.weather.com), PWS current conditions
  (dev.wunderground.com). `hourly/5day` does not exist; the plugin uses
  `hourly/3day`.
- Layout render-tested at 800×480 with mock payloads (full 7-day + hourly +
  PWS current, and a degraded 5-day/no-hourly/after-3pm-nulls case), and
  re-quantised through the `epd7in3f` 7-colour palette — red highs and blue
  lows survive, text stays legible. The layout matches the approved
  preview (v4): single-line high/low, large humidity %, enlarged glyphs,
  precip volume on the precip lines, no footer, hourly glyphs clear of
  the temperatures.
- `icon.png` is 512×512 RGBA, matching the stock weather plugin's icon.
- No real API key or token is present in any file in this folder.
