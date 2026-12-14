"""
Weather Lookup Module for Amigo Voice Assistant.
Keyless weather service using Open-Meteo (fast, reliable) with wttr.in fallback. Zero API keys.
"""

import threading
import time
from urllib.parse import quote
import requests

# 5-minute in-memory cache to prevent duplicate network calls across tools & widgets
_WEATHER_CACHE: dict[str, tuple[float, dict]] = {}
_WEATHER_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 300.0  # 5 minutes

_WMO_CODES: dict[int, tuple[str, str]] = {
    0: ("Clear sky", "sunny"),
    1: ("Mainly clear", "sunny"),
    2: ("Partly cloudy", "partly-cloudy"),
    3: ("Overcast", "cloudy"),
    45: ("Foggy", "fog"),
    48: ("Depositing rime fog", "fog"),
    51: ("Light drizzle", "rain"),
    53: ("Moderate drizzle", "rain"),
    55: ("Dense drizzle", "rain"),
    61: ("Slight rain", "rain"),
    63: ("Moderate rain", "rain"),
    65: ("Heavy rain", "rain"),
    71: ("Slight snow", "snow"),
    73: ("Moderate snow", "snow"),
    75: ("Heavy snow", "snow"),
    80: ("Rain showers", "rain"),
    81: ("Moderate showers", "rain"),
    82: ("Violent showers", "rain"),
    95: ("Thunderstorm", "thunderstorm"),
    96: ("Thunderstorm with hail", "thunderstorm"),
    99: ("Severe thunderstorm", "thunderstorm"),
}


def _fetch_open_meteo(city_clean: str) -> dict | None:
    """Fast, keyless weather lookup via Open-Meteo Geocoding + Forecast APIs."""
    if not city_clean:
        return None
    geo_resp = requests.get(
        f"https://geocoding-api.open-meteo.com/v1/search?name={quote(city_clean)}&count=1&language=en&format=json",
        timeout=4,
        headers={"User-Agent": "AmigoAI/1.0"},
    )
    if geo_resp.status_code != 200:
        return None
    results = geo_resp.json().get("results") or []
    if not results:
        return None

    loc = results[0]
    lat, lon = loc.get("latitude"), loc.get("longitude")
    if lat is None or lon is None:
        return None

    resolved_city = loc.get("name") or city_clean.title()
    fc_resp = requests.get(
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        "&daily=temperature_2m_max,temperature_2m_min,uv_index_max"
        "&timezone=auto&forecast_days=1",
        timeout=4,
        headers={"User-Agent": "AmigoAI/1.0"},
    )
    if fc_resp.status_code != 200:
        return None

    fc = fc_resp.json()
    cur = fc.get("current") or {}
    daily = fc.get("daily") or {}

    temp_val = cur.get("temperature_2m")
    if temp_val is None:
        return None

    temp_c = str(round(float(temp_val)))
    temp_f = str(round(float(temp_val) * 9 / 5 + 32))
    feels_val = cur.get("apparent_temperature", temp_val)
    feels_like_c = str(round(float(feels_val)))
    humidity = str(round(float(cur.get("relative_humidity_2m", 0))))
    wind_kmph = str(round(float(cur.get("wind_speed_10m", 0))))
    wmo = int(cur.get("weather_code", 0) or 0)
    condition, icon_type = _WMO_CODES.get(wmo, ("Clear", "sunny"))

    uv_list = daily.get("uv_index_max") or [0]
    uv_index = str(round(float(uv_list[0] or 0))) if uv_list else "0"
    min_list = daily.get("temperature_2m_min") or [temp_val]
    max_list = daily.get("temperature_2m_max") or [temp_val]
    min_c = str(round(float(min_list[0]))) if min_list else temp_c
    max_c = str(round(float(max_list[0]))) if max_list else temp_c

    return {
        "success": True,
        "city": resolved_city,
        "temp_c": temp_c,
        "temperature": temp_c,
        "temp_f": temp_f,
        "feels_like_c": feels_like_c,
        "humidity": humidity,
        "wind_kmph": wind_kmph,
        "uv_index": uv_index,
        "condition": condition,
        "weather_code": str(wmo),
        "icon_type": icon_type,
        "morning_c": min_c,
        "midday_c": max_c,
        "evening_c": temp_c,
        "min_c": min_c,
        "max_c": max_c,
    }


def get_weather_data(city=""):
    """
    Fetches rich structured weather data without API keys.
    Uses Open-Meteo first for speed/reliability, with wttr.in as fallback.
    Caches responses for 5 minutes to prevent duplicate network calls.
    """
    city_clean = city.strip() if city else ""
    cache_key = city_clean.lower()
    now = time.time()

    with _WEATHER_CACHE_LOCK:
        if cache_key in _WEATHER_CACHE:
            cached_time, cached_data = _WEATHER_CACHE[cache_key]
            if now - cached_time < _CACHE_TTL:
                return cached_data

    # 1. Primary: Open-Meteo (fast & reliable when city is known)
    if city_clean:
        try:
            om_res = _fetch_open_meteo(city_clean)
            if om_res:
                with _WEATHER_CACHE_LOCK:
                    _WEATHER_CACHE[cache_key] = (now, om_res)
                return om_res
        except Exception:
            pass

    # 2. Fallback: wttr.in (also handles empty city via IP lookup)
    url = f"https://wttr.in/{quote(city_clean)}?format=j1" if city_clean else "https://wttr.in/?format=j1"

    try:
        response = requests.get(url, timeout=6, headers={"User-Agent": "AmigoAI/1.0"})
        if response.status_code == 200:
            data = response.json()
            current = data.get("current_condition", [{}])[0]
            nearest = data.get("nearest_area", [{}])[0]

            resolved_city = city_clean.capitalize()
            if not resolved_city:
                area_names = nearest.get("areaName", [{}])
                resolved_city = area_names[0].get("value", "Local") if area_names else "Local"

            temp_c = str(current.get("temp_C", "0"))
            temp_f = str(current.get("temp_F", "32"))
            feels_like_c = str(current.get("FeelsLikeC", temp_c))
            humidity = str(current.get("humidity", "0"))
            wind_kmph = str(current.get("windspeedKmph", "0"))
            uv_raw = current.get("uvIndex", "0")
            uv_index = str(int(uv_raw)) if str(uv_raw).isdigit() else "0"
            weather_desc_list = current.get("weatherDesc", [{}])
            weather_desc = (
                weather_desc_list[0].get("value", "Clear")
                if isinstance(weather_desc_list, list) and weather_desc_list and isinstance(weather_desc_list[0], dict)
                else "Clear"
            )
            weather_code = current.get("weatherCode", "113")

            icon_type = "sunny"
            code_int = int(weather_code) if str(weather_code).isdigit() else 113
            if code_int in (116, 119, 122):
                icon_type = "partly-cloudy" if code_int == 116 else "cloudy"
            elif code_int in (143, 248, 260):
                icon_type = "fog"
            elif code_int in (200, 386, 389, 392, 395):
                icon_type = "thunderstorm"
            elif code_int in (179, 182, 185, 227, 230, 317, 320, 323, 326, 329, 332, 335, 338, 350, 368, 371):
                icon_type = "snow"
            elif code_int in (176, 263, 266, 281, 284, 293, 296, 299, 302, 305, 308, 311, 314, 353, 356, 359):
                icon_type = "rain"

            weather_list = data.get("weather", [])
            forecast_today = weather_list[0] if (isinstance(weather_list, list) and weather_list and isinstance(weather_list[0], dict)) else {}
            hourly = forecast_today.get("hourly", []) if isinstance(forecast_today, dict) else []
            morning_c = hourly[2].get("tempC", temp_c) if (len(hourly) > 2 and isinstance(hourly[2], dict)) else temp_c
            midday_c = hourly[4].get("tempC", temp_c) if (len(hourly) > 4 and isinstance(hourly[4], dict)) else temp_c
            evening_c = hourly[6].get("tempC", temp_c) if (len(hourly) > 6 and isinstance(hourly[6], dict)) else temp_c
            min_c = forecast_today.get("mintempC", temp_c) if isinstance(forecast_today, dict) else temp_c
            max_c = forecast_today.get("maxtempC", temp_c) if isinstance(forecast_today, dict) else temp_c

            res = {
                "success": True,
                "city": resolved_city,
                "temp_c": temp_c,
                "temperature": temp_c,
                "temp_f": temp_f,
                "feels_like_c": feels_like_c,
                "humidity": humidity,
                "wind_kmph": wind_kmph,
                "uv_index": uv_index,
                "condition": weather_desc,
                "weather_code": weather_code,
                "icon_type": icon_type,
                "morning_c": morning_c,
                "midday_c": midday_c,
                "evening_c": evening_c,
                "min_c": min_c,
                "max_c": max_c,
            }
            with _WEATHER_CACHE_LOCK:
                _WEATHER_CACHE[cache_key] = (now, res)
            return res
    except Exception as e:
        return {
            "success": False,
            "city": city_clean or "Local",
            "error": str(e),
            "temp_c": "--",
            "condition": "Offline",
            "icon_type": "sunny",
        }

    return {
        "success": False,
        "city": city_clean or "Local",
        "temp_c": "--",
        "condition": "Unavailable",
        "icon_type": "sunny",
    }


def get_weather(city):
    """Fetch weather for a city and synthesize natural output via dialogue layer."""
    from amigo.core import dialogue

    if not city:
        res = dialogue.needs_input_result("weather_lookup", ["city"])
        return dialogue.generate_reply("weather", res)

    data = get_weather_data(city)
    if data.get("success"):
        res = dialogue.ok_result("weather_fetched", data)
    else:
        res = dialogue.error_result(
            "weather_lookup",
            "WEATHER_UNAVAILABLE",
            str(data.get("error") or ""),
            data={"city": city},
        )
    return dialogue.generate_reply(f"weather in {city}", res)
