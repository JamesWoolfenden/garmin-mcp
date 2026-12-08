"""
Garmin Connect MCP server.
Exposes Garmin health and activity data as tools Claude can call.
Run `garmin-setup` once to authenticate and save session tokens.
"""

import os
import stat
import threading
import time
from datetime import date, datetime, timedelta
from getpass import getpass
from pathlib import Path
from typing import Any

from garminconnect import Garmin
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from garmin_core import (  # noqa: F401  (re-exported: tests and tools use these)
    POWER_CURVE_CACHE_VERSION,
    POWER_CURVE_INDOOR_CHOICES,
    POWER_CURVE_MAX_DAYS,
    POWER_CURVE_MIN_DAYS,
    PLAN_HISTORY_DAYS,
    TYPE_PREF,
    _activity_indoor,
    _analyse_heart_rates,
    _avg_hr_fields,
    _clothing_advice,
    _dedup,
    _parse_fit_zip,
    _training_load_result,
    _training_load_series,
    _weather_code_desc,
    _weekly_ride_summary,
    _wind_dir,
    compact_training_plan,
    courses_from,
    garmin_ftp_from,
    get_weather as _get_weather,
    latest_weight_kg_from,
    power_curve_report,
    training_plan_report,
)

# Resolve and normalise the token directory (expanduser handles ~, resolve normalises)
_raw_token_dir = os.environ.get("GARMIN_TOKEN_DIR", str(Path.home() / ".garmin_tokens"))
TOKEN_DIR = str(Path(_raw_token_dir).expanduser().resolve())

mcp = MCPServer("Garmin")

# the tool is the same function object, so `garmin_mcp.get_weather` stays callable
get_weather = mcp.tool()(_get_weather)

_client: Garmin | None = None
# mcp 2.x runs sync tools on worker threads, so concurrent first calls would
# each build and log in their own client without this.
_client_lock = threading.Lock()


def client() -> Garmin:
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            token_path = Path(TOKEN_DIR)
            if not token_path.exists() or not any(token_path.iterdir()):
                raise ToolError(
                    "No Garmin tokens found. Run `garmin-setup` to authenticate first."
                )
            try:
                g = Garmin()
                g.login(TOKEN_DIR)
            except Exception as e:
                # _client stays None so the next call retries after a
                # transient failure
                raise ToolError(
                    "Failed to connect to Garmin Connect. "
                    "Try running `garmin-setup` again to refresh your tokens."
                ) from e
            _client = g  # published only once login has succeeded
        return _client


@mcp.tool()
def get_today_stats() -> dict[str, Any]:
    """Return today's step count, distance, calories, active time, and resting heart rate."""
    today = date.today().isoformat()
    c = client()
    stats = c.get_stats(today)
    hr = c.get_heart_rates(today)
    bb = c.get_body_battery(today)

    battery = {}
    if bb:
        battery = {"charged": bb[0].get("charged"), "drained": bb[0].get("drained")}
    current_bb = stats.get("bodyBatteryMostRecentValue")
    if current_bb is not None:
        battery["current"] = current_bb

    return {
        "date": today,
        "steps": stats.get("totalSteps"),
        "step_goal": stats.get("dailyStepGoal"),
        "distance_km": round(stats.get("totalDistanceMeters", 0) / 1000, 2),
        "total_kcal": stats.get("totalKilocalories"),
        "active_kcal": stats.get("activeKilocalories"),
        "active_minutes": stats.get("activeSeconds", 0) // 60,
        "resting_hr_bpm": hr.get("restingHeartRate"),
        "body_battery": battery,
    }


@mcp.tool()
def get_activity_weather(activity_id: str) -> dict[str, Any]:
    """Get weather conditions recorded by Garmin during a specific activity.

    Args:
        activity_id: Garmin activity ID (from get_recent_activities).
    """
    raw = client().get_activity_weather(activity_id)
    if not raw:
        return {"error": "No weather data for this activity"}
    return {
        "temp_c": raw.get("temperature"),
        "feels_like_c": raw.get("apparentTemperature"),
        "humidity_pct": raw.get("relativeHumidity"),
        "wind_speed_kph": raw.get("windSpeed"),
        "wind_direction": _wind_dir(raw.get("windDirection")),
        "condition": raw.get("weatherTypePrimary"),
        "precipitation_pct": raw.get("precipitationProbability"),
    }


@mcp.tool()
def get_recent_activities(limit: int = 10) -> list[dict[str, Any]]:
    """Return the most recent cycling/running activities, de-duplicated.

    Args:
        limit: Number of activities to return (default 10, max 50).
    """
    limit = max(1, min(limit, 50))
    raw = client().get_activities(0, limit * 2)
    activities = _dedup(raw)[:limit]
    return [
        {
            "activity_id": a.get("activityId"),
            "date": a.get("startTimeLocal", "")[:10],
            "name": (a.get("activityName") or "")[:100],
            "type": a.get("activityType", {}).get("typeKey"),
            "indoor": _activity_indoor(a),
            "distance_km": round(a.get("distance", 0) / 1000, 2),
            "duration_min": int(a.get("duration", 0) // 60),
            **_avg_hr_fields(a),
            "avg_power_w": a.get("avgPower"),
            "elevation_gain_m": a.get("elevationGain"),
            "calories": a.get("calories"),
        }
        for a in activities
    ]


@mcp.tool()
def compare_dual_recordings(date: str | None = None) -> dict[str, Any]:
    """Compare HR and power metrics between two recordings of the same ride on different devices.

    Useful when the same ride is recorded on both a head unit (with chest-strap HRM)
    and a watch (with optical HR), to assess how closely the optical sensor tracks the
    chest strap. Returns side-by-side metrics and a difference summary.

    Args:
        date: Date to compare (YYYY-MM-DD, default today).
    """
    target = date or datetime.today().strftime("%Y-%m-%d")
    c = client()

    raw = c.get_activities(0, 50)
    day_acts = [a for a in raw if a.get("startTimeLocal", "")[:10] == target]

    if len(day_acts) < 2:
        return {
            "error": f"Fewer than 2 activities on {target} — no dual recording to compare"
        }

    def _slot(a: dict) -> int:
        ts = a.get("startTimeLocal", "")
        try:
            return (int(ts[11:13]) * 60 + int(ts[14:16])) // 10
        except (ValueError, IndexError):
            return -1

    from collections import defaultdict

    slots: dict[int, list] = defaultdict(list)
    for a in day_acts:
        slots[_slot(a)].append(a)

    pair = next((acts[:2] for acts in slots.values() if len(acts) >= 2), None)
    if not pair:
        return {
            "error": f"No overlapping recordings on {target} — activities start more than 10 minutes apart"
        }

    def _metrics(a: dict) -> dict:
        aid = str(a.get("activityId"))
        detail = c.get_activity(aid)
        summary = detail.get("summaryDTO", {})
        hr_zones = c.get_activity_hr_in_timezones(aid)
        return {
            "activity_id": aid,
            "name": (a.get("activityName") or "")[:100],
            "type": a.get("activityType", {}).get("typeKey"),
            "indoor": _activity_indoor(a),
            "distance_km": round(a.get("distance", 0) / 1000, 2),
            "duration_min": int(a.get("duration", 0) // 60),
            "avg_hr_bpm": summary.get("averageHR"),
            "max_hr_bpm": summary.get("maxHR"),
            "avg_power_w": summary.get("averagePower") or summary.get("avgPower"),
            "avg_cadence_rpm": summary.get("averageBikeCadence")
            or summary.get("averageBikingCadenceInRevPerMinute"),
            "hr_zones_minutes": {
                f"zone_{z.get('zoneNumber')}": int(z.get("secsInZone", 0) // 60)
                for z in (hr_zones or [])
            },
        }

    ma, mb = _metrics(pair[0]), _metrics(pair[1])

    def _diff(key: str) -> float | None:
        va, vb = ma.get(key), mb.get(key)
        return round(va - vb, 1) if va is not None and vb is not None else None

    return {
        "date": target,
        "recording_a": ma,
        "recording_b": mb,
        "differences_a_minus_b": {
            "avg_hr_bpm": _diff("avg_hr_bpm"),
            "max_hr_bpm": _diff("max_hr_bpm"),
            "avg_power_w": _diff("avg_power_w"),
            "distance_km": _diff("distance_km"),
        },
        "interpretation": (
            "Positive difference means recording_a reads higher. "
            "avg_hr_bpm difference indicates optical vs chest-strap HR divergence. "
            "Expect optical HR to lag and smooth peaks — large differences suggest optical sensor struggled."
        ),
    }


@mcp.tool()
def get_courses(limit: int = 20) -> list[dict[str, Any]]:
    """Return saved courses from Garmin Connect.

    Args:
        limit: Number of courses to return (default 20, max 100).
    """
    return courses_from(client(), limit)


@mcp.tool()
def get_activity_detail(activity_id: str) -> dict[str, Any]:
    """Return detailed metrics for a specific activity including HR zones, power zones, and bike fit indicators.

    Bike fit interpretation guide (flag concerns when pattern is consistent across rides):
    - left_right_balance: >5% asymmetry sustained = saddle position, cleat, or leg length issue.
      3-5% is borderline; <3% is normal.
    - power_phase (start/end degrees, 0=top dead centre, 180=bottom):
      Normal effective zone is roughly 330-170 deg. A short arc (<160 deg) means dead spots.
      Left/right arc length difference >15 deg suggests asymmetric hip/knee mechanics.
    - platform_center_offset_mm: how far from pedal centre the foot sits. Consistent offset
      one side suggests cleat lateral position or stack height adjustment needed.
    - seated_vs_standing: high standing_pct (>15%) at moderate power can indicate saddle
      too low or too far forward, causing loss of power when seated.
    - avg_cadence_rpm: <75 rpm self-selected = saddle likely too low; >95 with low power
      = saddle possibly too high or too far back.

    Args:
        activity_id: The Garmin activity ID (from get_recent_activities).
    """
    try:
        _id = int(activity_id)
        if _id <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ToolError(f"activity_id must be a positive integer, got: {activity_id!r}")

    c = client()
    detail = c.get_activity(activity_id)
    summary = detail.get("summaryDTO", {})
    hr_zones = c.get_activity_hr_in_timezones(activity_id)
    power_zones = c.get_activity_power_in_timezones(activity_id)

    return {
        "activity_id": activity_id,
        "indoor": _activity_indoor(detail),
        **_avg_hr_fields(summary),
        "max_hr_bpm": summary.get("maxHR"),
        "avg_power_w": summary.get("averagePower") or summary.get("avgPower"),
        "max_power_w": summary.get("maxPower"),
        "normalized_power_w": summary.get("normalizedPower")
        or summary.get("normPower"),
        "avg_cadence_rpm": summary.get("averageBikeCadence")
        or summary.get("averageBikingCadenceInRevPerMinute")
        or summary.get("averageRunningCadenceInStepsPerMinute"),
        "elevation_gain_m": summary.get("elevationGain"),
        "calories": summary.get("calories"),
        "seated_vs_standing": {
            "avg_seated_power_w": summary.get("averageSeatedPower"),
            "avg_standing_power_w": summary.get("averageStandingPower"),
            "seated_time_s": round(summary["seatedTime"])
            if summary.get("seatedTime")
            else None,
            "standing_time_s": round(summary["standingTime"])
            if summary.get("standingTime")
            else None,
            "standing_pct": round(
                summary["standingTime"]
                / (summary["seatedTime"] + summary["standingTime"])
                * 100,
                1,
            )
            if summary.get("seatedTime") and summary.get("standingTime")
            else None,
        }
        if summary.get("averageSeatedPower")
        else None,
        "aerobic_training_effect": summary.get("aerobicTrainingEffect"),
        "anaerobic_training_effect": summary.get("anaerobicTrainingEffect"),
        "left_right_balance": {
            "left_pct": summary.get("leftBalance"),
            "right_pct": summary.get("rightBalance"),
        }
        if summary.get("leftBalance")
        else None,
        "power_phase_left": {
            "start_deg": summary.get("leftPowerPhaseStart"),
            "end_deg": summary.get("leftPowerPhaseEnd"),
            "peak_start_deg": summary.get("leftPowerPhasePeakStart"),
            "peak_end_deg": summary.get("leftPowerPhasePeakEnd"),
            "platform_center_offset_mm": summary.get("leftPlatformCenterOffset"),
        }
        if summary.get("leftPowerPhaseStart")
        else None,
        "power_phase_right": {
            "start_deg": summary.get("rightPowerPhaseStart"),
            "end_deg": summary.get("rightPowerPhaseEnd"),
            "peak_start_deg": summary.get("rightPowerPhasePeakStart"),
            "peak_end_deg": summary.get("rightPowerPhasePeakEnd"),
            "platform_center_offset_mm": summary.get("rightPlatformCenterOffset"),
        }
        if summary.get("rightPowerPhaseStart")
        else None,
        "hr_zones_minutes": {
            f"zone_{z.get('zoneNumber')}": int(z.get("secsInZone", 0) // 60)
            for z in (hr_zones or [])
        },
        "power_zones_minutes": {
            f"zone_{z.get('zoneNumber')}": int(z.get("secsInZone", 0) // 60)
            for z in (power_zones or [])
        },
    }


def _fit_avg(vals: list) -> float | None:
    clean = [v for v in vals if v is not None]
    return round(sum(clean) / len(clean), 1) if clean else None


def _fit_arc(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start) % 360, 1)


def _collect_fit_rides(acts: list[dict], c) -> list[dict]:
    per_ride = []
    for act in acts:
        aid = str(act.get("activityId"))
        s = c.get_activity(aid).get("summaryDTO", {})

        left_bal = s.get("leftBalance")
        right_bal = s.get("rightBalance")
        cadence = s.get("averageBikeCadence") or s.get(
            "averageBikingCadenceInRevPerMinute"
        )
        left_arc = _fit_arc(s.get("leftPowerPhaseStart"), s.get("leftPowerPhaseEnd"))
        right_arc = _fit_arc(s.get("rightPowerPhaseStart"), s.get("rightPowerPhaseEnd"))
        left_pco = s.get("leftPlatformCenterOffset")
        right_pco = s.get("rightPlatformCenterOffset")

        standing_pct = None
        if s.get("seatedTime") and s.get("standingTime"):
            total = s["seatedTime"] + s["standingTime"]
            standing_pct = round(s["standingTime"] / total * 100, 1)

        per_ride.append(
            {
                "activity_id": aid,
                "date": act.get("startTimeLocal", "")[:10],
                "name": (act.get("activityName") or "")[:60],
                "indoor": _activity_indoor(act),
                "avg_cadence_rpm": cadence,
                "avg_power_w": s.get("averagePower") or s.get("avgPower"),
                "lr_balance": {
                    "left_pct": left_bal,
                    "right_pct": right_bal,
                    "asymmetry_pct": round(abs(left_bal - right_bal), 1),
                }
                if left_bal and right_bal
                else None,
                "power_phase_arc_deg": {
                    "left": left_arc,
                    "right": right_arc,
                    "difference": round(abs(left_arc - right_arc), 1)
                    if left_arc and right_arc
                    else None,
                }
                if left_arc or right_arc
                else None,
                "platform_center_offset_mm": {
                    "left": left_pco,
                    "right": right_pco,
                }
                if left_pco or right_pco
                else None,
                "standing_pct": standing_pct,
            }
        )
    return per_ride


def _aggregate_fit(per_ride: list[dict]) -> dict[str, Any]:
    avg_cadence = _fit_avg([r["avg_cadence_rpm"] for r in per_ride])
    avg_power = _fit_avg([r["avg_power_w"] for r in per_ride])

    lr_rides = [r["lr_balance"] for r in per_ride if r.get("lr_balance")]
    avg_asymmetry = _fit_avg([r["asymmetry_pct"] for r in lr_rides])
    avg_left_pct = _fit_avg([r["left_pct"] for r in lr_rides])

    arc_rides = [
        r["power_phase_arc_deg"] for r in per_ride if r.get("power_phase_arc_deg")
    ]
    avg_left_arc = _fit_avg([r["left"] for r in arc_rides])
    avg_right_arc = _fit_avg([r["right"] for r in arc_rides])
    avg_arc_diff = _fit_avg(
        [r["difference"] for r in arc_rides if r.get("difference") is not None]
    )

    pco_rides = [
        r["platform_center_offset_mm"]
        for r in per_ride
        if r.get("platform_center_offset_mm")
    ]
    avg_left_pco = _fit_avg([r["left"] for r in pco_rides])
    avg_right_pco = _fit_avg([r["right"] for r in pco_rides])
    pco_diff = (
        round(abs(avg_left_pco - avg_right_pco), 1)
        if avg_left_pco and avg_right_pco
        else None
    )

    avg_standing = _fit_avg(
        [r["standing_pct"] for r in per_ride if r.get("standing_pct") is not None]
    )

    signals: list[dict[str, Any]] = []

    if avg_cadence is not None:
        if avg_cadence < 75:
            signals.append(
                {
                    "signal": "cadence_low",
                    "severity": "high" if avg_cadence < 70 else "moderate",
                    "avg_value": avg_cadence,
                    "threshold": 75,
                    "interpretation": "Self-selected cadence below 75 rpm — saddle is likely too low.",
                    "suggestion": "Raise saddle 3–5 mm and retest cadence on a steady-state ride.",
                }
            )
        elif avg_cadence > 95 and avg_power is not None and avg_power < 200:
            signals.append(
                {
                    "signal": "cadence_high",
                    "severity": "low",
                    "avg_value": avg_cadence,
                    "threshold": 95,
                    "interpretation": "High cadence at moderate power may indicate saddle too high or too far back.",
                    "suggestion": "Check saddle height and fore-aft position.",
                }
            )

    if avg_asymmetry is not None:
        if avg_asymmetry > 5:
            signals.append(
                {
                    "signal": "lr_imbalance_severe",
                    "severity": "high",
                    "avg_value": avg_asymmetry,
                    "avg_left_pct": avg_left_pct,
                    "threshold": 5,
                    "interpretation": "Left/right power asymmetry >5% sustained — indicates a fit issue.",
                    "suggestion": "Check saddle lateral position, cleat alignment, and leg length difference.",
                }
            )
        elif avg_asymmetry > 3:
            signals.append(
                {
                    "signal": "lr_imbalance_moderate",
                    "severity": "moderate",
                    "avg_value": avg_asymmetry,
                    "avg_left_pct": avg_left_pct,
                    "threshold": 3,
                    "interpretation": "Left/right asymmetry 3–5% is borderline — monitor across more rides.",
                    "suggestion": "Check cleat position on the weaker side. Reassess after any equipment changes.",
                }
            )

    for side, avg_arc in (("left", avg_left_arc), ("right", avg_right_arc)):
        if avg_arc is not None and avg_arc < 160:
            signals.append(
                {
                    "signal": f"power_phase_dead_spot_{side}",
                    "severity": "moderate",
                    "avg_value": avg_arc,
                    "threshold": 160,
                    "interpretation": f"Short {side} power phase arc — dead spot in pedal stroke, power not applied through full rotation.",
                    "suggestion": "Check saddle height and fore-aft; add single-leg drill work.",
                }
            )

    if avg_arc_diff is not None and avg_arc_diff > 15:
        signals.append(
            {
                "signal": "power_phase_asymmetric",
                "severity": "moderate",
                "avg_value": avg_arc_diff,
                "threshold": 15,
                "interpretation": "Left/right power phase arc differs by >15° — asymmetric hip/knee mechanics.",
                "suggestion": "Assess hip mobility and cleat/saddle position on the shorter-arc side.",
            }
        )

    if pco_diff is not None and pco_diff > 3:
        signals.append(
            {
                "signal": "platform_offset_asymmetric",
                "severity": "low",
                "avg_value": pco_diff,
                "avg_left_mm": avg_left_pco,
                "avg_right_mm": avg_right_pco,
                "threshold": 3,
                "interpretation": "Platform centre offset differs >3 mm between sides.",
                "suggestion": "Adjust cleat lateral position on the offset side.",
            }
        )

    if avg_standing is not None and avg_standing > 15:
        signals.append(
            {
                "signal": "high_standing_pct",
                "severity": "moderate",
                "avg_value": avg_standing,
                "threshold": 15,
                "interpretation": "Standing >15% at moderate power may indicate saddle too low or too far forward.",
                "suggestion": "Check saddle height and fore-aft position.",
            }
        )

    return {
        "rides_analysed": len(per_ride),
        "aggregated": {
            "avg_cadence_rpm": avg_cadence,
            "avg_lr_asymmetry_pct": avg_asymmetry,
            "avg_left_pct": avg_left_pct,
            "avg_power_phase_arc_deg": {
                "left": avg_left_arc,
                "right": avg_right_arc,
                "difference": avg_arc_diff,
            }
            if avg_left_arc or avg_right_arc
            else None,
            "avg_platform_center_offset_mm": {
                "left": avg_left_pco,
                "right": avg_right_pco,
                "difference": pco_diff,
            }
            if avg_left_pco or avg_right_pco
            else None,
            "avg_standing_pct": avg_standing,
        },
        "signals": signals,
    }


def _compare_fit(before: dict, after: dict) -> list[dict[str, Any]]:
    changes = []
    ba = before.get("aggregated", {})
    aa = after.get("aggregated", {})

    def _change(metric: str, b_val, a_val, lower_is_better: bool = True) -> None:
        if b_val is None or a_val is None:
            return
        delta = round(a_val - b_val, 1)
        if lower_is_better:
            direction = (
                "improved"
                if delta < -0.5
                else ("worsened" if delta > 0.5 else "unchanged")
            )
        else:
            direction = (
                "improved"
                if delta > 0.5
                else ("worsened" if delta < -0.5 else "unchanged")
            )
        changes.append(
            {
                "metric": metric,
                "before": b_val,
                "after": a_val,
                "delta": delta,
                "direction": direction,
            }
        )

    bc, ac = ba.get("avg_cadence_rpm"), aa.get("avg_cadence_rpm")
    if bc and ac:

        def _cad_dist(v: float) -> float:
            return 0.0 if 75 <= v <= 90 else (75 - v if v < 75 else v - 90)

        delta = round(ac - bc, 1)
        direction = (
            "improved"
            if _cad_dist(ac) < _cad_dist(bc)
            else ("worsened" if _cad_dist(ac) > _cad_dist(bc) else "unchanged")
        )
        changes.append(
            {
                "metric": "avg_cadence_rpm",
                "before": bc,
                "after": ac,
                "delta": delta,
                "direction": direction,
            }
        )

    _change(
        "avg_lr_asymmetry_pct",
        ba.get("avg_lr_asymmetry_pct"),
        aa.get("avg_lr_asymmetry_pct"),
    )
    _change(
        "power_phase_arc_difference_deg",
        (ba.get("avg_power_phase_arc_deg") or {}).get("difference"),
        (aa.get("avg_power_phase_arc_deg") or {}).get("difference"),
    )
    _change(
        "platform_offset_difference_mm",
        (ba.get("avg_platform_center_offset_mm") or {}).get("difference"),
        (aa.get("avg_platform_center_offset_mm") or {}).get("difference"),
    )
    return changes


@mcp.tool()
def get_bike_fit_analysis(rides: int = 5, since: str | None = None) -> dict[str, Any]:
    """Aggregate bike fit metrics across recent rides and surface actionable fit signals.

    Fetches the last N cycling activities, extracts fit indicators from each, and returns
    averaged metrics and flagged signals. One call replaces manually interpreting multiple
    get_activity_detail results.

    When `since` is provided, splits rides into before/after that date and returns a
    side-by-side comparison with a `changes` list showing what improved or worsened.
    Use this to measure the effect of a saddle adjustment, cleat change, or shim.

    Signals and what triggers them:
    - cadence_low: avg cadence <75 rpm → saddle likely too low
    - cadence_high: avg cadence >95 rpm at moderate power → saddle possibly too high or too far back
    - lr_imbalance_severe: avg L/R asymmetry >5% → consistent fit issue (saddle, cleat, leg length)
    - lr_imbalance_moderate: avg L/R asymmetry 3–5% → borderline, monitor across more rides
    - power_phase_dead_spot_left/right: avg arc <160° → dead spot in pedal stroke
    - power_phase_asymmetric: left/right arc differs >15° → asymmetric hip/knee mechanics
    - platform_offset_asymmetric: left/right platform centre offset differs >3 mm → cleat lateral position
    - high_standing_pct: avg standing >15% at moderate power → saddle too low or too far forward

    Args:
        rides: Number of recent cycling rides to analyse per group (default 5, max 10).
        since: Optional ISO date (YYYY-MM-DD). When set, compares rides before vs from that
               date to measure the impact of a fit change.
    """
    rides = max(1, min(rides, 10))
    c = client()

    raw = c.get_activities(0, max(rides * 6, 30))
    all_cycling = [
        a
        for a in _dedup(raw)
        if "cycling" in (a.get("activityType", {}).get("typeKey") or "").lower()
        or "biking" in (a.get("activityType", {}).get("typeKey") or "").lower()
    ]

    if not all_cycling:
        return {"error": "No recent cycling activities found"}

    if since is None:
        per_ride = _collect_fit_rides(all_cycling[:rides], c)
        result = _aggregate_fit(per_ride)
        result["per_ride"] = per_ride
        return result

    after_acts = [a for a in all_cycling if a.get("startTimeLocal", "")[:10] >= since][
        :rides
    ]
    before_acts = [a for a in all_cycling if a.get("startTimeLocal", "")[:10] < since][
        :rides
    ]

    before_rides = _collect_fit_rides(before_acts, c) if before_acts else []
    after_rides = _collect_fit_rides(after_acts, c) if after_acts else []
    before_agg = _aggregate_fit(before_rides) if before_rides else None
    after_agg = _aggregate_fit(after_rides) if after_rides else None

    all_per_ride = sorted(
        [dict(r, period="before") for r in before_rides]
        + [dict(r, period="after") for r in after_rides],
        key=lambda r: r["date"],
        reverse=True,
    )

    return {
        "since": since,
        "before": before_agg,
        "after": after_agg,
        "changes": _compare_fit(before_agg, after_agg)
        if before_agg and after_agg
        else [],
        "per_ride": all_per_ride,
    }


@mcp.tool()
def get_ride_fatigue_analysis(activity_id: str) -> dict[str, Any]:
    """Analyse how bike position and performance degrade across a ride using per-lap FIT data.

    Downloads the raw FIT file and examines per-lap trends in platform centre offset (PCO),
    cadence, power, and HR to identify fatigue-related position breakdown. Compares the
    first and last thirds of the ride.

    Signals:
    - pco_drift_left/right: PCO shifts >3 mm first-to-last third → position breaking down under fatigue
    - cadence_drop: cadence falls >5 rpm first-to-last third
    - power_fade_severe: power drops >20% first-to-last third (more than typical aerobic fade)

    Args:
        activity_id: Garmin activity ID (from get_recent_activities).
    """
    try:
        _id = int(activity_id)
        if _id <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ToolError(f"activity_id must be a positive integer, got: {activity_id!r}")

    zip_bytes = client().download_activity(
        activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
    )
    fit = _parse_fit_zip(zip_bytes)
    laps = fit.get("laps", [])

    if len(laps) < 3:
        return {
            "activity_id": activity_id,
            "laps_total": len(laps),
            "error": f"Only {len(laps)} lap(s) recorded — need at least 3 for fatigue analysis",
            "per_lap": laps,
        }

    n = len(laps)
    third = max(1, n // 3)
    early = laps[:third]
    late = laps[n - third :]

    def _lap_avg(lap_list: list, key: str) -> float | None:
        vals = [lap.get(key) for lap in lap_list if lap.get(key) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    def _delta(a, b) -> float | None:
        return round(a - b, 1) if a is not None and b is not None else None

    early_power = _lap_avg(early, "avg_power_w")
    late_power = _lap_avg(late, "avg_power_w")
    early_cadence = _lap_avg(early, "avg_cadence_rpm")
    late_cadence = _lap_avg(late, "avg_cadence_rpm")
    early_hr = _lap_avg(early, "avg_hr_bpm")
    late_hr = _lap_avg(late, "avg_hr_bpm")
    early_left_pco = _lap_avg(early, "avg_left_pco_mm")
    late_left_pco = _lap_avg(late, "avg_left_pco_mm")
    early_right_pco = _lap_avg(early, "avg_right_pco_mm")
    late_right_pco = _lap_avg(late, "avg_right_pco_mm")

    signals: list[dict[str, Any]] = []

    for side, e_pco, l_pco in (
        ("left", early_left_pco, late_left_pco),
        ("right", early_right_pco, late_right_pco),
    ):
        if e_pco is not None and l_pco is not None:
            drift = round(abs(l_pco - e_pco), 1)
            if drift > 3:
                signals.append(
                    {
                        "signal": f"pco_drift_{side}",
                        "severity": "high" if drift > 6 else "moderate",
                        "early_avg_mm": e_pco,
                        "late_avg_mm": l_pco,
                        "drift_mm": drift,
                        "interpretation": f"{side.capitalize()} platform centre offset drifted {drift} mm — position breaking down under fatigue.",
                        "suggestion": "Build core and on-bike endurance. Check saddle stability and cleat security.",
                    }
                )

    if early_cadence is not None and late_cadence is not None:
        drop = round(early_cadence - late_cadence, 1)
        if drop > 5:
            signals.append(
                {
                    "signal": "cadence_drop",
                    "severity": "high" if drop > 10 else "moderate",
                    "early_avg_rpm": early_cadence,
                    "late_avg_rpm": late_cadence,
                    "drop_rpm": drop,
                    "interpretation": f"Cadence dropped {drop} rpm from early to late laps.",
                    "suggestion": "Cadence maintenance drills. May indicate saddle too low, amplifying fatigue effect.",
                }
            )

    if early_power and late_power and early_power > 0:
        fade_pct = round((early_power - late_power) / early_power * 100, 1)
        if fade_pct > 20:
            signals.append(
                {
                    "signal": "power_fade_severe",
                    "severity": "high" if fade_pct > 35 else "moderate",
                    "early_avg_w": early_power,
                    "late_avg_w": late_power,
                    "fade_pct": fade_pct,
                    "interpretation": f"Power dropped {fade_pct}% from early to late laps — more than typical aerobic fade.",
                    "suggestion": "Review pacing strategy. If position is also breaking down, fit may be contributing to early fatigue.",
                }
            )

    return {
        "activity_id": activity_id,
        "laps_total": n,
        "summary": {
            "early_laps": f"1–{third}",
            "late_laps": f"{n - third + 1}–{n}",
            "early_vs_late": {
                "power_w": {
                    "early": early_power,
                    "late": late_power,
                    "delta": _delta(late_power, early_power),
                },
                "cadence_rpm": {
                    "early": early_cadence,
                    "late": late_cadence,
                    "delta": _delta(late_cadence, early_cadence),
                },
                "hr_bpm": {
                    "early": early_hr,
                    "late": late_hr,
                    "delta": _delta(late_hr, early_hr),
                },
                "left_pco_mm": {
                    "early": early_left_pco,
                    "late": late_left_pco,
                    "delta": _delta(late_left_pco, early_left_pco),
                },
                "right_pco_mm": {
                    "early": early_right_pco,
                    "late": late_right_pco,
                    "delta": _delta(late_right_pco, early_right_pco),
                },
            },
        },
        "signals": signals,
        "per_lap": laps,
    }


@mcp.tool()
def get_activity_fit(activity_id: str) -> dict[str, Any]:
    """Download the raw FIT file for an activity and return metrics not available via the API.

    Extracts: Training Stress Score (TSS), Intensity Factor (IF), total work (kJ),
    device-configured threshold power (FTP), and a per-lap breakdown with power,
    normalised power, HR, cadence, platform centre offset, and temperature.

    TSS and IF require FTP to be configured on the device. PCO per lap shows whether
    position degrades with fatigue — useful for bike fit analysis across a ride.

    Args:
        activity_id: Garmin activity ID (from get_recent_activities).
    """
    try:
        _id = int(activity_id)
        if _id <= 0:
            raise ValueError
    except (ValueError, TypeError):
        raise ToolError(f"activity_id must be a positive integer, got: {activity_id!r}")

    zip_bytes = client().download_activity(
        activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
    )
    try:
        return _parse_fit_zip(zip_bytes)
    except ValueError as e:  # ToolError so the message reaches the client
        raise ToolError(str(e)) from e


@mcp.tool()
def get_sedentary_analysis(offset_days: int = 0) -> dict[str, Any]:
    """Analyse how sedentary a day was based on heart rate patterns.

    Classifies the day into sedentary, light, moderate, and active time using
    resting HR as the baseline. Also reports longest sedentary streak and an
    hourly average HR breakdown.

    Args:
        offset_days: 0 = today, 1 = yesterday, etc. (max 30).
    """
    offset_days = max(0, min(offset_days, 30))
    d = (date.today() - timedelta(days=offset_days)).isoformat()
    return _analyse_heart_rates(client().get_heart_rates(d), d)


@mcp.tool()
def get_sleep(offset_days: int = 0) -> dict[str, Any]:
    """Return sleep data for a given night.

    Args:
        offset_days: 0 = last night, 1 = night before, etc. (max 365).
    """
    offset_days = max(0, min(offset_days, 365))
    d = (date.today() - timedelta(days=offset_days)).isoformat()
    sleep = client().get_sleep_data(d)
    daily = sleep.get("dailySleepDTO", {})
    return {
        "date": d,
        "sleep_score": daily.get("sleepScores", {}).get("overall", {}).get("value"),
        "total_sleep_h": round(daily.get("sleepTimeSeconds", 0) / 3600, 1),
        "deep_min": daily.get("deepSleepSeconds", 0) // 60,
        "rem_min": daily.get("remSleepSeconds", 0) // 60,
        "light_min": daily.get("lightSleepSeconds", 0) // 60,
        "awake_min": daily.get("awakeSleepSeconds", 0) // 60,
        "avg_spo2_pct": daily.get("averageSpO2Value"),
        "avg_resting_hr_bpm": daily.get("averageRestingHeartRate"),
        "avg_stress": daily.get("averageStressLevel"),
    }


@mcp.tool()
def get_hrv(days: int = 7) -> list[dict[str, Any]]:
    """Return overnight HRV readings for the last N days.

    Args:
        days: Number of days to look back (default 7, max 30).
    """
    days = max(1, min(days, 30))
    today = date.today()
    c = client()
    results = []
    for i in range(days - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        data = c.get_hrv_data(d)
        if not data:
            continue
        summary = data.get("hrvSummary", {})
        if not summary:
            continue
        baseline = summary.get("baseline", {})
        results.append(
            {
                "date": d,
                "last_night_avg": summary.get("lastNightAvg"),
                "last_night_5min_high": summary.get("lastNight5MinHigh"),
                "weekly_avg": summary.get("weeklyAvg"),
                "status": summary.get("status"),
                "baseline_low": baseline.get("balancedLow"),
                "baseline_high": baseline.get("balancedUpper"),
            }
        )
    return results


@mcp.tool()
def get_weekly_trends(weeks: int = 8) -> list[dict[str, Any]]:
    """Return weekly cycling summary for the last N weeks.

    Climbing is split: elevation_outdoor_m is real climbing (outdoor rides only) and
    elevation_virtual_m is Zwift/indoor climbing, which is virtual. Never present
    elevation_virtual_m as progress toward the 16,000 m tour goal; only
    elevation_outdoor_m counts. A ride with no elevation data adds 0.

    Args:
        weeks: Number of weeks to look back (default 8, max 52).
    """
    weeks = max(1, min(weeks, 52))
    today = date.today()
    c = client()
    results = []
    for w in range(weeks - 1, -1, -1):
        week_start = today - timedelta(days=today.weekday() + w * 7)
        week_end = week_start + timedelta(days=6)
        acts = _dedup(
            c.get_activities_by_date(week_start.isoformat(), week_end.isoformat())
        )
        results.append(_weekly_ride_summary(week_start, acts))
    return results


@mcp.tool()
def get_vo2max(days: int = 30) -> list[dict[str, Any]]:
    """Return VO2max and lactate threshold history from Garmin.

    Args:
        days: Number of days to look back (default 30, max 365).
    """
    days = max(1, min(days, 365))
    today = date.today()
    results = []
    c = client()
    for i in range(days - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        try:
            raw = c.get_max_metrics(d)
            for entry in raw if isinstance(raw, list) else []:
                generic = entry.get("generic") or {}
                vo2 = generic.get("vo2MaxValue")
                lt_hr = generic.get("lactateThresholdHeartRate")
                lt_speed = generic.get("lactateThresholdSpeed")
                if vo2 or lt_hr:
                    results.append(
                        {
                            "date": d,
                            "vo2max": round(vo2, 1) if vo2 else None,
                            "lactate_threshold_hr_bpm": lt_hr,
                            "lactate_threshold_pace_min_per_km": round(
                                1000 / lt_speed / 60, 2
                            )
                            if lt_speed
                            else None,
                        }
                    )
                    break
        except Exception:
            continue
    return results


@mcp.tool()
def get_cycling_ftp() -> dict[str, Any]:
    """Return the user's current cycling Functional Threshold Power (FTP) and W/kg.

    FTP is the highest average power a cyclist can sustain for one hour.
    W/kg (watts per kilogram) is the key cycling performance metric.
    """
    ftp_data = client().get_cycling_ftp()
    ftp = None
    if isinstance(ftp_data, dict):
        ftp = ftp_data.get("functionalThresholdPower")
    elif isinstance(ftp_data, list) and ftp_data:
        ftp = ftp_data[0].get("functionalThresholdPower")

    result: dict[str, Any] = {"ftp_watts": int(ftp) if ftp else None}

    # Try to compute W/kg from latest weight
    try:
        today = date.today()
        start = (today - timedelta(days=30)).isoformat()
        weight_data = client().get_weigh_ins(start, today.isoformat())
        summaries = weight_data.get("dailyWeightSummaries") or []
        if summaries:
            latest = sorted(summaries, key=lambda x: x.get("summaryDate", ""))[-1]
            weight_g = latest.get("latestWeight", {}).get("weight")
            if weight_g and ftp:
                weight_kg = weight_g / 1000
                result["weight_kg"] = round(weight_kg, 2)
                result["w_per_kg"] = round(ftp / weight_kg, 2)
    except Exception:
        pass

    return result


@mcp.tool()
def get_training_load(days: int = 42) -> dict[str, Any]:
    """Return training load trend: chronic fitness (CTL), acute fatigue (ATL), and form (TSB).

    Estimates a per-day training load for each cycling/running activity from its duration
    and intensity (average power relative to FTP when available, otherwise average HR
    relative to resting HR), then runs the standard Performance Management Chart calc:
    CTL = 42-day exponentially weighted load average ("fitness"),
    ATL = 7-day exponentially weighted load average ("fatigue"),
    TSB = CTL - ATL ("form" — positive means fresh, negative means carrying fatigue).

    This is an estimate, not a precise TSS: it uses average power as a stand-in for
    normalised power so it doesn't need to download every ride's FIT file. For a single
    ride's exact TSS/IF, use get_activity_fit instead. Use this tool when asked about
    overtraining, form, freshness, or whether today should be a hard or easy day.

    Args:
        days: Number of days of history to build the trend from (default 42, max 180).
    """
    days = max(14, min(days, 180))
    today = date.today()
    start = today - timedelta(days=days - 1)
    c = client()

    acts = _dedup(c.get_activities_by_date(start.isoformat(), today.isoformat()))

    ftp_data = c.get_cycling_ftp()
    ftp = None
    if isinstance(ftp_data, dict):
        ftp = ftp_data.get("functionalThresholdPower")
    elif isinstance(ftp_data, list) and ftp_data:
        ftp = ftp_data[0].get("functionalThresholdPower")

    resting_hr = None
    try:
        resting_hr = c.get_stats(today.isoformat()).get("restingHeartRate")
    except Exception:
        pass

    series = _training_load_series(acts, today, days, ftp, resting_hr)
    return _training_load_result(series)


@mcp.tool()
def get_training_plan(
    event_name: str = "Target event",
    event_date: str = "",
    duration_days: int = 1,
    distance_km: float | None = None,
    climbing_m: float | None = None,
) -> dict[str, Any]:
    """Return a periodised training plan toward your main (A) event, plus plan versus actual.

    Lays out base, build, peak and taper blocks backwards from the event date with weekly
    hours and load targets (same estimated load units as get_training_load), a long-ride
    target, a recovery week every 4th week, a capped ramp (about +8% a week), a two-week
    taper and back-to-back long days in the last build and peak weeks. The starting point
    is your own last 4 complete weeks (conservative defaults, and a note, when there is
    little data). It also compares finished weeks and the current week so far with the
    plan (on_track, behind, ahead) and flags `adjust` when form (TSB) is below -25 or the
    last 2 weeks were under 60% of plan, re-basing the plan on what you actually did.

    Generic advice from a fixed formula, not coaching: read the `assumptions`. Indoor
    sessions before power data existed are HR-based estimates. Only outdoor climbing is
    counted; Zwift/indoor (virtual) elevation never is. The local server has no stored
    events, so give the event here.

    For a multi-day event (a supported tour) give duration_days (the date is the start):
    the plan then sizes a tour day from distance_km and climbing_m (or your own long rides
    when no distance is given), grows the back-to-back block toward up to 5 days in the
    peak weeks, and says plainly in `readiness` whether the plan's biggest block reaches
    the tour's daily load. The 2x-volume cap is not raised to close a gap.

    Args:
        event_name: Name of the event, e.g. "London to Barcelona".
        event_date: Event date (the start date for a multi-day event), YYYY-MM-DD.
            Without it there is no plan.
        duration_days: Days the event lasts, 1 to 60 (default 1).
        distance_km: Optional total distance, 1 to 20000 km; sizes the tour's daily load.
        climbing_m: Optional total climbing, 0 to 200000 m; sizes the tour's daily load.
    """
    today = date.today()
    events: list[dict[str, Any]] = []
    if not 1 <= duration_days <= 60:
        raise ToolError("duration_days must be between 1 and 60")
    if distance_km is not None and not 1 <= distance_km <= 20000:
        raise ToolError("distance_km must be between 1 and 20000")
    if climbing_m is not None and not 0 <= climbing_m <= 200000:
        raise ToolError("climbing_m must be between 0 and 200000")
    if event_date:
        try:
            date.fromisoformat(event_date)
        except ValueError:
            raise ToolError("event_date must be YYYY-MM-DD")
        events.append(
            {
                "name": event_name[:120],
                "date": event_date,
                "priority": "A",
                "duration_days": duration_days,
                "distance_km": distance_km,
                "climbing_m": climbing_m,
            }
        )
    acts: list[dict] = []
    ftp = resting_hr = None
    picked = events and date.fromisoformat(event_date) >= today
    if picked:
        c = client()
        start = today - timedelta(days=PLAN_HISTORY_DAYS - 1)
        acts = _dedup(c.get_activities_by_date(start.isoformat(), today.isoformat()))
        ftp_data = c.get_cycling_ftp()
        if isinstance(ftp_data, dict):
            ftp = ftp_data.get("functionalThresholdPower")
        elif isinstance(ftp_data, list) and ftp_data:
            ftp = ftp_data[0].get("functionalThresholdPower")
        try:
            resting_hr = c.get_stats(today.isoformat()).get("restingHeartRate")
        except Exception:
            pass
    return compact_training_plan(
        training_plan_report(today, events, acts, ftp, resting_hr)
    )


# Per-ride best efforts for this process (the local server has no database): a ride's
# result is computed once per run of the server, never holding more than one FIT.
_power_curve_cache: dict[str, dict] = {}
_power_curve_lock = threading.Lock()


@mcp.tool()
def get_power_curve(days: int = 90, indoor: str = "all") -> dict[str, Any]:
    """Return the power curve: best average power for 5 s, 1 min, 5 min, 20 min and 60 min.

    Covers the last `days` days and compares with the `days` before, giving the change
    per duration, the ride each best came from, W/kg (latest weight; watts only when
    there is no weight), and an FTP estimate (95% of the best 20 min) next to Garmin's
    FTP, with a note when they differ by more than 5%.

    Zwift (virtual_ride) and other indoor rides are included by default. Rides without
    power are skipped and counted, never treated as 0 W; an effort that spans a recording
    gap or power dropout is not counted (real 0 W coasting is). Per-ride power comes from
    the original FIT file, so rides are analysed a few at a time within a time budget:
    when `pending_rides` is above 0 the result is partial, call again for the rest.

    Args:
        days: Length of each of the two windows (default 90, 7 to 365).
        indoor: "all" (default), "indoor" (Zwift and indoor cycling only) or "outdoor".
    """
    if indoor not in POWER_CURVE_INDOOR_CHOICES:
        raise ToolError(
            f"indoor must be one of {', '.join(POWER_CURVE_INDOOR_CHOICES)}"
        )
    started = time.monotonic()
    days = max(POWER_CURVE_MIN_DAYS, min(days, POWER_CURVE_MAX_DAYS))
    today = date.today()
    c = client()
    acts = c.get_activities_by_date(
        (today - timedelta(days=2 * days - 1)).isoformat(), today.isoformat()
    )
    weight_kg = latest_weight_kg_from(c, today)
    garmin_ftp = garmin_ftp_from(c)

    def download(activity_id: str) -> bytes:
        return c.download_activity(
            activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
        )

    def cache_get(ids: list[str]) -> dict[str, dict]:
        return {
            i: _power_curve_cache[i]
            for i in ids
            if _power_curve_cache.get(i, {}).get("v") == POWER_CURVE_CACHE_VERSION
        }

    # One decode at a time even if the client fires overlapping calls.
    with _power_curve_lock:
        return power_curve_report(
            acts,
            today=today,
            days=days,
            indoor=indoor,
            download=download,
            cache_get=cache_get,
            cache_put=_power_curve_cache.__setitem__,
            weight_kg=weight_kg,
            garmin_ftp=garmin_ftp,
            started=started,
        )


@mcp.tool()
def get_weight(days: int = 30) -> list[dict[str, Any]]:
    """Return weigh-in history from Garmin Index scale for the last N days.

    Includes weight, body fat % (primary body composition metric), muscle mass, body water %, and BMI (included for reference, but less meaningful than body fat % when scale data is available).

    Args:
        days: Number of days to look back (default 30, max 365).
    """
    days = max(1, min(days, 365))
    today = date.today()
    start = (today - timedelta(days=days)).isoformat()
    data = client().get_weigh_ins(start, today.isoformat())

    results = []
    for s in sorted(
        data.get("dailyWeightSummaries") or [], key=lambda x: x.get("summaryDate", "")
    ):
        w = s.get("latestWeight", {})
        weight_g = w.get("weight")
        muscle_g = w.get("muscleMass")
        bone_g = w.get("boneMass")
        delta_g = w.get("weightDelta")
        results.append(
            {
                "date": s.get("summaryDate"),
                "weight_kg": round(weight_g / 1000, 2) if weight_g else None,
                "bmi": round(w.get("bmi"), 1) if w.get("bmi") else None,
                "body_fat_pct": w.get("bodyFat"),
                "body_water_pct": w.get("bodyWater"),
                "muscle_mass_kg": round(muscle_g / 1000, 2) if muscle_g else None,
                "bone_mass_kg": round(bone_g / 1000, 2) if bone_g else None,
                "change_kg": round(delta_g / 1000, 3) if delta_g else None,
            }
        )
    return results


@mcp.tool()
def get_weight_trend(weeks: int = 12) -> list[dict[str, Any]]:
    """Return weekly weight trend using 7-day rolling averages to smooth daily fluctuations.

    Useful for tracking fat loss progress without being misled by hydration noise.

    Args:
        weeks: Number of weeks to look back (default 12, max 52).
    """
    weeks = max(1, min(weeks, 52))
    today = date.today()
    # Fetch extra days so the first week has enough readings to average
    start = (today - timedelta(days=weeks * 7 + 7)).isoformat()
    data = client().get_weigh_ins(start, today.isoformat())

    # Build a lookup of date -> metrics
    by_date: dict[str, dict] = {}
    for s in data.get("dailyWeightSummaries") or []:
        w = s.get("latestWeight", {})
        weight_g = w.get("weight")
        fat_pct = w.get("bodyFat")
        muscle_g = w.get("muscleMass")
        if weight_g:
            by_date[s["summaryDate"]] = {
                "weight_kg": weight_g / 1000,
                "body_fat_pct": fat_pct if fat_pct else None,
                "muscle_mass_kg": muscle_g / 1000 if muscle_g else None,
            }

    results = []
    for w in range(weeks - 1, -1, -1):
        week_end = today - timedelta(days=w * 7)
        week_start = week_end - timedelta(days=6)

        readings = [
            by_date[str(week_start + timedelta(days=d))]
            for d in range(7)
            if str(week_start + timedelta(days=d)) in by_date
        ]

        if not readings:
            continue

        weights = [r["weight_kg"] for r in readings]
        fats = [r["body_fat_pct"] for r in readings if r["body_fat_pct"]]
        muscles = [r["muscle_mass_kg"] for r in readings if r["muscle_mass_kg"]]

        results.append(
            {
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat(),
                "readings": len(readings),
                "avg_weight_kg": round(sum(weights) / len(weights), 2),
                "min_weight_kg": round(min(weights), 2),
                "max_weight_kg": round(max(weights), 2),
                "avg_body_fat_pct": round(sum(fats) / len(fats), 1) if fats else None,
                "avg_muscle_mass_kg": round(sum(muscles) / len(muscles), 2)
                if muscles
                else None,
            }
        )

    # Add week-on-week change
    for i in range(1, len(results)):
        results[i]["change_from_prev_week_kg"] = round(
            results[i]["avg_weight_kg"] - results[i - 1]["avg_weight_kg"], 2
        )

    return results


def _setup() -> None:
    """CLI entry point for initial authentication (`garmin-setup`)."""
    token_path = Path(TOKEN_DIR)
    if token_path.exists() and any(token_path.iterdir()):
        print("Tokens already exist. Testing connection...")
        try:
            c = client()
            c.get_stats(date.today().isoformat())
            print("Connection successful.")
        except Exception as e:
            print(f"Connection failed: {e}")
            answer = input("Re-authenticate now? [y/N] ").strip().lower()
            if answer != "y":
                return
            import shutil

            shutil.rmtree(token_path)
            print("Tokens cleared.")
        else:
            return

    email = input("Garmin email: ")
    password = getpass("Garmin password: ")
    try:
        c = Garmin(email=email, password=password)
        token_path.mkdir(parents=True, exist_ok=True)
        c.login(TOKEN_DIR)
        password = None  # remove reference after use
        token_file = token_path / "garmin_tokens.json"
        if token_file.exists():
            token_file.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0o600
        token_path.chmod(stat.S_IRWXU)  # 0o700
        print("Tokens saved and secured.")
    except Exception as e:
        print(f"Authentication failed: {e}")


def _upload_tokens() -> None:
    """CLI entry point: upload local Garmin tokens to a Fuel backend instance."""
    import argparse
    import json as _json
    import urllib.request

    parser = argparse.ArgumentParser(
        description="Upload local Garmin tokens to a Fuel backend."
    )
    parser.add_argument(
        "--token", required=True, help="Upload token from the Fuel app (Connect Garmin)"
    )
    parser.add_argument(
        "--backend",
        default="https://fuel.wlfdn.dev/api",
        help="Fuel backend URL",
    )
    parser.add_argument("--token-dir", default=TOKEN_DIR, help="Garmin token directory")
    args = parser.parse_args()

    token_path = Path(args.token_dir)
    if not token_path.exists() or not any(token_path.iterdir()):
        print(f"No tokens found in {token_path}. Run garmin-setup first.")
        raise SystemExit(1)

    tokens = {}
    for f in token_path.iterdir():
        try:
            tokens[f.name] = _json.loads(f.read_text())
        except Exception:
            tokens[f.name] = f.read_text()

    body = _json.dumps(tokens).encode()
    req = urllib.request.Request(
        f"{args.backend}/garmin/tokens/upload",
        data=body,
        headers={"X-Upload-Token": args.token, "Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            if resp.status == 200:
                print("Garmin tokens uploaded successfully.")
            else:
                print(f"Upload failed: HTTP {resp.status}")
                raise SystemExit(1)
    except urllib.error.HTTPError as e:
        print(f"Upload failed: HTTP {e.code} — {e.reason}")
        raise SystemExit(1)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
