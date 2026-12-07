"""Indoor flag everywhere, and honest climbing: Zwift (`virtual_ride`) elevation is
virtual and must never be summed with real climbing (tour goal: 16,000 m)."""

from datetime import date
from unittest.mock import patch

import pytest

import backend.main as bm
import garmin_core as gc
import garmin_mcp as gm

MON = date(2026, 12, 7)  # a Monday


def _act(type_key, start="2026-12-07T08:00:00", elev=None, dur=3600, dist=20000, **kw):
    a = {
        "activityId": kw.pop("activityId", 1),
        "activityName": "x",
        "activityType": {"typeKey": type_key},
        "startTimeLocal": start,
        "distance": dist,
        "duration": dur,
        "elevationGain": elev,
    }
    a.update(kw)
    return a


# ── weekly climbing split ───────────────────────────────────────────────────


def test_virtual_ride_climbs_only_virtual():
    w = gc._weekly_ride_summary(MON, [_act("virtual_ride", elev=366)])
    assert w["elevation_virtual_m"] == 366
    assert w["elevation_outdoor_m"] == 0


def test_outdoor_ride_climbs_only_outdoor():
    w = gc._weekly_ride_summary(MON, [_act("road_biking", elev=812.4)])
    assert w["elevation_outdoor_m"] == 812
    assert w["elevation_virtual_m"] == 0


def test_indoor_cycling_without_elevation_adds_zero_and_is_indoor():
    a = _act("indoor_cycling", elev=None)
    w = gc._weekly_ride_summary(MON, [a])
    assert w["ride_count"] == 1
    assert w["elevation_virtual_m"] == 0
    assert w["elevation_outdoor_m"] == 0
    assert gc._activity_indoor(a) is True


def test_missing_key_and_junk_elevation_count_as_zero():
    a = _act("road_biking")
    del a["elevationGain"]
    junk = _act("cycling", elev="n/a", start="2026-12-08T08:00:00")
    neg = _act("cycling", elev=-5, start="2026-12-09T08:00:00")
    w = gc._weekly_ride_summary(MON, [a, junk, neg])
    assert w["elevation_outdoor_m"] == 0


def test_mixed_week_and_non_rides_ignored():
    acts = [
        _act("road_biking", elev=500),
        _act("gravel_cycling", elev=250, start="2026-12-08T08:00:00"),
        _act("virtual_ride", elev=366, start="2026-12-09T08:00:00"),
        _act("indoor_cycling", elev=None, start="2026-12-10T08:00:00"),
        _act("running", elev=999, start="2026-12-11T08:00:00"),
    ]
    w = gc._weekly_ride_summary(MON, acts)
    assert w["ride_count"] == 4
    assert w["elevation_outdoor_m"] == 750
    assert w["elevation_virtual_m"] == 366


def test_dedup_winner_decides_climbing_powered_zwift_beats_longer_watch():
    zwift = _act(
        "virtual_ride", elev=366, dur=3000, avgPower=190, activityId=1,
    )
    watch = _act("cycling", elev=40, dur=3600, activityId=2)  # longer, no power
    kept = gc._dedup([watch, zwift])
    w = gc._weekly_ride_summary(MON, kept)
    assert w["ride_count"] == 1
    assert w["elevation_virtual_m"] == 366
    assert w["elevation_outdoor_m"] == 0


def test_existing_weekly_keys_unchanged():
    w = gc._weekly_ride_summary(MON, [_act("road_biking", elev=1)])
    for k in ("week_start", "week_end", "ride_count", "total_km", "total_hours", "avg_power_w"):
        assert k in w


class _Client:
    def __init__(self, acts):
        self._acts = acts

    def get_activities_by_date(self, s, e):
        return self._acts

    def get_activities(self, start, limit):
        return self._acts


def test_local_weekly_tool_returns_split(monkeypatch):
    today = date.today().isoformat()
    acts = [
        _act("virtual_ride", start=f"{today}T18:00:00", elev=366, avgPower=150),
        _act("road_biking", start=f"{today}T07:00:00", elev=100, activityId=5, dur=1000),
    ]
    monkeypatch.setattr(gm, "client", lambda: _Client(acts))
    wk = gm.get_weekly_trends(weeks=1)[-1]
    assert wk["elevation_virtual_m"] == 366
    assert wk["elevation_outdoor_m"] == 100


def test_hosted_weekly_returns_split():
    today = date.today()
    acts = [_act("virtual_ride", start=f"{today.isoformat()}T18:00:00", elev=366)]
    wk = bm._compute_weekly_trends(_Client(acts), today, weeks=1)[-1]
    assert wk["elevation_virtual_m"] == 366
    assert wk["elevation_outdoor_m"] == 0


def test_descriptions_warn_not_to_count_virtual_toward_tour_goal():
    tool = next(t for t in bm._GARMIN_TOOLS if t["name"] == "get_weekly_trends")
    assert "elevation_virtual_m" in tool["description"]
    assert "16,000" in tool["description"]
    doc = gm.get_weekly_trends.__doc__ or gm.mcp._tool_manager._tools[
        "get_weekly_trends"
    ].description
    assert "elevation_virtual_m" in doc and "16,000" in doc


# ── indoor flag on every per-activity producer ──────────────────────────────


@pytest.mark.parametrize(
    "type_key,expected",
    [
        ("virtual_ride", True),
        ("indoor_cycling", True),
        ("road_biking", False),
        ("cycling", False),
        ("running", False),
    ],
)
def test_activity_indoor_flag(type_key, expected):
    assert gc._activity_indoor(_act(type_key)) is expected


def test_activity_indoor_reads_detail_activityTypeDTO():
    assert gc._activity_indoor({"activityTypeDTO": {"typeKey": "virtual_ride"}}) is True
    assert gc._activity_indoor({"activityTypeDTO": {"typeKey": "road_biking"}}) is False
    assert gc._activity_indoor({}) is False


class _Session:
    def __init__(self, c):
        self._c = c

    def __call__(self, uid):
        return self

    def __enter__(self):
        return self._c

    def __exit__(self, *e):
        return False


def test_balance_todays_activities_carry_indoor():
    today = "2026-06-16"
    acts = [_act("virtual_ride", start=f"{today}T18:00:00", calories=500)]
    with (
        patch("backend.main.GarminSession", _Session(_Client(acts))),
        patch("backend.main.user_today", return_value=date(2026, 6, 16)),
    ):
        out = bm._garmin_activities("u")
    assert out and out[0]["indoor"] is True and out[0]["type"] == "virtual_ride"


def test_local_compare_dual_recordings_carries_indoor(monkeypatch):
    class C(_Client):
        def get_activity(self, aid):
            return {"summaryDTO": {}}

        def get_activity_hr_in_timezones(self, aid):
            return []

    a = _act("virtual_ride", start="2026-12-07T08:00:00", activityId=1)
    b = _act("road_biking", start="2026-12-07T08:02:00", activityId=2)
    monkeypatch.setattr(gm, "client", lambda: C([a, b]))
    out = gm.compare_dual_recordings(date="2026-12-07")
    assert out["recording_a"]["indoor"] is True
    assert out["recording_b"]["indoor"] is False


def test_local_activity_detail_carries_indoor(monkeypatch):
    class C:
        def get_activity(self, aid):
            return {
                "activityTypeDTO": {"typeKey": "virtual_ride"},
                "summaryDTO": {"elevationGain": 366},
            }

        def get_activity_hr_in_timezones(self, aid):
            return []

        def get_activity_power_in_timezones(self, aid):
            return []

    monkeypatch.setattr(gm, "client", lambda: C())
    out = gm.get_activity_detail("123")
    assert out["indoor"] is True
    assert out["elevation_gain_m"] == 366


def _hosted(tool, tool_input, client):
    with patch("backend.main.user_today", return_value=date(2026, 12, 7)):
        return bm._execute_garmin_tool(tool, tool_input, "u", client)


def test_hosted_activity_detail_and_dual_recordings_carry_indoor():
    class C(_Client):
        def get_activity(self, aid):
            return {
                "activityTypeDTO": {"typeKey": "virtual_ride"},
                "summaryDTO": {},
            }

        def get_activity_hr_in_timezones(self, aid):
            return []

        def get_activity_power_in_timezones(self, aid):
            return []

    a = _act("virtual_ride", start="2026-12-07T08:00:00", activityId=1)
    b = _act("indoor_cycling", start="2026-12-07T08:02:00", activityId=2)
    detail = _hosted("get_activity_detail", {"activity_id": "1"}, C([]))
    assert detail["indoor"] is True
    dual = _hosted("compare_dual_recordings", {"date": "2026-12-07"}, C([a, b]))
    assert dual["recording_a"]["indoor"] is True
    assert dual["recording_b"]["indoor"] is True


def test_hosted_recent_activities_and_ride_list_carry_indoor():
    acts = [_act("virtual_ride", elev=366)]
    out = _hosted("get_recent_activities", {"limit": 5}, _Client(acts))
    assert out[0]["indoor"] is True
    rides = bm._recent_rides_from_session(_Client(acts), limit=5)
    assert rides[0]["indoor"] is True
