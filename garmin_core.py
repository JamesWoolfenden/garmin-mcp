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


HR_FALLBACK_MAX_HR = 190  # assumed max HR for the no-power load estimate
HR_FALLBACK_THRESHOLD = 0.85  # share of heart-rate reserve ~ FTP effort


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
            # HR-based fallback for activities with no power meter: the share of
            # heart-rate reserve used (an assumed max HR; the old formula divided by
            # resting HR, so a normal 131 bpm ride at 51 rest scored ~1,400 an hour),
            # scaled so the HR at threshold (HR_FALLBACK_THRESHOLD of reserve) for an
            # hour is 100, the same scale as the power-based formula above.
            reserve = (avg_hr - resting_hr) / max(HR_FALLBACK_MAX_HR - resting_hr, 1)
            intensity = min(reserve / HR_FALLBACK_THRESHOLD, 1.2)
            load = duration_h * intensity**2 * 100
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


# â”€â”€ Periodised plan toward a target event â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
#
# Deterministic, generic advice (no LLM): blocks are laid out backwards from the
# A event, so every phase boundary is a function of "weeks to the event" (k, the
# event's own Monday-to-Sunday week is k=0). That keeps phases and recovery weeks
# stable from one call to the next while the weekly targets re-base on what the
# rider actually did. Units match _training_load_series (load per day summed over
# the week; ~45 per endurance hour at 0.65 x FTP, 100 for an hour at threshold).
#
# These replace the crude week thresholds in backend goal_context (base >= 19,
# build >= 7, peak >= 3 weeks to go, which gave a 21-week plan only 3 base weeks and
# leaves goal_context's one-line label as is for its existing callers).

PLAN_TAPER_FACTORS = (0.50, 0.60)  # k=0 (event week) and k=1: -50% then -40% volume
PLAN_TAPER_WEEKS = len(PLAN_TAPER_FACTORS)
PLAN_PEAK_WEEKS = 4
PLAN_BUILD_WEEKS = 10  # everything earlier than this is base
PLAN_RECOVERY_EVERY = 4  # a recovery week when k % 4 == 3 (never inside the taper)
PLAN_RECOVERY_FACTOR = 0.70  # about -30% load
PLAN_RAMP_PCT = 0.08  # max week-on-week rise in load between non-recovery weeks
PLAN_SHORT_RAMP_PCT = 0.05
PLAN_SHORT_HORIZON_WEEKS = (
    6  # fewer weeks than this: no base, gentler ramp, no recovery
)
PLAN_PEAK_MULTIPLE = 2.0  # peak weekly volume never above 2x the baseline ...
PLAN_ABS_MAX_HOURS = 16.0  # ... nor above this, whatever the baseline
PLAN_MAX_WEEKS = 52  # a longer horizon starts the plan 52 weeks out
PLAN_LONG_RIDE_SHARE = 0.35
PLAN_LONG_RIDE_MIN_H = 0.75
PLAN_LONG_RIDE_MAX_H = 7.0
PLAN_B2B_BUILD_WEEKS = 4  # back-to-back long days: last N build weeks ...
PLAN_B2B_BUILD_DAYS = 2  # ... as 2 days,
PLAN_B2B_PEAK_DAYS = 3  # and every non-recovery peak week as 3 days
PLAN_B2B_SHARE = 0.75  # the block holds at most this share of the week's hours
PLAN_B2B_MIN_WEEK_H = 4.0
# Multi-day events (a supported tour). Assumptions, not measurements: a loaded touring
# pace and extra time for climbing, used only to size the tour's daily hours.
PLAN_TOUR_SPEED_KMH = 20.0
PLAN_TOUR_CLIMB_H_PER_1000M = 0.5  # extra hours per 1000 m climbed
PLAN_TOUR_MAX_DAILY_H = 9.0  # a sane ceiling on the target hours per tour day
PLAN_TOUR_MAX_DAYS = 60
PLAN_B2B_TOUR_MAX_DAYS = 5  # the biggest training block never exceeds this many days
PLAN_TOUR_READY_RATIO = 0.8  # block day hours / tour day hours to count as ready
PLAN_BASELINE_WEEKS = 4
PLAN_MIN_ACTIVE_BASELINE_WEEKS = 2
PLAN_DEFAULT_BASELINE_HOURS = 3.0  # conservative start when there is no history
PLAN_MIN_BASELINE_HOURS = 2.0
PLAN_DEFAULT_LOAD_PER_HOUR = 45.0
PLAN_LOAD_PER_HOUR_RANGE = (25.0, 80.0)
PLAN_B_EVENT_FACTORS = {
    "B": (0.85, 0.65),
    "C": (1.0, 0.85),
}  # (week before, event week)
PLAN_ON_TRACK_LOW = 0.85  # actual/target load in [0.85, 1.15] is on track
PLAN_ON_TRACK_HIGH = 1.15
PLAN_MISSED_BELOW = 0.60
PLAN_MISSED_WEEKS = 2  # this many recent weeks all under 60% of target flags adjust
PLAN_TSB_BACK_OFF = -25.0
PLAN_EVAL_WEEKS = 3  # completed weeks compared with the plan
PLAN_HISTORY_DAYS = 100  # activity window the backend/local tool fetches
PLAN_MAX_EVENTS = 10

PLAN_ASSUMPTIONS = [
    "Generic advice from a fixed formula, not coaching: it does not know your health, "
    "work, injuries or how you respond to training. Adjust it to your life.",
    "Load units are estimates from each ride's average power against your FTP (or "
    "average heart rate against resting HR when there is no power), not exact TSS. "
    "Indoor sessions before power data existed are HR-based estimates, so earlier "
    "weeks can read low or high.",
    "Weekly hours are your cycling and running time. Hours and load targets scale "
    "from your own recent weeks; the plan never asks for more than about "
    f"{PLAN_RAMP_PCT:.0%} more load a week, and never above "
    f"{PLAN_PEAK_MULTIPLE:g}x your recent volume or {PLAN_ABS_MAX_HOURS:g} h a week.",
    "Every 4th week is a recovery week and the last 2 weeks taper volume (keep some "
    "short, sharp efforts). Rest-day and recovery guidance is general, not medical "
    "advice: take extra rest if you are ill, injured or unusually tired.",
    "Back-to-back long days build tolerance for a multi-day event. Tour days are "
    "probably longer than any training day here, so they are a floor, not a rehearsal.",
    "Climbing progress counts outdoor climbing only; Zwift and other indoor "
    "(virtual) elevation never counts toward an event climbing goal.",
]


def _week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def plan_phase(k: int) -> str:
    """Block for a week k weeks before the event week (k=0 is the event's week)."""
    if k < PLAN_TAPER_WEEKS:
        return "taper"
    if k < PLAN_TAPER_WEEKS + PLAN_PEAK_WEEKS:
        return "peak"
    if k < PLAN_TAPER_WEEKS + PLAN_PEAK_WEEKS + PLAN_BUILD_WEEKS:
        return "build"
    return "base"


_PLAN_PHASE_NOTES = {
    "base": "Aerobic volume and consistency: mostly easy endurance, one steady longer ride.",
    "build": "Raise volume and add sustained efforts and climbing; the long ride grows.",
    "peak": "Event-specific long days and back-to-back riding; rehearse fuelling.",
    "taper": "Cut volume, keep a few short sharp efforts, sleep and fuel to full.",
}


def _is_load_activity(a: dict) -> bool:
    type_key = ((a.get("activityType") or {}).get("typeKey") or "").lower()
    return any(m in type_key for m in ("cycling", "biking", "running", "ride"))


def _week_actuals(
    week_start: date, acts: list[dict], daily_load: dict[str, float]
) -> dict[str, Any]:
    """One Monday-to-Sunday week of what the rider actually did: hours and load (the
    same activities and units as _training_load_series) and outdoor climbing."""
    days = {(week_start + timedelta(days=i)).isoformat() for i in range(7)}
    in_week = [a for a in acts if _start_str(a)[:10] in days]
    load_acts = [a for a in in_week if _is_load_activity(a)]
    hours = sum(_seconds(a.get("duration")) for a in load_acts) / 3600
    load = sum(daily_load.get(d, 0.0) for d in days)
    return {
        "week_start": week_start.isoformat(),
        "hours": round(hours, 2),
        "load": round(load, 1),
        "outdoor_climbing_m": _weekly_ride_summary(week_start, in_week)[
            "elevation_outdoor_m"
        ],
        "longest_ride_hours": round(
            max((_seconds(a.get("duration")) for a in load_acts), default=0.0) / 3600,
            2,
        ),
        "active": bool(load_acts),
        # indoor rides with no power: their load is an HR-based estimate
        "hr_only_indoor_rides": sum(
            1 for a in load_acts if _activity_indoor(a) and not a.get("avgPower")
        ),
    }


def plan_baseline(weeks: list[dict]) -> dict[str, Any]:
    """Baseline weekly volume from the last complete weeks (oldest first), from real
    data where there is enough of it, otherwise conservative defaults (and says so)."""
    weeks = weeks[-PLAN_BASELINE_WEEKS:]
    n = len(weeks)
    active = sum(1 for w in weeks if w.get("active"))
    notes: list[str] = []
    hours = sum(w.get("hours", 0.0) for w in weeks) / n if n else 0.0
    load = sum(w.get("load", 0.0) for w in weeks) / n if n else 0.0
    if active < PLAN_MIN_ACTIVE_BASELINE_WEEKS or hours <= 0:
        source = "default"
        hours = PLAN_DEFAULT_BASELINE_HOURS
        load_per_hour = PLAN_DEFAULT_LOAD_PER_HOUR
        notes.append(
            f"Little recent data ({active} of the last {max(n, PLAN_BASELINE_WEEKS)} "
            f"weeks had rides): starting from a conservative default of "
            f"{PLAN_DEFAULT_BASELINE_HOURS:g} h a week."
        )
    else:
        source = "actual"
        if hours < PLAN_MIN_BASELINE_HOURS:
            notes.append(
                f"Recent volume ({hours:.1f} h a week) is below the "
                f"{PLAN_MIN_BASELINE_HOURS:g} h floor, so the plan starts from the floor."
            )
            hours = PLAN_MIN_BASELINE_HOURS
        load_per_hour = (
            load / (sum(w.get("hours", 0.0) for w in weeks) / n) if load else 0
        )
        lo, hi = PLAN_LOAD_PER_HOUR_RANGE
        if load_per_hour <= 0:
            load_per_hour = PLAN_DEFAULT_LOAD_PER_HOUR
            notes.append("No load could be estimated: using a typical load per hour.")
        elif not lo <= load_per_hour <= hi:
            load_per_hour = min(max(load_per_hour, lo), hi)
            notes.append(
                "Your load per hour was outside a typical range, so it was clamped "
                f"to {load_per_hour:.0f}."
            )
    hr_only = sum(w.get("hr_only_indoor_rides", 0) for w in weeks)
    if hr_only:
        notes.append(
            f"{hr_only} indoor ride(s) in the baseline have no power data; their "
            "load is an HR-based estimate."
        )
    return {
        "source": source,
        "weeks_used": n,
        "active_weeks": active,
        "hours_per_week": round(hours, 1),
        "load_per_week": round(hours * load_per_hour),
        "load_per_hour": round(load_per_hour, 1),
        "long_ride_hours": round(
            max((w.get("longest_ride_hours", 0.0) for w in weeks), default=0.0)
            if source == "actual"
            else 0.0,
            1,
        ),
        "notes": notes,
    }


def _normalise_baseline(baseline: dict | None) -> dict[str, Any]:
    b = dict(baseline or {})
    if b.get("hours_per_week") and b.get("load_per_hour"):
        return b
    return plan_baseline([])


def _event_span(event: dict) -> tuple[int, float | None, float | None]:
    """(duration_days 1..PLAN_TOUR_MAX_DAYS, distance_km, climbing_m) from an event
    dict; anything invalid counts as 1 day / not given."""

    def num(key: str, lo: float) -> float | None:
        v = event.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v) if v == v and v >= lo and v != float("inf") else None

    raw = event.get("duration_days")
    days = 1
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw == raw:
        if raw != float("inf"):
            days = int(min(max(raw, 1), PLAN_TOUR_MAX_DAYS))
    return days, num("distance_km", 1.0), num("climbing_m", 0.0)


def _tour_load(
    days: int, dist: float | None, climb: float | None, base: dict
) -> dict[str, Any]:
    """Daily load of a multi-day event: from the event's distance and climbing at an
    assumed touring speed, else from the rider's own recent long rides."""
    capped = False
    if dist:
        total_h = dist / PLAN_TOUR_SPEED_KMH + (climb or 0.0) / 1000 * (
            PLAN_TOUR_CLIMB_H_PER_1000M
        )
        daily_h = total_h / days
        source = "event"
    else:
        long_h = base.get("long_ride_hours") or min(
            PLAN_LONG_RIDE_MAX_H, base["hours_per_week"] * PLAN_LONG_RIDE_SHARE
        )
        daily_h = float(long_h)
        source = "baseline"
    if daily_h > PLAN_TOUR_MAX_DAILY_H:
        daily_h = PLAN_TOUR_MAX_DAILY_H
        capped = True
    return {
        "days": days,
        "daily_hours": round(daily_h, 1),
        "daily_km": round(dist / days, 1) if dist else None,
        "daily_climbing_m": round(climb / days) if dist and climb else None,
        "source": source,
        "capped": capped,
    }


def _pick_a_event(events: list[dict], today: date):
    """The A event to plan toward: the soonest upcoming one, else the soonest overall
    (so a past A event is reported as passed). None without any A event."""
    a_events = []
    for e in events:
        if str(e.get("priority", "")).upper() != "A":
            continue
        try:
            a_events.append((date.fromisoformat(e["date"]), e))
        except (KeyError, TypeError, ValueError):
            continue
    if not a_events:
        return None
    a_events.sort(key=lambda x: x[0])
    future = [x for x in a_events if x[0] >= today]
    return future[0] if future else a_events[-1]


def build_training_plan(
    today: date,
    events: list[dict],
    baseline: dict | None,
    adjust: dict | None = None,
) -> dict[str, Any]:
    """Pure plan generator. `events` are dicts with name, date (YYYY-MM-DD) and
    priority A/B/C; `baseline` comes from plan_baseline; `adjust` may carry
    recover_first_week (True) when form says to back off. Deterministic."""
    picked = _pick_a_event(events or [], today)
    out: dict[str, Any] = {
        "as_of": today.isoformat(),
        "assumptions": list(PLAN_ASSUMPTIONS),
        "weeks": [],
        "back_to_back_weeks": [],
        "events_in_plan": [],
        "notes": [],
    }
    if picked is None:
        out.update(
            status="no_event",
            event=None,
            message="No A (main) target event is set, so there is no plan. Add one "
            "with its date (for example POST /events) and ask again.",
        )
        return out
    event_date, event = picked
    out["event"] = {
        "name": event.get("name"),
        "date": event_date.isoformat(),
        "priority": "A",
    }
    ev_days, ev_dist, ev_climb = _event_span(event)
    out["event"]["duration_days"] = ev_days
    if ev_days >= 2:
        out["event"]["distance_km"] = ev_dist
        out["event"]["climbing_m"] = ev_climb
    if event_date < today:
        out.update(
            status="event_passed",
            message=f"The A event '{event.get('name')}' was on {event_date.isoformat()}"
            ", which has passed, so there is no plan. Add a new A event to plan again.",
        )
        return out

    base = _normalise_baseline(baseline)
    out["baseline"] = base
    event_monday = _week_monday(event_date)
    k_now = (event_monday - _week_monday(today)).days // 7
    k_start = min(k_now, PLAN_MAX_WEEKS - 1)
    n_weeks = k_start + 1
    short = k_now + 1 < PLAN_SHORT_HORIZON_WEEKS
    ramp = PLAN_SHORT_RAMP_PCT if short else PLAN_RAMP_PCT
    cap = max(
        base["hours_per_week"],
        min(base["hours_per_week"] * PLAN_PEAK_MULTIPLE, PLAN_ABS_MAX_HOURS),
    )
    lph = base["load_per_hour"]
    tour_load = _tour_load(ev_days, ev_dist, ev_climb, base) if ev_days >= 2 else None
    block_target = min(ev_days, PLAN_B2B_TOUR_MAX_DAYS)

    # B/C events that fall inside the plan before the A event
    inside: dict[int, list[tuple[str, str]]] = {}
    for e in events or []:
        pr = str(e.get("priority", "")).upper()
        if pr not in PLAN_B_EVENT_FACTORS:
            continue
        try:
            d = date.fromisoformat(e["date"])
        except (KeyError, TypeError, ValueError):
            continue
        k = (event_monday - _week_monday(d)).days // 7
        if d < today or d >= event_date or k < 1 or k > k_start:
            out["notes"].append(
                f"{pr} event '{e.get('name')}' ({e.get('date')}) is outside the "
                "plan window and was left out."
            )
            continue
        inside.setdefault(k, []).append((pr, str(e.get("name"))))
        out["events_in_plan"].append(
            {
                "name": e.get("name"),
                "date": d.isoformat(),
                "priority": pr,
                "week_start": (event_monday - timedelta(weeks=k)).isoformat(),
                "weeks_to_event": k,
            }
        )

    level = base["hours_per_week"]
    peak_level = level
    first = True
    for k in range(k_start, -1, -1):
        phase = plan_phase(k)
        recovery = (
            not short
            and phase != "taper"
            and k % PLAN_RECOVERY_EVERY == PLAN_RECOVERY_EVERY - 1
        )
        if phase == "taper":
            hours = peak_level * PLAN_TAPER_FACTORS[k]
        else:
            if not first:
                level = min(level * (1 + ramp), cap)
            peak_level = max(peak_level, level)
            hours = level * PLAN_RECOVERY_FACTOR if recovery else level
        note = _PLAN_PHASE_NOTES[phase]
        if first and adjust and adjust.get("recover_first_week") and phase != "taper":
            hours = min(hours, level * PLAN_RECOVERY_FACTOR)
            recovery = True
            note = "Recovery: form is low, so this week is cut by about 30%."
        elif recovery:
            note = "Recovery week: about 30% less load, keep it easy."
        names = []
        # B/C: the week before gets a mini-taper, the event week a race-week cut
        for kk, idx in ((k, 1), (k - 1, 0)):
            for pr, name in inside.get(kk, []):
                factor = PLAN_B_EVENT_FACTORS[pr][idx]
                if factor < 1.0:
                    if not recovery and phase != "taper":  # already lighter
                        hours *= factor
                    names.append(
                        f"{pr}: {name}" if idx == 1 else f"before {pr}: {name}"
                    )
        if names:
            note += " Event adjustment: " + "; ".join(names) + "."
        first = False
        week_start = event_monday - timedelta(weeks=k)
        long_h = min(
            PLAN_LONG_RIDE_MAX_H,
            max(PLAN_LONG_RIDE_MIN_H, hours * PLAN_LONG_RIDE_SHARE),
            hours * 0.5,
        )
        b2b = None
        has_event = bool(inside.get(k))
        if not recovery and not has_event and hours >= PLAN_B2B_MIN_WEEK_H:
            days = 0
            if phase == "peak":
                days = PLAN_B2B_PEAK_DAYS
                if tour_load:  # the block grows through the peak toward the tour
                    step = PLAN_TAPER_WEEKS + PLAN_PEAK_WEEKS - 1 - k
                    days = max(
                        PLAN_B2B_BUILD_DAYS,
                        min(block_target, PLAN_B2B_PEAK_DAYS + step),
                    )
            elif phase == "build" and k < (
                PLAN_TAPER_WEEKS + PLAN_PEAK_WEEKS + PLAN_B2B_BUILD_WEEKS
            ):
                days = PLAN_B2B_BUILD_DAYS
            if days:
                per_day = min(long_h, hours * PLAN_B2B_SHARE / days)
                if tour_load and phase == "peak":
                    per_day = min(
                        tour_load["daily_hours"], hours * PLAN_B2B_SHARE / days
                    )
                b2b = {"days": days, "hours_per_day": round(per_day, 1)}
        hours = max(0.0, hours)
        week = {
            "week_start": week_start.isoformat(),
            "week_end": (week_start + timedelta(days=6)).isoformat(),
            "weeks_to_event": k,
            "phase": phase,
            "recovery": recovery,
            "target_hours": round(hours, 1),
            "target_load": round(hours * lph),
            "long_ride_hours": round(long_h, 1),
            "back_to_back": b2b,
            "events": names,
            "note": note,
        }
        out["weeks"].append(week)
        if b2b:
            out["back_to_back_weeks"].append({"week_start": week["week_start"], **b2b})

    if k_now > k_start:
        out["notes"].append(
            f"The event is {k_now} weeks away; the plan starts "
            f"{out['weeks'][0]['week_start']} ({n_weeks} weeks out). Until then keep "
            "riding consistently at your usual volume."
        )
    if short:
        out["notes"].append(
            f"Short horizon ({k_now + 1} weeks to the event week): no base block, a "
            "gentler ramp and no recovery week. Expect a modest plan."
        )
    out["notes"].extend(base["notes"])
    if tour_load:
        _add_tour(out, tour_load, event_date, ev_days)
    peak_week = max(
        out["weeks"], key=lambda w: (w["target_load"], -w["weeks_to_event"])
    )
    out["status"] = "ok"
    out["weeks_to_event"] = (event_date - today).days // 7
    out["summary"] = {
        "weeks": n_weeks,
        "phase_weeks": {
            p: sum(1 for w in out["weeks"] if w["phase"] == p)
            for p in ("base", "build", "peak", "taper")
        },
        "peak_week_start": peak_week["week_start"],
        "peak_week_hours": peak_week["target_hours"],
        "peak_week_load": peak_week["target_load"],
        "peak_vs_baseline": round(
            peak_week["target_hours"] / base["hours_per_week"], 2
        ),
    }
    out["message"] = (
        f"{n_weeks}-week plan toward '{out['event']['name']}' on "
        f"{event_date.isoformat()}: peaks at {peak_week['target_hours']} h "
        f"(load {peak_week['target_load']}) from a {base['hours_per_week']} h baseline."
    )
    return out


def _add_tour(
    out: dict[str, Any], tour: dict[str, Any], start: date, days: int
) -> None:
    """tour, readiness and event_block for a multi-day event, plus the notes. The
    2x-baseline cap is never raised to close a gap: the gap is reported instead."""
    out["tour"] = tour
    out["event_block"] = {
        "start": start.isoformat(),
        "end": (start + timedelta(days=days - 1)).isoformat(),
        "days": days,
    }
    out["assumptions"].append(
        f"Tour days are sized at about {PLAN_TOUR_SPEED_KMH:g} km/h plus "
        f"{PLAN_TOUR_CLIMB_H_PER_1000M:g} h per 1000 m climbed (capped at "
        f"{PLAN_TOUR_MAX_DAILY_H:g} h a day); a rough guide, not a measurement."
    )
    blocks = [w["back_to_back"] for w in out["weeks"] if w["back_to_back"]]
    best = max(blocks, key=lambda b: (b["days"], b["hours_per_day"]), default=None)
    block_h = best["hours_per_day"] if best else 0.0
    block_d = best["days"] if best else 0
    need = tour["daily_hours"]
    ratio = round(block_h / need, 2) if need else 0.0
    reaches = bool(best) and ratio >= PLAN_TOUR_READY_RATIO
    if reaches:
        note = (
            f"The plan's biggest block is {block_d} days of {block_h:g} h; the tour "
            f"needs about {need:g} h a day for {days} days, so the plan reaches the "
            "daily load, though the tour is longer than any block."
        )
    elif best:
        note = (
            f"The plan's biggest block is {block_d} days of {block_h:g} h; the tour "
            f"needs about {need:g} h a day for {days} days, so expect to arrive short "
            "of tour fitness unless you can start from a higher baseline. The "
            f"{PLAN_PEAK_MULTIPLE:g}x-baseline cap is not raised to close the gap."
        )
    else:
        note = (
            "The plan has no back-to-back block (too few weeks to build one); the "
            f"tour needs about {need:g} h a day for {days} days, so expect to arrive "
            "short of tour fitness."
        )
    out["readiness"] = {
        "block_days": block_d,
        "block_hours_per_day": block_h,
        "tour_daily_hours": need,
        "ratio": ratio,
        "reaches_target": reaches,
        "note": note,
    }
    out["notes"].insert(0, note)
    if tour["capped"]:
        out["notes"].append(
            f"The tour's daily hours were capped at {PLAN_TOUR_MAX_DAILY_H:g} h."
        )


def plan_week_status(
    actual_load: float, target_load: float
) -> tuple[str, float | None]:
    """(status, actual/target) for a finished week by load: on_track, behind, ahead."""
    if target_load <= 0:
        return "on_track", None
    ratio = actual_load / target_load
    if ratio < PLAN_ON_TRACK_LOW:
        return "behind", round(ratio, 2)
    if ratio > PLAN_ON_TRACK_HIGH:
        return "ahead", round(ratio, 2)
    return "on_track", round(ratio, 2)


def training_plan_report(
    today: date,
    events: list[dict],
    acts: list[dict],
    ftp: int | None,
    resting_hr: int | None,
) -> dict[str, Any]:
    """Plan, plus plan versus actual, from already-fetched activities covering
    PLAN_HISTORY_DAYS. Pure and deterministic. The plan is re-based on the rider's
    actual recent weeks on every call; each finished week is compared with what the
    plan said for it when it started (rebuilt from the baseline of the 4 weeks
    before it), so nothing has to be stored."""
    acts = [a for a in acts if isinstance(a, dict)]
    series = _training_load_series(acts, today, PLAN_HISTORY_DAYS, ftp, resting_hr)
    daily = {s["date"]: s["load"] for s in series}
    tsb = series[-1]["tsb"]
    this_monday = _week_monday(today)
    n_back = PLAN_EVAL_WEEKS + PLAN_BASELINE_WEEKS
    actual = [
        _week_actuals(this_monday - timedelta(weeks=i), acts, daily)
        for i in range(n_back, -1, -1)
    ]  # oldest first; last item is the current (partial) week
    complete = actual[:-1]
    current = actual[-1]

    def baseline_before(idx: int, weeks: int = PLAN_BASELINE_WEEKS):
        return plan_baseline(actual[max(0, idx - weeks) : idx])

    # finished weeks against the plan as it stood when each began
    recent = []
    for idx in range(len(actual) - 1 - PLAN_EVAL_WEEKS, len(actual) - 1):
        ws = date.fromisoformat(actual[idx]["week_start"])
        base_w = baseline_before(idx)
        old = build_training_plan(ws, events, base_w)
        if old["status"] != "ok" or old["weeks"][0]["week_start"] != ws.isoformat():
            continue
        t = old["weeks"][0]
        status, ratio = plan_week_status(actual[idx]["load"], t["target_load"])
        recent.append(
            {
                "week_start": ws.isoformat(),
                "phase": t["phase"],
                "target_hours": t["target_hours"],
                "target_load": t["target_load"],
                "actual_hours": actual[idx]["hours"],
                "actual_load": actual[idx]["load"],
                "outdoor_climbing_m": actual[idx]["outdoor_climbing_m"],
                "ratio": ratio,
                "status": status,
                "baseline_source": base_w["source"],
            }
        )

    reasons: list[str] = []
    actions: list[str] = []
    adjust: dict[str, Any] = {}
    baseline = baseline_before(len(actual) - 1)
    measured = [r for r in recent if r["baseline_source"] == "actual"]
    last_n = measured[-PLAN_MISSED_WEEKS:]
    if len(last_n) == PLAN_MISSED_WEEKS and all(
        r["ratio"] is not None and r["ratio"] < PLAN_MISSED_BELOW for r in last_n
    ):
        reasons.append(
            f"The last {PLAN_MISSED_WEEKS} weeks were under {PLAN_MISSED_BELOW:.0%} "
            "of the plan."
        )
        actions.append(
            "Re-based the plan on your last "
            f"{PLAN_MISSED_WEEKS} weeks of actual riding; missed load is not made up."
        )
        baseline = baseline_before(len(actual) - 1, PLAN_MISSED_WEEKS)
    if tsb < PLAN_TSB_BACK_OFF:
        reasons.append(
            f"Form (TSB) is {tsb}, below {PLAN_TSB_BACK_OFF:g}: you are carrying a lot "
            "of fatigue."
        )
        actions.append("This week is cut to a recovery week (about 30% less load).")
        adjust["recover_first_week"] = True
    plan = build_training_plan(today, events, baseline, adjust or None)

    out = dict(plan)
    out["progress"] = {
        "form_tsb": tsb,
        "recent_weeks": recent,
        "current_week": None,
        "adjust": bool(reasons),
        "adjust_reasons": reasons,
        "adjust_actions": actions,
        "outdoor_climbing_m_last_weeks": sum(
            w["outdoor_climbing_m"] for w in complete[-8:]
        ),
        "climbing_note": "Outdoor climbing only; Zwift/indoor elevation never counts "
        "toward the event climbing goal.",
    }
    if (
        plan["status"] == "ok"
        and plan["weeks"][0]["week_start"] == this_monday.isoformat()
    ):
        t = plan["weeks"][0]
        days_elapsed = today.weekday()  # full days before today
        expected = t["target_load"] * days_elapsed / 7
        so_far = current["load"]
        if expected < 0.1 * t["target_load"]:
            status = "on_track"  # too early in the week to call
        else:
            status, _ = plan_week_status(so_far, expected)
        out["progress"]["current_week"] = {
            "week_start": t["week_start"],
            "phase": t["phase"],
            "target_hours": t["target_hours"],
            "target_load": t["target_load"],
            "actual_hours_so_far": current["hours"],
            "actual_load_so_far": current["load"],
            "outdoor_climbing_m_so_far": current["outdoor_climbing_m"],
            "load_remaining": max(0, round(t["target_load"] - so_far)),
            "days_left": 6 - days_elapsed,
            "status": status,
            "status_basis": "load so far against the share of the week elapsed "
            "(days before today)",
        }
    if reasons:
        out["message"] += " Adjusted: " + " ".join(reasons)
    return out


def compact_training_plan(
    report: dict[str, Any], max_weeks: int = 30
) -> dict[str, Any]:
    """The plan report trimmed to a few KB for a model: weeks as short dicts."""
    weeks = report.get("weeks") or []
    out = {k: v for k, v in report.items() if k not in ("weeks", "assumptions")}
    out["weeks"] = [
        {
            "w": w["week_start"],
            "k": w["weeks_to_event"],
            "phase": w["phase"] + (" (recovery)" if w["recovery"] else ""),
            "h": w["target_hours"],
            "load": w["target_load"],
            "long_h": w["long_ride_hours"],
            **(
                {
                    "b2b": f"{w['back_to_back']['days']}x{w['back_to_back']['hours_per_day']}h"
                }
                if w["back_to_back"]
                else {}
            ),
        }
        for w in weeks[:max_weeks]
    ]
    if len(weeks) > max_weeks:
        out["weeks_truncated"] = len(weeks) - max_weeks
    if "baseline" in out:
        out["baseline"] = {k: v for k, v in out["baseline"].items() if k != "notes"}
    out["notes"] = (report.get("notes") or [])[:6]
    out["assumptions"] = list(report.get("assumptions") or [])
    return out
