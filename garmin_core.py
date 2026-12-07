"""Pure Garmin helpers shared by the stdio MCP server (garmin_mcp.py) and the
backend. Deliberately free of the mcp library and of any global Garmin client,
so an mcp upgrade can't break backend endpoints that only need these."""

import logging
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TYPE_PREF = {"road_biking": 0, "cycling": 1}


def _has_power(a: dict) -> bool:
    """True when Garmin's activity summary reports any power for the ride."""
    return bool(a.get("avgPower") or a.get("maxPower") or a.get("normPower"))


def _seconds(v: Any) -> float:
    """A duration in seconds from a Garmin field; anything non-numeric, negative,
    NaN or infinite counts as 0 so one odd activity cannot break a whole listing."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return 0.0
    return float(v) if v > 0 else 0.0


def _start_str(a: dict) -> str:
    s = a.get("startTimeLocal")
    return s if isinstance(s, str) else ""


def _dedup(activities: list[dict], prefer_power: bool = True) -> list[dict]:
    """Merge overlapping activities (a watch and a bike computer, or a watch and
    Zwift, recording the same ride) into one.

    The member that reports power wins, then the longest: a watch-recorded duplicate
    with no power meter is often longer than the Zwift / power-meter ride and must not
    hide it. prefer_power=False keeps the longest regardless of power."""

    def _interval(a: dict):
        try:
            start = datetime.fromisoformat(_start_str(a))
            start = start.replace(tzinfo=None)  # naive and aware never compare
            end = start + timedelta(seconds=_seconds(a.get("duration")))
        except (ValueError, OverflowError):
            return None, None
        return start, end

    def _overlaps(a: dict, b: dict) -> bool:
        s1, e1 = _interval(a)
        s2, e2 = _interval(b)
        if not (s1 and s2):
            return False
        return s1 < e2 and s2 < e1

    sorted_acts = sorted(activities, key=_start_str)
    groups: list[list[dict]] = []

    for a in sorted_acts:
        merged = False
        for g in groups:
            if any(_overlaps(a, member) for member in g):
                g.append(a)
                merged = True
                break
        if not merged:
            groups.append([a])

    out = []
    for candidates in groups:
        best = max(
            candidates,
            key=lambda a: (
                prefer_power and _has_power(a),
                _seconds(a.get("duration")),
            ),
        )
        out.append(best)

    out.sort(key=_start_str, reverse=True)
    return out


# Garmin cycling typeKeys aren't all spelled "*cycling*": a standard road ride is
# "road_biking" and a Zwift ride is "virtual_ride".
_CYCLING_TYPE_MARKERS = ("cycl", "bik", "bmx", "ride")


def _elevation_gain_m(a: dict) -> float:
    """An activity's elevationGain in metres; missing, non-numeric, negative or
    non-finite values count as 0 (a sum must not be broken by, nor invent, data)."""
    v = a.get("elevationGain")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return 0.0
    return float(v) if v > 0 else 0.0


def _weekly_ride_summary(week_start: date, acts: list[dict]) -> dict[str, Any]:
    """Summarise one Monday-to-Sunday week of already-deduplicated activities,
    counting only cycling (outdoor and Zwift). Shared by garmin_mcp.get_weekly_trends
    and the backend's per-user equivalent."""
    rides = [
        a
        for a in acts
        if any(
            marker in (a.get("activityType", {}).get("typeKey") or "").lower()
            for marker in _CYCLING_TYPE_MARKERS
        )
    ]
    powers = [a["avgPower"] for a in rides if a.get("avgPower")]
    # Climbing is split, never summed: Zwift/indoor elevation is virtual and must not
    # count as real climbing (e.g. toward the 16,000 m tour goal). A missing elevation
    # counts as 0 here; it is never estimated.
    outdoor_m = sum(_elevation_gain_m(a) for a in rides if not _activity_indoor(a))
    virtual_m = sum(_elevation_gain_m(a) for a in rides if _activity_indoor(a))
    return {
        "week_start": week_start.isoformat(),
        "week_end": (week_start + timedelta(days=6)).isoformat(),
        "ride_count": len(rides),
        "total_km": round(sum(a.get("distance", 0) for a in rides) / 1000, 1),
        "total_hours": round(sum(a.get("duration", 0) for a in rides) / 3600, 1),
        "avg_power_w": round(sum(powers) / len(powers), 1) if powers else None,
        # Real climbing: outdoor rides only. This is the figure for tour progress.
        "elevation_outdoor_m": round(outdoor_m),
        # Virtual climbing: Zwift (virtual_ride) and indoor rides, kept separate.
        "elevation_virtual_m": round(virtual_m),
    }


def _weather_code_desc(code: int | None) -> str:
    codes = {
        0: "Clear sky",
        1: "Mainly clear",
        2: "Partly cloudy",
        3: "Overcast",
        45: "Foggy",
        48: "Icy fog",
        51: "Light drizzle",
        53: "Drizzle",
        55: "Heavy drizzle",
        61: "Light rain",
        63: "Rain",
        65: "Heavy rain",
        71: "Light snow",
        73: "Snow",
        75: "Heavy snow",
        80: "Light showers",
        81: "Showers",
        82: "Heavy showers",
        95: "Thunderstorm",
        96: "Thunderstorm with hail",
        99: "Thunderstorm with heavy hail",
    }
    return codes.get(code, f"Code {code}") if code is not None else "Unknown"


def _wind_dir(deg: float | None) -> str | None:
    if deg is None:
        return None
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return dirs[round(deg / 45) % 8]


def _clothing_advice(
    feels_like_c: float | None,
    wind_mph: float | None,
    precipitation_mm: float | None,
) -> list[str]:
    """Rule-based cycling kit advice for a given set of conditions.

    Thresholds are feels-like (wind-chill-adjusted) temperature, not raw
    temperature, since that's what actually determines how cold a ride feels.
    """
    advice: list[str] = []

    if feels_like_c is not None:
        if feels_like_c < 0:
            advice.append(
                "Below freezing — full winter kit: thermal base layer, "
                "winter jacket, thermal tights, lobster mitts or thick gloves, "
                "neck warmer, toe covers."
            )
        elif feels_like_c < 5:
            advice.append(
                "Cold — thermal tights, long-sleeve thermal jersey + jacket, "
                "full-finger winter gloves, buff or neck warmer, shoe covers."
            )
        elif feels_like_c < 10:
            advice.append(
                "Chilly — leg/knee warmers, long-sleeve jersey + light jacket, "
                "full-finger gloves."
            )
        elif feels_like_c < 15:
            advice.append(
                "Cool — arm/leg warmers or a light long-sleeve layer over a jersey."
            )
        elif feels_like_c < 20:
            advice.append(
                "Mild — shorts and a light long-sleeve or short-sleeve jersey."
            )
        else:
            advice.append("Warm — shorts, short-sleeve jersey.")

    if wind_mph is not None and wind_mph >= 25:
        advice.append(
            "Very windy — exposed routes will be hard going; consider an "
            "indoor session or a sheltered route instead."
        )
    elif wind_mph is not None and wind_mph >= 15:
        advice.append("Windy — a windproof gilet or jacket is worth packing.")

    if precipitation_mm is not None and precipitation_mm > 0:
        advice.append(
            "Wet roads expected — mudguards, a waterproof layer, and "
            "lights for reduced visibility."
        )

    return advice


# Hour-by-hour ride planning. A day is only as good as the hours you can
# actually ride in: a 6am downpour with a dry afternoon is a fine day, and a
# "dry" day whose only dry hours are at 3am is not.
RIDE_MIN_HOURS = 2
_DAYLIGHT_FALLBACK = range(7, 21)  # local hours, used only if is_day is missing


# What each kind of ride tolerates. A wet road ride is much worse than a wet
# MTB ride (grip, spray, cold, and roads stay wet long after the rain stops),
# so road is strict, gravel middling, and MTB shrugs off ordinary rain.
# poor_* = not worth riding; ok_* = rideable but not ideal.
RIDE_TYPES = {
    "road": dict(
        poor_mm=0.5, poor_chance=60, poor_wind=25, poor_gust=35,
        ok_mm=0.1, ok_chance=30, ok_wind=18, ok_gust=28, damp_ok_mm=0.2,
    ),
    "gravel": dict(
        poor_mm=1.0, poor_chance=75, poor_wind=28, poor_gust=38,
        ok_mm=0.2, ok_chance=45, ok_wind=20, ok_gust=30, damp_ok_mm=1.0,
    ),
    "mtb": dict(
        poor_mm=2.5, poor_chance=95, poor_wind=30, poor_gust=42,
        ok_mm=0.5, ok_chance=60, ok_wind=22, ok_gust=32, damp_ok_mm=None,
    ),
}  # fmt: skip
DAMP_LOOKBACK_HOURS = 3  # rain this recent still leaves the surface wet


def _rate_hour(h: dict[str, Any], ride_type: str = "road") -> str:
    """Rate one forecast hour for riding: "good", "ok" (rideable, not ideal) or
    "poor" (night, too wet or windy for this ride type, or very cold/hot)."""
    t = RIDE_TYPES.get(ride_type) or RIDE_TYPES["road"]
    is_day = h.get("is_day")
    if is_day is None:
        is_day = int(h["time"][:2]) in _DAYLIGHT_FALLBACK
    if not is_day:
        return "poor"
    mm = h.get("precipitation_mm") or 0
    chance = h.get("precipitation_chance_pct") or 0
    wind = h.get("wind_mph") or 0
    gust = h.get("gust_mph") or wind
    feels = h.get("feels_like_c")
    if mm >= t["poor_mm"] or chance >= t["poor_chance"]:
        return "poor"
    if wind >= t["poor_wind"] or gust >= t["poor_gust"]:
        return "poor"
    if feels is not None and (feels < 2 or feels > 32):
        return "poor"
    damp = (h.get("recent_precip_mm") or 0) >= (t["damp_ok_mm"] or float("inf"))
    if mm >= t["ok_mm"] or chance >= t["ok_chance"] or damp:
        return "ok"
    if wind >= t["ok_wind"] or gust >= t["ok_gust"]:
        return "ok"
    if feels is not None and (feels < 6 or feels > 28):
        return "ok"
    return "good"


def _window_score(w: dict[str, Any]) -> float:
    return w["good_hours"] + 0.4 * (w["hours"] - w["good_hours"])


def ride_windows(
    hours: list[dict[str, Any]], min_hours: int = RIDE_MIN_HOURS, limit: int = 2
) -> list[dict[str, Any]]:
    """Best consecutive runs of rideable hours (each hour needs a `ride_rating`),
    at least `min_hours` long, best first. Longer and drier wins, but a short
    perfect window beats a long marginal one."""
    min_hours = max(1, min_hours)
    runs: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for h in [*hours, None]:
        if h is not None and h["ride_rating"] != "poor":
            cur.append(h)
            continue
        if len(cur) >= min_hours:
            runs.append(cur)
        cur = []
    windows = []
    for run in runs:
        last = int(run[-1]["time"][:2]) + 1
        windows.append(
            {
                "start": run[0]["time"],
                "end": f"{last:02d}:00",
                "hours": len(run),
                "good_hours": sum(1 for h in run if h["ride_rating"] == "good"),
                "avg_temp_c": round(sum(h["temp_c"] for h in run) / len(run), 1),
                "max_wind_mph": max(h["wind_mph"] for h in run),
                "max_precip_chance_pct": max(
                    h["precipitation_chance_pct"] for h in run
                ),
                "total_precip_mm": round(
                    sum(h.get("precipitation_mm") or 0 for h in run), 1
                ),
            }
        )
    for w in windows:
        w["score"] = round(_window_score(w), 1)
    windows.sort(key=lambda w: (-w["score"], w["total_precip_mm"], w["max_wind_mph"]))
    return windows[:limit]


def get_weather(
    latitude: float,
    longitude: float,
    days: int = 3,
    min_ride_hours: int = RIDE_MIN_HOURS,
    ride_type: str = "road",
) -> dict[str, Any]:
    """Get current weather and cycling forecast using OpenMeteo (free, no API key needed).

    Returns current conditions and a daily forecast with cycling-relevant metrics:
    temperature, feels-like temperature, wind speed/direction, precipitation,
    rule-based clothing/kit advice, and an hour-by-hour breakdown for each day
    (temp, feels-like, wind, gusts, rain, daylight, and a good/ok/poor ride
    rating). Each day also lists its best ride windows (consecutive rideable
    daylight hours), and 'rideable' means such a window exists: a wet morning
    with a dry afternoon is rideable. How much rain and wind counts as rideable
    depends on ride_type (road is strictest, MTB most tolerant), and a road
    stays "damp" for a few hours after rain stops.

    Args:
        latitude: Location latitude (e.g. 51.45 for Reading, UK).
        longitude: Location longitude (e.g. -0.97 for Reading, UK).
        days: Forecast days (1-7, default 3).
        min_ride_hours: Shortest ride window to look for, in hours (default 2).
        ride_type: "road" (default), "gravel" or "mtb": sets how wet and windy
            is still rideable. Wet road rides are much worse than wet MTB rides.
    """
    import json as _json
    import urllib.parse
    import urllib.request

    days = max(1, min(days, 7))
    params = urllib.parse.urlencode(
        {
            "latitude": latitude,
            "longitude": longitude,
            "current": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "precipitation",
                    "wind_speed_10m",
                    "wind_direction_10m",
                    "weather_code",
                    "relative_humidity_2m",
                ]
            ),
            "daily": ",".join(
                [
                    "temperature_2m_max",
                    "temperature_2m_min",
                    "apparent_temperature_max",
                    "apparent_temperature_min",
                    "precipitation_sum",
                    "wind_speed_10m_max",
                    "wind_direction_10m_dominant",
                    "weather_code",
                ]
            ),
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "precipitation_probability",
                    "wind_speed_10m",
                    "weather_code",
                    "precipitation",
                    "wind_gusts_10m",
                    "is_day",
                ]
            ),
            "wind_speed_unit": "mph",
            "timezone": "auto",
            "forecast_days": days,
        }
    )
    with urllib.request.urlopen(
        f"https://api.open-meteo.com/v1/forecast?{params}", timeout=10
    ) as resp:
        data = _json.loads(resp.read())

    current = data.get("current", {})
    daily = data.get("daily", {})
    hourly = data.get("hourly", {})

    # Open-Meteo returns one flat hourly series for the whole window (e.g. 7 days
    # of "2024-01-01T00:00" timestamps), not grouped by day — bucket by date so
    # each forecast day can carry its own hour-by-hour breakdown.
    hourly_by_date: dict[str, list[dict[str, Any]]] = {}
    for i, ts in enumerate(hourly.get("time", [])):
        hourly_by_date.setdefault(ts[:10], []).append(
            {
                "time": ts[11:16],
                "temp_c": hourly["temperature_2m"][i],
                "feels_like_c": hourly["apparent_temperature"][i],
                "precipitation_chance_pct": hourly["precipitation_probability"][i],
                "wind_mph": hourly["wind_speed_10m"][i],
                "condition": _weather_code_desc(hourly["weather_code"][i]),
                # Optional series: absent in older/partial responses.
                "precipitation_mm": _at(hourly, "precipitation", i),
                "gust_mph": _at(hourly, "wind_gusts_10m", i),
                "is_day": None
                if _at(hourly, "is_day", i) is None
                else bool(hourly["is_day"][i]),
            }
        )
    # Rating needs the hours before it (rain last night wets this morning's
    # road), so walk the whole series in time order, not day by day.
    if ride_type not in RIDE_TYPES:
        ride_type = "road"
    recent: list[float] = []
    for hrs in hourly_by_date.values():
        for h in hrs:
            h["recent_precip_mm"] = round(sum(recent[-DAMP_LOOKBACK_HOURS:]), 1)
            h["surface_wet"] = h["recent_precip_mm"] >= 0.2
            h["ride_rating"] = _rate_hour(h, ride_type)
            recent.append(h.get("precipitation_mm") or 0)

    # Hours already gone today can't be ridden: judge windows from "now".
    now_hour = (current.get("time") or "")[:13]

    forecast = []
    for i, d in enumerate(daily.get("time", [])):
        feels_like_max = daily["apparent_temperature_max"][i]
        feels_like_min = daily["apparent_temperature_min"][i]
        # Average of the day's feels-like range as a stand-in for "typical
        # daytime feel" — the daily max/min alone skew toward midday peak or
        # overnight low, neither of which represents a typical ride window.
        feels_like_avg = round((feels_like_max + feels_like_min) / 2, 1)
        wind_mph = daily["wind_speed_10m_max"][i]
        precip_mm = daily["precipitation_sum"][i]
        day_hours = hourly_by_date.get(d, [])
        # A full hourly series is needed to judge windows; with less (partial
        # data) fall back to the old whole-day thresholds.
        if len(day_hours) >= 12:
            ridable_hours = [h for h in day_hours if f"{d}T{h['time'][:2]}" >= now_hour]
            windows = ride_windows(ridable_hours, min_ride_hours)
            rideable = bool(windows)
        else:
            windows = []
            rideable = precip_mm < 2 and wind_mph < 25
        forecast.append(
            {
                "date": d,
                "condition": _weather_code_desc(daily["weather_code"][i]),
                "temp_max_c": daily["temperature_2m_max"][i],
                "temp_min_c": daily["temperature_2m_min"][i],
                "feels_like_max_c": feels_like_max,
                "feels_like_min_c": feels_like_min,
                "precipitation_mm": precip_mm,
                "max_wind_mph": wind_mph,
                "wind_direction": _wind_dir(daily["wind_direction_10m_dominant"][i]),
                "rideable": rideable,
                "ride_windows": windows,
                "best_window": windows[0] if windows else None,
                "clothing_advice": _clothing_advice(
                    feels_like_avg, wind_mph, precip_mm
                ),
                "hourly": day_hours,
            }
        )

    return {
        "current": {
            "condition": _weather_code_desc(current.get("weather_code")),
            "temp_c": current.get("temperature_2m"),
            "feels_like_c": current.get("apparent_temperature"),
            "humidity_pct": current.get("relative_humidity_2m"),
            "precipitation_mm": current.get("precipitation"),
            "wind_mph": current.get("wind_speed_10m"),
            "wind_direction": _wind_dir(current.get("wind_direction_10m")),
            "clothing_advice": _clothing_advice(
                current.get("apparent_temperature"),
                current.get("wind_speed_10m"),
                current.get("precipitation"),
            ),
        },
        "forecast": forecast,
        "ride_type": ride_type,
    }


def _at(series: dict[str, Any], key: str, i: int) -> Any:
    """series[key][i], or None if the series is missing/short."""
    vals = series.get(key)
    return vals[i] if vals is not None and i < len(vals) else None


def _valid_hr_avg(readings: list) -> float | None:
    """Mean of real heart-rate readings only. A dropped strap/watch signal is
    recorded as 0 (or missing), and Garmin's own summary and lap averages count
    those zeros, so a ride with a long dropout reports an absurd average."""
    valid = [h for h in readings if h]
    return round(sum(valid) / len(valid), 1) if valid else None


# Garmin's summary averageHR counts a dropped signal as 0, so an average this far
# below the ride's own max HR means the signal went missing for much of the ride
# (a real ride averages well over half its max). 0.5 only catches clear dropouts.
HR_DROPOUT_RATIO = 0.5


def _avg_hr_fields(src: dict) -> dict[str, Any]:
    """avg_hr_bpm and hr_unreliable from a Garmin activity or summaryDTO dict. When
    the summary average is clearly dropout-diluted, report no average and flag it
    instead of a wrong number (the real figure needs the FIT file; see
    _hr_from_records)."""
    avg, peak = src.get("averageHR"), src.get("maxHR")
    unreliable = bool(avg and peak and avg < HR_DROPOUT_RATIO * peak)
    return {"avg_hr_bpm": None if unreliable else avg, "hr_unreliable": unreliable}


def _hr_from_records(records: list[dict], laps: list[dict]) -> dict[str, Any]:
    """Session and per-lap average HR recomputed from per-second FIT records,
    ignoring zero/missing readings, plus how much of the ride had a signal."""
    session_hrs = [r.get("heart_rate") for r in records]
    valid_count = sum(1 for h in session_hrs if h)

    lap_avgs: list[float | None] = []
    for lap in laps:
        start = lap.get("start_time")
        elapsed = lap.get("total_elapsed_time")
        in_lap = []
        if start is not None and elapsed is not None:
            end = start + timedelta(seconds=elapsed)
            in_lap = [
                r.get("heart_rate")
                for r in records
                if r.get("timestamp") is not None and start <= r["timestamp"] < end
            ]
        # No records matched the lap's time span: fall back to the lap's own field.
        lap_avgs.append(
            _valid_hr_avg(in_lap) if in_lap else lap.get("avg_heart_rate") or None
        )

    return {
        "avg_hr_bpm": _valid_hr_avg(session_hrs),
        "hr_coverage_pct": round(100 * valid_count / len(records)) if records else None,
        "lap_avg_hr_bpm": lap_avgs,
    }


def _parse_fit_zip(zip_bytes: bytes) -> dict[str, Any]:
    """Extract TSS, IF, kJ, threshold power, and per-lap breakdown from a FIT zip."""
    import io
    import zipfile

    from garmin_fit_sdk import Decoder, Stream

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        fit_name = next((n for n in z.namelist() if n.endswith(".fit")), None)
        if not fit_name:
            raise ValueError("No .fit file found in download")
        fit_bytes = z.read(fit_name)

    stream = Stream.from_bytes_io(io.BytesIO(fit_bytes))
    decoder = Decoder(stream)
    messages, _ = decoder.read(
        apply_scale_and_offset=True,
        convert_types_to_strings=True,
        expand_sub_fields=True,
        expand_components=True,
    )

    sess = (messages.get("session_mesgs") or [{}])[0]
    laps = messages.get("lap_mesgs") or []
    hr = _hr_from_records(messages.get("record_mesgs") or [], laps)

    def _lap_dict(lap: dict, i: int) -> dict:
        elapsed = lap.get("total_elapsed_time") or 0
        return {
            "lap": i + 1,
            "distance_km": round((lap.get("total_distance") or 0) / 1000, 2),
            "duration_min": round(elapsed / 60, 1),
            "avg_power_w": lap.get("avg_power"),
            "normalized_power_w": lap.get("normalized_power"),
            "avg_hr_bpm": hr["lap_avg_hr_bpm"][i],
            "avg_cadence_rpm": lap.get("avg_cadence"),
            "total_work_kj": round((lap.get("total_work") or 0) / 1000, 1),
            "avg_left_pco_mm": lap.get("avg_left_pco"),
            "avg_right_pco_mm": lap.get("avg_right_pco"),
            "avg_temperature_c": lap.get("avg_temperature"),
            "total_ascent_m": lap.get("total_ascent"),
        }

    return {
        "tss": sess.get("training_stress_score"),
        "intensity_factor": sess.get("intensity_factor"),
        "total_work_kj": round((sess.get("total_work") or 0) / 1000, 1),
        "threshold_power_w": sess.get("threshold_power"),
        "training_load": sess.get("training_load_peak"),
        "avg_temperature_c": sess.get("avg_temperature"),
        "avg_hr_bpm": hr["avg_hr_bpm"],
        "hr_coverage_pct": hr["hr_coverage_pct"],
        "laps": [_lap_dict(lap, i) for i, lap in enumerate(laps)],
    }


def _analyse_heart_rates(data: dict, d: str) -> dict[str, Any]:
    """Pure analysis of raw Garmin HR data for a given local date string."""
    resting = data.get("restingHeartRate") or 60
    readings = [
        (r[0], r[1]) for r in (data.get("heartRateValues") or []) if r[1] is not None
    ]

    if not readings:
        return {"date": d, "error": "No heart rate data available"}

    if len(readings) >= 2:
        # Use only short gaps (≤10 min) so device-off and cross-midnight gaps
        # don't skew the median away from the true sampling interval.
        short_gaps = sorted(
            g
            for g in (
                (readings[i + 1][0] - readings[i][0]) / 60000
                for i in range(len(readings) - 1)
            )
            if 0 < g <= 10
        )
        interval_min = short_gaps[len(short_gaps) // 2] if short_gaps else 1.0
    else:
        interval_min = 1.0

    # Percentage-based thresholds work better for fit users with low resting HR.
    # resting+20 misclassifies brisk walking as sedentary at resting HR ~52.
    light_threshold = round(resting * 1.2)
    moderate_threshold = round(resting * 1.5)
    active_threshold = round(resting * 1.8)

    buckets = {"sedentary": 0.0, "light": 0.0, "moderate": 0.0, "active": 0.0}
    current_streak = 0.0
    max_streak = 0.0
    activity_breaks = 0
    in_sedentary = False
    hourly: dict[int, list[int]] = {}

    try:
        fmt = "%Y-%m-%dT%H:%M:%S"
        gmt_start = datetime.strptime(data["startTimestampGMT"], fmt)
        local_start = datetime.strptime(data["startTimestampLocal"], fmt)
        tz_offset = timedelta(seconds=(local_start - gmt_start).total_seconds())
        local_tz = timezone(tz_offset)
    except Exception:
        local_tz = timezone(timedelta(0))

    for ts_ms, bpm in readings:
        local_dt = datetime.fromtimestamp(ts_ms / 1000, tz=local_tz)
        if local_dt.date().isoformat() != d:
            continue
        hour = local_dt.hour
        hourly.setdefault(hour, []).append(bpm)

        if bpm <= light_threshold:
            buckets["sedentary"] += interval_min
            current_streak += interval_min
            max_streak = max(max_streak, current_streak)
            in_sedentary = True
        else:
            if in_sedentary and current_streak >= 10:
                activity_breaks += 1
            current_streak = 0.0
            in_sedentary = False
            if bpm <= moderate_threshold:
                buckets["light"] += interval_min
            elif bpm <= active_threshold:
                buckets["moderate"] += interval_min
            else:
                buckets["active"] += interval_min

    if not hourly:
        return {"date": d, "error": "No heart rate data for this date"}

    if in_sedentary and current_streak >= 10:
        activity_breaks += 1

    return {
        "date": d,
        "resting_hr_bpm": resting,
        "thresholds_bpm": {
            "sedentary_up_to": light_threshold,
            "light_up_to": moderate_threshold,
            "moderate_up_to": active_threshold,
        },
        "time_hours": {k: round(v / 60, 1) for k, v in buckets.items()},
        "longest_sedentary_streak_min": round(max_streak),
        "activity_breaks_count": activity_breaks,
        "hourly_avg_bpm": {
            f"{h:02d}:00": round(sum(v) / len(v)) for h, v in sorted(hourly.items())
        },
    }


def _training_load_series(
    acts: list[dict], today: date, days: int, ftp: int | None, resting_hr: int | None
) -> list[dict]:
    """Pure computation: per-day load -> CTL/ATL/TSB (PMC) over the window. Shared by
    get_training_load and the backend's per-user equivalent. `today` is the caller's
    local date, not necessarily the server's (see _compute_vo2max in backend/main.py)."""
    start = today - timedelta(days=days - 1)
    daily_load: dict[str, float] = {
        (start + timedelta(days=i)).isoformat(): 0.0 for i in range(days)
    }

    for a in acts:
        type_key = a.get("activityType", {}).get("typeKey", "").lower()
        # "virtual_ride" is how Garmin files Zwift rides; it matches none of the others.
        if not (
            "cycling" in type_key
            or "biking" in type_key
            or "running" in type_key
            or "ride" in type_key
        ):
            continue
        d = a.get("startTimeLocal", "")[:10]
        if d not in daily_load:
            continue
        duration_h = a.get("duration", 0) / 3600
        avg_power = a.get("avgPower")
        avg_hr = _avg_hr_fields(a)["avg_hr_bpm"]
        if avg_power and ftp:
            intensity = avg_power / ftp
            load = duration_h * intensity**2 * 100
        elif avg_hr and resting_hr and avg_hr > resting_hr:
            # HR-based fallback (TRIMP-lite) for activities with no power meter.
            # Scaled so ~1.3x resting HR for an hour lands near 50, roughly matching
            # the power-based formula's scale (threshold effort for an hour = 100).
            intensity = (avg_hr - resting_hr) / resting_hr / 0.3
            load = duration_h * intensity**2 * 50
        else:
            continue
        daily_load[d] += load

    ctl_k = 1 - math.exp(-1 / 42)
    atl_k = 1 - math.exp(-1 / 7)
    ctl = atl = 0.0
    series = []
    for d in sorted(daily_load):
        load = daily_load[d]
        ctl += (load - ctl) * ctl_k
        atl += (load - atl) * atl_k
        series.append(
            {
                "date": d,
                "load": round(load, 1),
                "ctl": round(ctl, 1),
                "atl": round(atl, 1),
                "tsb": round(ctl - atl, 1),
            }
        )
    return series


def _training_load_result(series: list[dict]) -> dict[str, Any]:
    latest = series[-1]
    tsb = latest["tsb"]
    if tsb > 5:
        interpretation = (
            "Fresh — fitness is ahead of fatigue, a good window for a hard effort."
        )
    elif tsb < -10:
        interpretation = "Carrying significant fatigue — consider an easy day or rest."
    elif tsb < -5:
        interpretation = "Slightly fatigued — fine for moderate training, maybe not an all-out effort."
    else:
        interpretation = "Fitness and fatigue are roughly balanced."

    return {
        "ctl_fitness": latest["ctl"],
        "atl_fatigue": latest["atl"],
        "tsb_form": tsb,
        "interpretation": interpretation,
        "daily": series[-14:],
    }


# ── Power curve (mean-max best efforts) ──────────────────────────────────────
#
# Per-ride best efforts need the original FIT file (one download + decode per
# ride), so the work is split: ride_best_efforts() reduces one ride to a few
# numbers that callers cache per (user, activity), and power_curve_report()
# aggregates cached rides over a date range, processing at most a bounded number
# of uncached rides within a time budget (the hosted backend has a 60 s proxy cut
# and 512Mi of RAM; see backend/main.py _compute_power_curve).

POWER_CURVE_DURATIONS = (
    (5, "5s"),
    (60, "1min"),
    (300, "5min"),
    (1200, "20min"),
    (3600, "60min"),
)
# Bump when the per-ride result or the dropout policy changes: older cached
# results are then ignored and recomputed.
POWER_CURVE_CACHE_VERSION = 1
# A ride that fails to download/decode is remembered (a marker row in the same cache)
# and not retried until retry_after: 24 h after the first failure, doubling per
# repeat, capped at a week, in case the failure was transient.
POWER_CURVE_FAIL_RETRY_S = 24 * 3600
POWER_CURVE_FAIL_RETRY_MAX_S = 7 * 24 * 3600
POWER_CURVE_TIME_BUDGET_S = 30.0  # of a 60 s proxy cut, leaving room for the listing
POWER_CURVE_MAX_NEW_RIDES = (
    25  # measured ~0.7 s a ride on a desktop (0.2-0.5 s download,
)
# 0.1-1.3 s decode); the time budget is the real guard, this just caps one request
POWER_CURVE_MAX_RIDES = 400  # newest first; bounds the cache lookup and the loop
POWER_CURVE_MIN_DAYS = 7
POWER_CURVE_MAX_DAYS = 365
POWER_CURVE_INDOOR_CHOICES = ("all", "indoor", "outdoor")
FTP_FROM_20MIN = 0.95
FTP_NOTE_THRESHOLD_PCT = 5
_PC_MAX_BRIDGE_GAP_S = 2  # one skipped sample at 1 Hz; anything longer is a gap
_PC_MAX_VALID_WATTS = 3000  # above this a sample is a sensor glitch, not power
# Memory guards for a single-instance 512Mi host. A FIT decodes to roughly 25x its size
# (measured: an 8 h ride, 0.72 MB, peaks at 18 MB), and a real 8 h ride is about 1 MB,
# so 8 MiB is generous (a 36 h ultra) while bounding the decode to ~200 MB.
_FIT_MAX_BYTES = 8 * 1024 * 1024
# The per-second series has one slot per second from the first to the last record,
# so one stray timestamp could ask for GBs. A ride whose records span more than
# this is rejected (as a failed ride) instead of allocated.
_PC_MAX_SPAN_S = 36 * 3600


def _activity_indoor(a: dict) -> bool:
    """True for indoor rides: Zwift/virtual rides (Garmin typeKey `virtual_ride`) and
    Garmin's own `indoor_cycling`. Reads `activityType` (activity lists) or
    `activityTypeDTO` (the single-activity detail response)."""
    t = a.get("activityType") or a.get("activityTypeDTO") or {}
    type_key = (t.get("typeKey") or "").lower()
    return type_key == "virtual_ride" or type_key.startswith("indoor")


def _is_cycling_type(a: dict) -> bool:
    type_key = ((a.get("activityType") or {}).get("typeKey") or "").lower()
    return any(marker in type_key for marker in _CYCLING_TYPE_MARKERS)


def _power_series(records) -> list[float | None]:
    """FIT record messages -> one power value per second (None = no valid reading).

    Dropout policy: a second with no record (recording paused, device off), a record
    with no power field (sensor dropout) and an impossible value (negative, or above
    _PC_MAX_VALID_WATTS) are all None, never 0. A real 0 W sample (coasting) is a
    valid 0. A ride whose records span more than _PC_MAX_SPAN_S (36 h) raises ValueError
    ("implausible ride span"): a bad timestamp, not a ride. The only gap that is filled is a single skipped sample (two seconds
    between records, both readings valid), which repeats the earlier reading."""
    by_sec: dict[int, float | None] = {}
    for r in records:
        ts = r.get("timestamp")
        if ts is None:
            continue
        if hasattr(ts, "timestamp"):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            sec = int(ts.timestamp())
        else:
            sec = int(ts)
        p = r.get("power")
        ok = (
            isinstance(p, (int, float))
            and not isinstance(p, bool)
            and 0 <= p <= _PC_MAX_VALID_WATTS
        )
        by_sec[sec] = float(p) if ok else None
    if not by_sec:
        return []
    secs = sorted(by_sec)
    first = secs[0]
    if secs[-1] - first > _PC_MAX_SPAN_S:
        # Checked before anything span-sized is allocated.
        raise ValueError(
            f"implausible ride span ({secs[-1] - first} s between first and last record)"
        )
    series: list[float | None] = [None] * (secs[-1] - first + 1)
    for s in secs:
        series[s - first] = by_sec[s]
    for a, b in zip(secs, secs[1:]):
        if (
            b - a == _PC_MAX_BRIDGE_GAP_S
            and by_sec[a] is not None
            and by_sec[b] is not None
        ):
            series[a - first + 1] = by_sec[a]
    return series


def _best_efforts(series: list[float | None]) -> dict[int, tuple[float, int]]:
    """Mean-max: for each duration, the highest average power over any window of
    exactly that many consecutive seconds, as (watts, start offset in s).

    A window containing a missing second (None) is not a valid effort and is
    skipped; missing seconds are never averaged in as zeros, and never dropped
    from the divisor either (which would inflate the average). A duration longer
    than the ride has no entry. One pass per duration over prefix sums: O(n)."""
    n = len(series)
    pref = [0.0] * (n + 1)
    miss = [0] * (n + 1)
    for i, v in enumerate(series):
        if v is None:
            pref[i + 1] = pref[i]
            miss[i + 1] = miss[i] + 1
        else:
            pref[i + 1] = pref[i] + v
            miss[i + 1] = miss[i]
    out: dict[int, tuple[float, int]] = {}
    for d, _label in POWER_CURVE_DURATIONS:
        if d > n:
            continue
        best = -1.0
        at = 0
        for i in range(n - d + 1):
            if miss[i + d] == miss[i]:
                s = pref[i + d] - pref[i]
                if s > best:
                    best = s
                    at = i
        if best >= 0:
            out[d] = (best / d, at)
    return out


def ride_best_efforts(series: list[float | None]) -> dict[str, Any]:
    """One ride's small cacheable result: {"v", "has_power", "seconds", "best"}.

    has_power is False when no second has a valid reading above 0 W (no power meter,
    or a meter that never reported): such a ride is skipped, not treated as 0 W."""
    has_power = any(v for v in series if v is not None)
    best = _best_efforts(series) if has_power else {}
    return {
        "v": POWER_CURVE_CACHE_VERSION,
        "has_power": bool(has_power),
        "seconds": len(series),
        "best": {str(d): {"w": round(w, 1), "at_s": at} for d, (w, at) in best.items()},
    }


def _fit_zip_to_series(zip_bytes: bytes) -> list[float | None]:
    """Original-format activity download (a zip holding one .fit) -> per-second
    power series (see _power_series for the dropout policy). Only the record
    messages are kept; the decoded FIT is released before returning."""
    import io
    import zipfile

    from garmin_fit_sdk import Decoder, Stream

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        info = next((i for i in z.infolist() if i.filename.endswith(".fit")), None)
        if info is None:
            raise ValueError("No .fit file found in download")
        if info.file_size > _FIT_MAX_BYTES:
            raise ValueError("FIT file too large")
        fit_bytes = z.read(info)

    messages, errors = Decoder(Stream.from_bytes_io(io.BytesIO(fit_bytes))).read(
        apply_scale_and_offset=False,
        convert_types_to_strings=False,
        expand_sub_fields=False,
        expand_components=False,
        merge_heart_rates=False,
    )
    del fit_bytes
    records = messages.get("record_mesgs") or []
    if not records and errors:
        raise ValueError(f"FIT decode failed: {errors[0]}")
    series = _power_series(records)
    del messages, records
    return series


def _finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def valid_ride_result(res: Any) -> bool:
    """True when a cached per-ride entry has exactly the shape this module writes: a
    ride_best_efforts() result, or a failure marker. Anything else (a stale
    experiment, a hand-edited or corrupt row) must be treated as a cache miss."""
    if not isinstance(res, dict):
        return False
    if res.get("failed") is True:
        f = res.get("failures")
        return (
            isinstance(f, int)
            and not isinstance(f, bool)
            and f >= 1
            and _finite_num(res.get("retry_after"))
        )
    best = res.get("best")
    if not isinstance(res.get("has_power"), bool) or not isinstance(best, dict):
        return False
    durations = {str(d) for d, _ in POWER_CURVE_DURATIONS}
    for k, e in best.items():
        if k not in durations or not isinstance(e, dict):
            return False
        at = e.get("at_s")
        if not _finite_num(e.get("w")) or e["w"] < 0:
            return False
        if not isinstance(at, int) or isinstance(at, bool) or at < 0:
            return False
    return True


def is_rate_limit_error(e: BaseException) -> bool:
    """Garmin throttling: garminconnect's GarminConnectTooManyRequestsError (matched by
    name so this module needs no garminconnect import), or a 429 in the message."""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if any(
            c.__name__ == "GarminConnectTooManyRequestsError" for c in type(e).__mro__
        ):
            return True
        text = str(e).lower()
        if re.search(r"\b429\b", text) or "too many requests" in text:
            return True
        e = e.__cause__ or e.__context__
    return False


def garmin_ftp_from(g) -> int | None:
    """Garmin's cycling FTP from an authenticated client, or None."""
    try:
        data = g.get_cycling_ftp()
    except Exception:
        return None
    if isinstance(data, list):
        data = data[0] if data else None
    ftp = data.get("functionalThresholdPower") if isinstance(data, dict) else None
    try:
        ftp = int(ftp)
    except (TypeError, ValueError, OverflowError):
        return None
    return ftp if ftp > 0 else None


def latest_weight_kg_from(g, today: date) -> float | None:
    """Most recent weigh-in in the last 30 days, in kg, or None."""
    try:
        data = g.get_weigh_ins(
            (today - timedelta(days=30)).isoformat(), today.isoformat()
        )
        summaries = [
            s
            for s in (data or {}).get("dailyWeightSummaries") or []
            if s.get("summaryDate")
        ]
        if not summaries:
            return None
        grams = (
            max(summaries, key=lambda s: s["summaryDate"])
            .get("latestWeight", {})
            .get("weight")
        )
        kg = round(grams / 1000, 2)
        return kg if math.isfinite(kg) and kg > 0 else None
    except Exception:
        return None


def power_curve_report(
    acts: list[dict],
    *,
    today: date,
    days: int = 90,
    indoor: str = "all",
    download,
    cache_get,
    cache_put,
    weight_kg: float | None = None,
    garmin_ftp: int | None = None,
    time_budget_s: float = POWER_CURVE_TIME_BUDGET_S,
    max_new_rides: int = POWER_CURVE_MAX_NEW_RIDES,
    max_rides: int = POWER_CURVE_MAX_RIDES,
    started: float | None = None,
    clock=time.monotonic,
    wall=time.time,
) -> dict[str, Any]:
    """Best 5 s / 1 min / 5 min / 20 min / 60 min power for the last `days` days,
    against the `days` before that, with the ride each came from, W/kg, and an FTP
    estimate (95% of best 20 min) next to Garmin's.

    `acts` are Garmin activity summaries covering both windows. `download(id)` returns
    the original-format zip; `cache_get(ids) -> {id: result}` and `cache_put(id,
    result)` persist ride_best_efforts() results (cache_get must only return results of
    POWER_CURVE_CACHE_VERSION). At most `max_new_rides` uncached rides are downloaded,
    one at a time and newest first, and no new ride starts after `time_budget_s`
    (measured from `started`); the rest are reported as pending_rides so the caller can
    ask again. Rides without power are skipped and counted, never averaged as 0 W.

    A failed download or decode is counted in rides.failed and negative-cached (a marker
    from cache_put, see POWER_CURVE_FAIL_RETRY_S): until its retry_after (`wall` clock,
    epoch seconds) the ride is skipped without a download and does not use up
    `max_new_rides`. A rate-limit error from Garmin (is_rate_limit_error) stops
    downloading for this call, is not cached as a failure, and sets rate_limited. Cache
    entries of an unexpected shape are treated as misses."""
    if indoor not in POWER_CURVE_INDOOR_CHOICES:
        raise ValueError(
            f"indoor must be one of {', '.join(POWER_CURVE_INDOOR_CHOICES)}"
        )
    days = max(POWER_CURVE_MIN_DAYS, min(int(days), POWER_CURVE_MAX_DAYS))
    t0 = started if started is not None else clock()
    cur_start = today - timedelta(days=days - 1)
    prev_start = cur_start - timedelta(days=days)

    rides: list[tuple[date, dict, bool]] = []
    for a in _dedup(acts, prefer_power=True):
        if not _is_cycling_type(a) or a.get("activityId") is None:
            continue
        try:
            rd = date.fromisoformat(_start_str(a)[:10])
        except ValueError:
            continue
        if not prev_start <= rd <= today:
            continue
        is_indoor = _activity_indoor(a)
        if (indoor == "indoor" and not is_indoor) or (
            indoor == "outdoor" and is_indoor
        ):
            continue
        rides.append((rd, a, is_indoor))
    rides.sort(key=lambda t: (t[0], _start_str(t[1])), reverse=True)
    truncated = len(rides) > max_rides
    rides = rides[:max_rides]

    counts = {"without_power": 0, "excluded": 0, "failed": 0}
    todo: list[tuple[date, dict, bool]] = []
    for item in rides:
        a = item[1]
        if a.get("excludeFromPowerCurveReports"):
            counts["excluded"] += (
                1  # the rider excluded it from Garmin's own power curve
            )
        elif not _has_power(a):
            counts["without_power"] += 1  # Garmin's summary reports no power at all
        else:
            todo.append(item)

    ids = [str(a["activityId"]) for _, a, _ in todo]
    cached = cache_get(ids) if ids else {}
    usable: list[tuple[date, dict, bool, dict]] = []
    fetched = pending = 0
    rate_limited = False
    failed_skipped = 0
    for (rd, a, is_indoor), aid in zip(todo, ids):
        res = cached.get(aid)
        if res is not None and not valid_ride_result(res):
            res = None
        prior_failures = 0
        if res is not None and res.get("failed"):
            if wall() < res["retry_after"]:
                counts["failed"] += 1  # known bad: no download, no allowance used
                failed_skipped += 1
                continue
            prior_failures = res["failures"]
            res = None
        if res is None:
            if (
                rate_limited
                or fetched >= max_new_rides
                or clock() - t0 >= time_budget_s
            ):
                pending += 1
                continue
            fetched += 1
            try:
                res = ride_best_efforts(_fit_zip_to_series(download(aid)))
            except Exception as e:
                if is_rate_limit_error(e):
                    logger.warning("power curve: Garmin rate limit at ride %s", aid)
                    rate_limited = True
                    pending += (
                        1  # not the ride's fault: nothing cached, try again later
                    )
                    continue
                logger.warning("power curve: ride %s failed", aid, exc_info=True)
                counts["failed"] += 1
                n = prior_failures + 1
                delay = min(
                    POWER_CURVE_FAIL_RETRY_S * 2 ** (n - 1),
                    POWER_CURVE_FAIL_RETRY_MAX_S,
                )
                try:
                    cache_put(
                        aid,
                        {
                            "v": POWER_CURVE_CACHE_VERSION,
                            "failed": True,
                            "failures": n,
                            "retry_after": wall() + delay,
                        },
                    )
                except Exception:
                    logger.warning(
                        "power curve: could not cache failure of %s", aid, exc_info=True
                    )
                continue
            try:
                cache_put(aid, res)
            except Exception:
                logger.warning(
                    "power curve: could not cache ride %s", aid, exc_info=True
                )
        if not res.get("has_power"):
            counts["without_power"] += 1
            continue
        usable.append((rd, a, is_indoor, res))

    def per_kg(w: int) -> float | None:
        return round(w / weight_kg, 2) if weight_kg else None

    def best_of(window: list[tuple[date, dict, bool, dict]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for d, label in POWER_CURVE_DURATIONS:
            top = None
            for rd, a, is_indoor, res in window:  # newest first: ties keep the newest
                e = res["best"].get(str(d))
                if e and (top is None or e["w"] > top[0]["w"]):
                    top = (e, rd, a, is_indoor)
            if top:
                e, rd, a, is_indoor = top
                watts = int(round(e["w"]))
                out[label] = {
                    "watts": watts,
                    "w_per_kg": per_kg(watts),
                    "activity_id": str(a["activityId"]),
                    "date": rd.isoformat(),
                    "name": (a.get("activityName") or "")[:100],
                    "indoor": is_indoor,
                    "start_offset_s": e["at_s"],
                }
        return out

    current = best_of([u for u in usable if u[0] >= cur_start])
    previous = best_of([u for u in usable if u[0] < cur_start])

    change: dict[str, Any] = {}
    for _d, label in POWER_CURVE_DURATIONS:
        c, p = current.get(label), previous.get(label)
        change[label] = (
            {
                "watts": c["watts"] - p["watts"],
                "pct": round((c["watts"] - p["watts"]) / p["watts"] * 100, 1),
            }
            if c and p and p["watts"]
            else None
        )

    ftp: dict[str, Any] = {
        "estimate_w": None,
        "estimate_w_per_kg": None,
        "basis": None,
        "garmin_ftp_w": garmin_ftp,
        "garmin_ftp_w_per_kg": per_kg(garmin_ftp) if garmin_ftp else None,
        "difference_pct": None,
        "note": None,
    }
    b20 = current.get("20min")
    if b20:
        est = round(b20["watts"] * FTP_FROM_20MIN)
        ftp["estimate_w"] = est
        ftp["estimate_w_per_kg"] = per_kg(est)
        ftp["basis"] = f"{int(FTP_FROM_20MIN * 100)}% of best 20 min ({b20['watts']} W)"
        if garmin_ftp:
            ftp["difference_pct"] = round((est - garmin_ftp) / garmin_ftp * 100, 1)
            if abs(est - garmin_ftp) * 100 > FTP_NOTE_THRESHOLD_PCT * garmin_ftp:
                pct = abs(ftp["difference_pct"])
                if est < garmin_ftp:
                    ftp["note"] = (
                        f"The estimate ({est} W) is {pct}% below Garmin's FTP ({garmin_ftp} W): "
                        "Garmin's value may be too high, or there was no maximal 20 min effort "
                        "in this window."
                    )
                else:
                    ftp["note"] = (
                        f"The estimate ({est} W) is {pct}% above Garmin's FTP ({garmin_ftp} W): "
                        "Garmin's value may be out of date."
                    )

    notes = [
        "Efforts spanning a recording gap or power dropout are not counted, and rides "
        "without power are skipped, never treated as 0 W."
    ]
    if pending:
        notes.append(
            f"{pending} ride(s) are not analysed yet (they are processed a few at a time): "
            "ask again for a more complete result."
        )
    if rate_limited:
        notes.append(
            "Garmin is rate limiting requests, so downloading stopped early: "
            "wait a few minutes and ask again."
        )
    if counts["failed"]:
        notes.append(
            f"{counts['failed']} ride(s) could not be downloaded or decoded and were left "
            f"out ({failed_skipped} of them failed earlier and are not retried yet)."
        )
    if truncated:
        notes.append(f"Only the newest {max_rides} rides in the range were considered.")

    return {
        "window": {
            "days": days,
            "current": {"start": cur_start.isoformat(), "end": today.isoformat()},
            "previous": {
                "start": prev_start.isoformat(),
                "end": (cur_start - timedelta(days=1)).isoformat(),
            },
        },
        "indoor_filter": indoor,
        "weight_kg": weight_kg,
        "current": current,
        "previous": previous,
        "change": change,
        "ftp": ftp,
        "rides": {
            "considered": len(rides),
            "analysed": len(usable),
            "without_power": counts["without_power"],
            "excluded": counts["excluded"],
            "failed": counts["failed"],
            "truncated": truncated,
        },
        "pending_rides": pending,
        "complete": pending == 0,
        "rate_limited": rate_limited,
        "notes": notes,
    }


def courses_from(g, limit: int = 20) -> list[dict[str, Any]]:
    """Saved Garmin Connect courses from an already-authenticated session."""
    limit = max(1, min(limit, 100))
    raw = g.connectapi("/course-service/course", params={"start": 0, "limit": limit})
    if not isinstance(raw, list):
        raw = raw.get("courseList") or [] if isinstance(raw, dict) else []
    return [
        {
            "course_id": c.get("courseId"),
            "name": (c.get("courseName") or "")[:100],
            "type": c.get("activityType", {}).get("typeKey")
            if isinstance(c.get("activityType"), dict)
            else c.get("activityType"),
            "distance_km": round(c.get("distanceInMeters", 0) / 1000, 2)
            if c.get("distanceInMeters")
            else None,
            "elevation_gain_m": c.get("elevationGainInMeters"),
            "created": (c.get("createdDateFormatted") or "")[:10],
        }
        for c in raw
    ]
