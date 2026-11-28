"""Weather Underground forecast plugin for InkyPi.

Renders current conditions, a 7-day forecast and an hourly row for the
current day on a Waveshare 7.3" ACeP 7-Color e-Paper display (800x480,
landscape).

Data source: api.weather.com (Weather Underground / The Weather Company).
  - Daily forecast:  /v3/wx/forecast/daily/7day  (falls back to 5day if the
    key is not entitled to 7day)
  - Hourly forecast: /v3/wx/forecast/hourly/3day (best effort; PWS keys may
    not be entitled — falls back to daily-only)
  - Current conditions: own PWS station via
    /v2/pws/observations/current, else /v3/wx/observations/current by
    geocode, else the daily daypart segment.

Authentication: the API key comes from the plugin settings, or from
WEATHER_UNDERGROUND_API_KEY in InkyPi's .env (API Keys page). No key is
stored in this file.
"""

import json
import logging
import math
import os
import re
from datetime import datetime, timezone

import requests
from PIL import Image, ImageDraw, ImageFont

from plugins.base_plugin.base_plugin import BasePlugin

logger = logging.getLogger(__name__)

DAILY_7DAY_URL = "https://api.weather.com/v3/wx/forecast/daily/7day"
DAILY_5DAY_URL = "https://api.weather.com/v3/wx/forecast/daily/5day"
HOURLY_3DAY_URL = "https://api.weather.com/v3/wx/forecast/hourly/3day"
PWS_CURRENT_URL = "https://api.weather.com/v2/pws/observations/current"
V3_CURRENT_URL = "https://api.weather.com/v3/wx/observations/current"

DEFAULT_LAT = "47.7623"
DEFAULT_LON = "-122.2054"
DEFAULT_INTERVAL_MINUTES = 60
CACHE_FILENAME = "wu_cache.json"

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
RED = (220, 0, 0)
BLUE = (0, 80, 200)
ORANGE = (230, 120, 0)
YELLOW = (240, 200, 0)
GREY = (120, 120, 120)
LIGHT_GREY = (200, 200, 200)

# WU/TWC iconCode -> glyph kind. iconCode is an integer; thunder, hail,
# sleet and drizzle map to the rain glyph, snow gets its own glyph, and
# anything unknown falls back to the condition phrase.
_ICON_GLYPHS = {
    31: "sun", 32: "sun", 33: "sun", 34: "sun", 36: "sun",
    27: "partly", 28: "partly", 29: "partly", 30: "partly", 44: "partly",
    19: "cloud", 22: "cloud", 23: "cloud", 24: "cloud", 25: "cloud",
    26: "cloud",
    20: "fog", 21: "fog",
    0: "rain", 1: "rain", 2: "rain", 3: "rain", 4: "rain", 5: "rain",
    6: "rain", 8: "rain", 9: "rain", 10: "rain", 11: "rain", 12: "rain",
    17: "rain", 18: "rain", 35: "rain", 37: "rain", 38: "rain",
    39: "rain", 40: "rain", 45: "rain", 47: "rain",
    7: "snow", 13: "snow", 14: "snow", 15: "snow", 16: "snow",
    41: "snow", 42: "snow", 43: "snow", 46: "snow",
}


def _draw_glyph(draw, cx, cy, kind, r=13):
    """Draw a simple weather glyph centred at (cx, cy).

    Ported from the approved preview renderer. Only the sun scales with
    r; cloud/rain/partly/fog/snow use fixed-size shapes (as in the
    preview). Daily glyphs use r=19, hourly r=16, current r=13.
    """
    if kind == "sun":
        draw.ellipse([cx - r, cy - r, cx + r, cy + r],
                     fill=YELLOW, outline=ORANGE, width=2)
        for a in range(0, 360, 45):
            x1 = cx + int(math.cos(math.radians(a)) * (r + 2))
            y1 = cy + int(math.sin(math.radians(a)) * (r + 2))
            x2 = cx + int(math.cos(math.radians(a)) * (r + 7))
            y2 = cy + int(math.sin(math.radians(a)) * (r + 7))
            draw.line([x1, y1, x2, y2], fill=ORANGE, width=2)
    elif kind == "cloud":
        draw.ellipse([cx - 16, cy - 4, cx + 2, cy + 10], fill=GREY)
        draw.ellipse([cx - 6, cy - 12, cx + 14, cy + 10], fill=GREY)
        draw.ellipse([cx + 4, cy - 2, cx + 18, cy + 10], fill=GREY)
    elif kind == "rain":
        draw.ellipse([cx - 14, cy - 10, cx + 2, cy + 2], fill=GREY)
        draw.ellipse([cx - 4, cy - 16, cx + 14, cy + 2], fill=GREY)
        for dx in (-10, 0, 10):
            draw.line([cx + dx, cy + 6, cx + dx - 2, cy + 14],
                      fill=BLUE, width=2)
    elif kind == "partly":
        draw.ellipse([cx - 16, cy - 14, cx - 2, cy + 0],
                     fill=YELLOW, outline=ORANGE, width=2)
        draw.ellipse([cx - 8, cy - 2, cx + 8, cy + 10], fill=GREY)
        draw.ellipse([cx + 2, cy - 8, cx + 18, cy + 10], fill=GREY)
    elif kind == "fog":
        # layered mist banks: long, short, long
        for dy, half in ((-12, 18), (0, 13), (12, 18)):
            draw.line([cx - half, cy + dy, cx + half, cy + dy],
                      fill=GREY, width=3)
    elif kind == "snow":
        # cloud with falling flakes (not in the preview; added so real
        # snow conditions do not render as rain)
        draw.ellipse([cx - 14, cy - 10, cx + 2, cy + 2], fill=GREY)
        draw.ellipse([cx - 4, cy - 16, cx + 14, cy + 2], fill=GREY)
        for dx in (-10, 0, 10):
            draw.ellipse([cx + dx - 2, cy + 6, cx + dx + 2, cy + 10],
                         fill=BLUE)

FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def _parse_iso(value):
    """Parse a WU ISO-8601 local timestamp into an aware datetime.

    Handles 'YYYY-MM-DDTHH:MM:SS-0800', '...-08:00' and '...Z'.
    Returns None on failure.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    match = re.match(r"^(.*[T ]\d{2}:\d{2}:\d{2})([+-]\d{2})(\d{2})$", text)
    if match:
        text = match.group(1) + match.group(2) + ":" + match.group(3)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _num(value):
    """Return value as a number, or None if it is missing/not numeric."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _arr_get(values, index, default=None):
    """Safe indexed access into a WU parallel array (may be short/null)."""
    if not isinstance(values, list):
        return default
    if index < 0 or index >= len(values):
        return default
    value = values[index]
    return default if value is None else value


class WUForecast(BasePlugin):

    def generate_settings_template(self):
        template_params = super().generate_settings_template()
        template_params["api_key"] = {
            "required": True,
            "service": "Weather Underground",
            "expected_key": "WEATHER_UNDERGROUND_API_KEY",
        }
        template_params["style_settings"] = True
        return template_params

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def generate_image(self, settings, device_config):
        settings = settings or {}

        api_key = (settings.get("api_key") or "").strip()
        if not api_key:
            api_key = (device_config.load_env_key("WEATHER_UNDERGROUND_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError(
                "Weather Underground API key not configured. "
                "Enter it in the plugin settings or set "
                "WEATHER_UNDERGROUND_API_KEY on the API Keys page."
            )

        lat = (settings.get("latitude") or DEFAULT_LAT).strip() or DEFAULT_LAT
        lon = (settings.get("longitude") or DEFAULT_LON).strip() or DEFAULT_LON
        try:
            float(lat)
            float(lon)
        except (TypeError, ValueError):
            raise RuntimeError("Latitude and Longitude must be valid numbers.")

        station_id = (settings.get("station_id") or "").strip()

        try:
            interval = int(settings.get("update_interval_minutes") or DEFAULT_INTERVAL_MINUTES)
        except (TypeError, ValueError):
            interval = DEFAULT_INTERVAL_MINUTES
        interval = max(5, min(1440, interval))

        tz = self._device_timezone(device_config)

        data = self._get_data(api_key, lat, lon, station_id, interval)
        if not data.get("daily"):
            raise RuntimeError(
                "Weather Underground daily forecast unavailable. "
                "Check the API key and the logs."
            )

        dimensions = device_config.get_resolution()
        if device_config.get_config("orientation") == "vertical":
            dimensions = dimensions[::-1]

        view = self._build_view(data, tz)
        image = self._draw(dimensions, view, tz)
        return image

    # ------------------------------------------------------------------
    # Timezone
    # ------------------------------------------------------------------
    @staticmethod
    def _device_timezone(device_config):
        name = device_config.get_config("timezone", default="America/New_York")
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
        try:
            import pytz
            return pytz.timezone(name)
        except Exception:
            logger.warning("Unknown timezone %r, falling back to UTC.", name)
            return timezone.utc

    # ------------------------------------------------------------------
    # Fetching + caching
    # ------------------------------------------------------------------
    def _cache_path(self):
        return self.get_plugin_dir(CACHE_FILENAME)

    def _load_cache(self):
        try:
            with open(self._cache_path(), "r", encoding="utf-8") as handle:
                cached = json.load(handle)
            if isinstance(cached, dict) and cached.get("daily"):
                return cached
        except (OSError, ValueError) as exc:
            logger.debug("No usable WU cache (%s).", exc)
        return None

    def _save_cache(self, data):
        try:
            with open(self._cache_path(), "w", encoding="utf-8") as handle:
                json.dump(data, handle)
        except OSError as exc:
            logger.warning("Could not write WU cache: %s", exc)

    def _fetch_daily(self, api_key, lat, lon):
        """Fetch the daily forecast, 7-day first, 5-day on auth failure."""
        params = {"geocode": f"{lat},{lon}", "format": "json",
                  "units": "e", "language": "en-US", "apiKey": api_key}
        try:
            return self._get(DAILY_7DAY_URL, params)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in (401, 403):
                raise
            logger.warning(
                "Daily 7-day forecast not entitled on this key (%s); "
                "falling back to 5-day.", status)
            try:
                return self._get(DAILY_5DAY_URL, params)
            except requests.HTTPError as exc2:
                status2 = exc2.response.status_code if exc2.response is not None else None
                if status2 in (401, 403):
                    raise RuntimeError(
                        "Weather Underground API key rejected "
                        "(check the key and its entitlements).")
                raise

    def _get(self, url, params):
        response = requests.get(url, params=params, timeout=30)
        response.raise_for_status()
        return response.json()

    def _get_data(self, api_key, lat, lon, station_id, interval):
        """Return cached data when fresh, else fetch from WU.

        Daily is the must-have call. Hourly is best-effort (401/403 means
        the key is not entitled; we log and render daily-only). Current
        conditions try the PWS station, then the v3 geocode endpoint, then
        fall back to the daily daypart segment at draw time.
        """
        cached = self._load_cache()
        if cached:
            age = datetime.now(timezone.utc).timestamp() - cached.get("fetched_at", 0)
            if age < interval * 60:
                logger.debug("Using cached WU data (age %.0fs).", age)
                return cached

        fresh = {
            "fetched_at": datetime.now(timezone.utc).timestamp(),
            "daily": None,
            "hourly": None,
            "hourly_available": False,
            "current": None,
            "current_source": None,
        }

        # --- Daily (7day, fall back to 5day on auth failure) ---
        try:
            fresh["daily"] = self._fetch_daily(api_key, lat, lon)
        except requests.RequestException as exc:
            logger.error("Daily forecast request failed: %s", exc)
            if cached:
                logger.warning("Using stale WU cache after fetch failure.")
                return cached
            raise RuntimeError(
                "Weather Underground request failure, please check logs.")

        # --- Hourly (best effort) ---
        try:
            fresh["hourly"] = self._get(HOURLY_3DAY_URL, {
                "geocode": f"{lat},{lon}", "format": "json",
                "units": "e", "language": "en-US", "apiKey": api_key,
            })
            fresh["hourly_available"] = True
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (401, 403):
                logger.warning(
                    "Hourly forecast not entitled on this key (%s); "
                    "rendering daily-only.", status)
            else:
                logger.warning("Hourly forecast request failed (%s).", exc)
        except requests.RequestException as exc:
            logger.warning("Hourly forecast request failed: %s", exc)

        # --- Current conditions ---
        if station_id:
            try:
                current = self._get(PWS_CURRENT_URL, {
                    "stationId": station_id, "format": "json",
                    "units": "e", "apiKey": api_key,
                })
                observations = current.get("observations") or []
                if observations:
                    fresh["current"] = observations[0]
                    fresh["current_source"] = "pws"
                else:
                    logger.warning(
                        "PWS station %s returned no recent observation "
                        "(data expires after 60 min).", station_id)
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                logger.warning(
                    "PWS current conditions failed (%s); trying geocode.", status)
            except requests.RequestException as exc:
                logger.warning("PWS current conditions failed: %s", exc)

        if fresh["current"] is None:
            try:
                current = self._get(V3_CURRENT_URL, {
                    "geocode": f"{lat},{lon}", "format": "json",
                    "units": "e", "language": "en-US", "apiKey": api_key,
                })
                if current:
                    fresh["current"] = current
                    fresh["current_source"] = "v3"
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                logger.warning("v3 current conditions failed (%s).", status)
            except requests.RequestException as exc:
                logger.warning("v3 current conditions failed: %s", exc)

        self._save_cache(fresh)
        return fresh

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------
    def _build_view(self, data, tz):
        """Turn raw WU payloads into a plain view model for drawing."""
        daily = data["daily"]
        now = datetime.now(tz)

        days = []
        n_days = len(daily.get("dayOfWeek") or [])
        daypart = daily.get("daypart") or [{}]
        dp = daypart[0] if daypart else {}
        for i in range(n_days):
            day_idx = 2 * i
            night_idx = 2 * i + 1
            high = _num(_arr_get(daily.get("temperatureMax"), i))
            if high is None:
                high = _num(_arr_get(dp.get("temperature"), day_idx))
            if high is None:
                high = _num(_arr_get(daily.get("calendarDayTemperatureMax"), i))
            low = _num(_arr_get(daily.get("temperatureMin"), i))
            if low is None:
                low = _num(_arr_get(dp.get("temperature"), night_idx))
            if low is None:
                low = _num(_arr_get(daily.get("calendarDayTemperatureMin"), i))
            phrase = _arr_get(dp.get("wxPhraseShort"), day_idx)
            if not phrase:
                phrase = _arr_get(dp.get("wxPhraseShort"), night_idx)
            precip = _num(_arr_get(dp.get("precipChance"), day_idx))
            if precip is None:
                precip = _num(_arr_get(dp.get("precipChance"), night_idx))
            qpf = _num(_arr_get(daily.get("qpf"), i))
            icon = _arr_get(dp.get("iconCode"), day_idx)
            if icon is None:
                icon = _arr_get(dp.get("iconCode"), night_idx)
            day_name = _arr_get(daily.get("dayOfWeek"), i) or ""
            if day_name:
                day_name = day_name[:3].upper()
            else:
                valid = _parse_iso(_arr_get(daily.get("validTimeLocal"), i))
                day_name = valid.strftime("%a").upper() if valid else ""
            days.append({
                "name": day_name,
                "high": high,
                "low": low,
                "phrase": phrase or "",
                "precip": precip,
                "qpf": qpf,
                "glyph": self._glyph_kind(icon, phrase),
            })

        # --- Current conditions ---
        current = {"temp": None, "humidity": None, "phrase": "",
                   "feels_like": None, "label": None}
        source = data.get("current_source")
        raw = data.get("current")
        if source == "pws" and isinstance(raw, dict):
            imperial = raw.get("imperial") or {}
            current["temp"] = _num(imperial.get("temp"))
            if current["temp"] is None:
                current["temp"] = _num(raw.get("temp"))
            current["humidity"] = _num(raw.get("humidity"))
            if current["humidity"] is None:
                current["humidity"] = _num(imperial.get("humidity"))
            current["feels_like"] = _num(imperial.get("heatIndex"))
            if current["feels_like"] is None:
                current["feels_like"] = _num(imperial.get("windChill"))
            current["label"] = raw.get("neighborhood") or None
        elif source == "v3" and isinstance(raw, dict):
            current["temp"] = _num(raw.get("temperature"))
            current["humidity"] = _num(raw.get("relativeHumidity"))
            current["phrase"] = raw.get("wxPhraseShort") or raw.get("wxPhraseLong") or ""
            current["feels_like"] = _num(raw.get("temperatureFeelsLike"))

        if current["temp"] is None and days:
            # Daypart fallback: today's day segment, else the night one.
            current["temp"] = _num(_arr_get(dp.get("temperature"), 0))
            if current["temp"] is None:
                current["temp"] = _num(_arr_get(dp.get("temperature"), 1))
            if not current["phrase"]:
                current["phrase"] = (
                    _arr_get(dp.get("wxPhraseShort"), 0)
                    or _arr_get(dp.get("wxPhraseShort"), 1) or "")
            if current["humidity"] is None:
                current["humidity"] = _num(_arr_get(dp.get("relativeHumidity"), 0))
            if current["humidity"] is None:
                current["humidity"] = _num(_arr_get(dp.get("relativeHumidity"), 1))
            if current["feels_like"] is None:
                current["feels_like"] = _num(_arr_get(dp.get("temperatureHeatIndex"), 0))

        if not current["phrase"] and days:
            # PWS stations report no condition phrase; take today's
            # daypart segment so the top band is never blank.
            current["phrase"] = (
                _arr_get(dp.get("wxPhraseShort"), 0)
                or _arr_get(dp.get("wxPhraseShort"), 1) or "")

        # --- Current glyph (iconCode preferred, phrase as fallback) ---
        icon = None
        if source == "v3" and isinstance(raw, dict):
            icon = raw.get("iconCode")
        if icon is None:
            icon = _arr_get(dp.get("iconCode"), 0)
        if icon is None:
            icon = _arr_get(dp.get("iconCode"), 1)
        current["glyph"] = self._glyph_kind(icon, current["phrase"])

        # --- Hourly row: remaining hours of today, capped at 8 ---
        hours = []
        hourly = data.get("hourly") if data.get("hourly_available") else None
        if isinstance(hourly, dict):
            valid_times = hourly.get("validTimeLocal") or []
            hour_start = now.replace(minute=0, second=0, microsecond=0)
            for i, ts in enumerate(valid_times):
                dt = _parse_iso(ts)
                if dt is None:
                    continue
                if dt.date() != now.date():
                    continue
                if dt < hour_start:
                    continue
                temp = _num(_arr_get(hourly.get("temperature"), i))
                precip = _num(_arr_get(hourly.get("precipChance"), i))
                qpf = _num(_arr_get(hourly.get("qpf"), i))
                icon = _arr_get(hourly.get("iconCode"), i)
                phrase = _arr_get(hourly.get("wxPhraseShort"), i)
                hours.append({"dt": dt, "temp": temp, "precip": precip,
                              "qpf": qpf,
                              "glyph": self._glyph_kind(icon, phrase)})
                if len(hours) >= 8:
                    break

        fetched_at = data.get("fetched_at")
        updated = None
        if fetched_at:
            updated = datetime.fromtimestamp(fetched_at, tz=timezone.utc).astimezone(tz)

        return {
            "now": now,
            "updated": updated,
            "current": current,
            "days": days,
            "hours": hours,
            "hourly_available": bool(data.get("hourly_available")),
        }

    # ------------------------------------------------------------------
    # Fonts
    # ------------------------------------------------------------------
    _font_cache = {}

    @classmethod
    def _font(cls, size, bold=False):
        key = (size, bold)
        if key in cls._font_cache:
            return cls._font_cache[key]
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        path = os.path.join(FONT_DIR, name)
        try:
            font = ImageFont.truetype(path, size)
        except (OSError, IOError):
            font = ImageFont.load_default()
        cls._font_cache[key] = font
        return font

    @staticmethod
    def _wrap(draw, text, font, max_width):
        """Word-wrap text to fit max_width; returns a list of lines."""
        if not text:
            return []
        words = str(text).split()
        lines = []
        current = ""
        for word in words:
            trial = f"{current} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width:
                current = trial
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines or []

    @staticmethod
    def _glyph_kind(icon_code, phrase):
        """Map a WU iconCode (preferred) or condition phrase to a glyph."""
        if icon_code is not None:
            try:
                kind = _ICON_GLYPHS.get(int(icon_code))
            except (TypeError, ValueError):
                kind = None
            if kind:
                return kind
        text = (phrase or "").lower()
        if "snow" in text or "flurr" in text:
            return "snow"
        if any(w in text for w in ("rain", "shower", "drizzle", "thunder",
                                    "storm", "hail", "sleet")):
            return "rain"
        if any(w in text for w in ("fog", "haze", "mist")):
            return "fog"
        if "partly" in text or "mostly" in text:
            return "partly"
        if "cloud" in text or "overcast" in text:
            return "cloud"
        if any(w in text for w in ("sun", "clear", "fair", "hot")):
            return "sun"
        return "cloud"

    @staticmethod
    def _fit_line(draw, text, font, max_width):
        """Shorten text to fit max_width on one line.

        Abbreviates long words first ("Partly" -> "P."), then truncates
        with an ellipsis. Used for condition phrases in the narrow
        forecast columns.
        """
        text = str(text or "")
        for long_, short in (("Partly", "P."), ("Mostly", "M."),
                             ("Scattered", "Sct."), ("Isolated", "Iso.")):
            text = text.replace(long_, short)
        if draw.textlength(text, font=font) <= max_width:
            return text
        while len(text) > 1 and draw.textlength(text + "…", font=font) > max_width:
            text = text[:-1].rstrip()
        return text + "…" if text else ""

    @staticmethod
    def _precip_text(precip, qpf):
        """Format a precipitation line: '70% 0.18 in' (chance + QPF)."""
        parts = []
        if precip is not None:
            parts.append(f"{round(precip)}%")
        if qpf is not None:
            parts.append(f"{qpf:.2f} in")
        return " ".join(parts) if parts else "--"

    @staticmethod
    def _text_center(draw, cx, y, text, font, fill):
        w = draw.textlength(text, font=font)
        draw.text((cx - w / 2, y), text, font=font, fill=fill)

    @staticmethod
    def _text_right(draw, x, y, text, font, fill):
        w = draw.textlength(text, font=font)
        draw.text((x - w, y), text, font=font, fill=fill)

    # ------------------------------------------------------------------
    # Drawing — 800x480 landscape (adapts to get_resolution())
    # ------------------------------------------------------------------
    def _draw(self, dimensions, view, tz):
        width, height = dimensions
        image = Image.new("RGB", (width, height), WHITE)
        draw = ImageDraw.Draw(image)
        margin = 16
        content_w = width - 2 * margin

        now = view["now"]
        current = view["current"]

        # ---------- Top band: current conditions ----------
        # Layout ported from the approved preview: big temp at left,
        # condition phrase above a large humidity %, location/date/
        # updated right-aligned. No "Humidity" label, no feels-like.
        temp = current["temp"]
        temp_str = f"{round(temp)}°F" if temp is not None else "--°F"
        temp_font = self._font(92, bold=True)
        draw.text((margin, 8), temp_str, font=temp_font, fill=BLACK)
        temp_w = draw.textlength(temp_str, font=temp_font)

        tx = margin + 235
        if margin + temp_w + 16 > tx:
            # A 3-digit temperature would run into the info column.
            tx = margin + temp_w + 16

        date_str = now.strftime("%A, %b %d, %Y")
        updated = view["updated"] or now
        updated_str = "Updated " + updated.strftime("%I:%M %p").lstrip("0")

        phrase = current["phrase"] or ""
        if phrase:
            # Keep the phrase clear of the right-hand date block.
            date_w = draw.textlength(date_str, font=self._font(26))
            date_x0 = width - margin - date_w
            phrase = self._fit_line(draw, phrase, self._font(30, bold=True),
                                    max(40, date_x0 - tx - 12))
            draw.text((tx, 22), phrase, font=self._font(30, bold=True),
                      fill=BLACK)
        hum = current["humidity"]
        hum_str = f"{round(hum)}%" if hum is not None else "--%"
        draw.text((tx, 58), hum_str, font=self._font(52, bold=True), fill=BLACK)

        # Current glyph: large, centred in the free space between the
        # middle text (phrase/humidity) and the right-hand block, and
        # vertically centred in the top band.
        label = current["label"] or "Bothell, WA"
        phrase_w = draw.textlength(phrase, font=self._font(30, bold=True)) if phrase else 0
        hum_w = draw.textlength(hum_str, font=self._font(52, bold=True))
        gap_left = tx + max(phrase_w, hum_w)
        label_w = draw.textlength(label, font=self._font(30, bold=True))
        date_w = draw.textlength(date_str, font=self._font(26))
        upd_w = draw.textlength(updated_str, font=self._font(18))
        gap_right = width - margin - max(label_w, date_w, upd_w)
        gap_w = gap_right - gap_left
        if gap_w >= 50:
            glyph_cx = (gap_left + gap_right) / 2
            glyph_r = max(13, min(26, gap_w // 2 - 8))
        else:
            glyph_cx, glyph_r = tx + 200, 13
        _draw_glyph(draw, glyph_cx, 59, current.get("glyph") or "cloud",
                    r=glyph_r)

        self._text_right(draw, width - margin, 12, label,
                         self._font(30, bold=True), BLACK)
        self._text_right(draw, width - margin, 48, date_str,
                         self._font(26), BLACK)
        self._text_right(draw, width - margin, 80, updated_str,
                         self._font(18), GREY)
        draw.line([(margin, 118), (width - margin, 118)], fill=BLACK, width=2)

        # ---------- 7-day forecast ----------
        draw.text((margin, 130), "7-DAY FORECAST",
                  font=self._font(20, bold=True), fill=BLACK)

        days = view["days"]
        n = len(days)
        if n:
            col_w = content_w / n
            for i, day in enumerate(days):
                cx = margin + col_w * i
                center = cx + col_w / 2
                if i > 0:
                    draw.line([(cx, 153), (cx, 300)],
                              fill=LIGHT_GREY, width=1)
                self._text_center(draw, center, 156, day["name"] or "",
                                  self._font(20, bold=True), BLACK)
                # High/low on ONE line: 50°/41° — high red, slash black,
                # low blue, centred as a group.
                hi = day["high"]
                lo = day["low"]
                hi_s = f"{round(hi)}°" if hi is not None else "--"
                lo_s = f"{round(lo)}°" if lo is not None else "--"
                fnt = self._font(26, bold=True)
                w_hi = draw.textlength(hi_s, font=fnt)
                w_sep = draw.textlength("/", font=fnt)
                w_lo = draw.textlength(lo_s, font=fnt)
                if w_hi + w_sep + w_lo > col_w - 4:
                    fnt = self._font(22, bold=True)
                    w_hi = draw.textlength(hi_s, font=fnt)
                    w_sep = draw.textlength("/", font=fnt)
                    w_lo = draw.textlength(lo_s, font=fnt)
                x0 = center - (w_hi + w_sep + w_lo) / 2
                draw.text((x0, 182), hi_s, font=fnt, fill=RED)
                draw.text((x0 + w_hi, 182), "/", font=fnt, fill=BLACK)
                draw.text((x0 + w_hi + w_sep, 182), lo_s, font=fnt, fill=BLUE)
                _draw_glyph(draw, center, 230, day.get("glyph") or "cloud",
                            r=19)
                phrase = self._fit_line(draw, day["phrase"] or "",
                                        self._font(16), col_w - 8)
                self._text_center(draw, center, 260, phrase,
                                  self._font(16), BLACK)
                text = self._precip_text(day.get("precip"), day.get("qpf"))
                pfont = self._font(16)
                if draw.textlength(text, font=pfont) > col_w - 8:
                    pfont = self._font(14)
                self._text_center(draw, center, 282, text, pfont, BLUE)
        draw.line([(margin, 308), (width - margin, 308)], fill=BLACK, width=2)

        # ---------- Hourly row for today (runs to the bottom; no footer) ----------
        draw.text((margin, 320), "TODAY — HOURLY",
                  font=self._font(20, bold=True), fill=BLACK)

        hours = view["hours"]
        if not view["hourly_available"]:
            draw.text((margin, 380),
                      "Hourly forecast is not available for this API key — daily only.",
                      font=self._font(22), fill=GREY)
        elif not hours:
            draw.text((margin, 380), "No more hours left today.",
                      font=self._font(22), fill=GREY)
        else:
            # Fixed-width slots, left-aligned; fewer slots late in the day
            # just leave the rest of the row empty rather than stretching.
            slot_w = content_w / 8
            for i, hour in enumerate(hours):
                cx = margin + slot_w * i
                center = cx + slot_w / 2
                if i > 0:
                    draw.line([(cx, 338), (cx, 458)],
                              fill=LIGHT_GREY, width=1)
                label = hour["dt"].strftime("%I").lstrip("0") + (
                    "a" if hour["dt"].hour < 12 else "p")
                self._text_center(draw, center, 342, label,
                                  self._font(20, bold=True), BLACK)
                if hour["temp"] is not None:
                    text = f"{round(hour['temp'])}°"
                    self._text_center(draw, center, 366, text,
                                      self._font(24, bold=True), BLACK)
                _draw_glyph(draw, center, 420, hour.get("glyph") or "cloud",
                            r=16)
                text = self._precip_text(hour.get("precip"), hour.get("qpf"))
                self._text_center(draw, center, 448, text,
                                  self._font(14), BLUE)
        return image
