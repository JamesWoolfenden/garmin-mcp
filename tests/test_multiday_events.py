"""Multi-day target events (a supported tour): duration_days / distance_km /
climbing_m on events, the tour daily load, longer back-to-back blocks, the honest
readiness warning and the event block. Single-day events must not change."""

import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

import backend.main as m
import db
import garmin_core as gc

TODAY = date(2026, 12, 7)  # a Monday
BASE5 = {
    "source": "actual",
    "weeks_used": 4,
    "active_weeks": 4,
    "hours_per_week": 5.0,
    "load_per_week": 225,
    "load_per_hour": 45.0,
    "notes": [],
}


def tour(**over):
    ev = {
        "name": "Supported tour",
        "date": "2027-05-02",
        "priority": "A",
        "duration_days": 13,
        "distance_km": 1400,
        "climbing_m": 16000,
    }
    ev.update(over)
    return ev


def plan(ev=None, baseline=BASE5):
    return gc.build_training_plan(TODAY, [tour() if ev is None else ev], baseline)


def by_k(p):
    return {w["weeks_to_event"]: w for w in p["weeks"]}


# -- single-day events are untouched -------------------------------------------------


def test_single_day_event_has_no_tour_fields_and_identical_weeks():
    base_ev = {"name": "T", "date": "2027-05-02", "priority": "A"}
    plain = plan(base_ev)
    one = plan({**base_ev, "duration_days": 1})
    assert plain["weeks"] == one["weeks"]
    assert plain["event"]["duration_days"] == 1
    for key in ("tour", "readiness", "event_block"):
        assert key not in plain
    # distance given on a one-day event is not used to size anything
    assert plan({**base_ev, "distance_km": 200})["weeks"] == plain["weeks"]


def test_multi_day_event_keeps_the_weekly_totals_and_the_taper_end():
    single = plan({"name": "T", "date": "2027-05-02", "priority": "A"})
    multi = plan()
    assert [w["target_hours"] for w in multi["weeks"]] == [
        w["target_hours"] for w in single["weeks"]
    ]
    assert multi["weeks"][-1]["week_start"] == "2027-04-26"
    assert multi["weeks"][-1]["phase"] == "taper"
    assert multi["event"]["date"] == "2027-05-02"
    assert multi["event"]["duration_days"] == 13


# -- tour daily load -----------------------------------------------------------------


def test_tour_daily_load_from_distance_and_climbing():
    t = plan()["tour"]
    assert t["days"] == 13 and t["source"] == "event"
    expected = (1400 / gc.PLAN_TOUR_SPEED_KMH + 16 * gc.PLAN_TOUR_CLIMB_H_PER_1000M) / 13
    assert t["daily_hours"] == pytest.approx(expected, abs=0.05)
    assert t["daily_km"] == pytest.approx(1400 / 13, abs=0.1)
    assert t["daily_climbing_m"] == pytest.approx(16000 / 13, abs=1)


def test_tour_daily_hours_are_capped():
    t = plan(tour(distance_km=6000, duration_days=5, climbing_m=50000))["tour"]
    assert t["daily_hours"] == gc.PLAN_TOUR_MAX_DAILY_H


def test_tour_without_distance_uses_the_baseline_and_says_so():
    p = plan(tour(distance_km=None, climbing_m=None))
    t = p["tour"]
    assert t["source"] == "baseline" and t["days"] == 13
    assert 0 < t["daily_hours"] <= gc.PLAN_TOUR_MAX_DAILY_H
    assert t["daily_km"] is None
    with_long = plan(
        tour(distance_km=None), {**BASE5, "long_ride_hours": 4.0}
    )["tour"]
    assert with_long["daily_hours"] == 4.0 and with_long["source"] == "baseline"


@pytest.mark.parametrize("bad,expect", [(0, 1), (-3, 1), ("x", 1), (None, 1), (100, 60), (2.0, 2)])
def test_duration_is_sanitised(bad, expect):
    p = plan(tour(duration_days=bad))
    assert p["event"]["duration_days"] == expect
    assert ("tour" in p) == (expect >= 2)


# -- back-to-back blocks -------------------------------------------------------------


def test_peak_blocks_grow_toward_five_days_and_build_keeps_two():
    ks = by_k(plan())
    assert [ks[k]["back_to_back"]["days"] for k in (5, 4, 2)] == [3, 4, 5]
    for k in range(6, 10):
        b = ks[k]["back_to_back"]
        if b:
            assert b["days"] == 2
    assert ks[3]["back_to_back"] is None  # recovery week
    assert ks[1]["back_to_back"] is None and ks[0]["back_to_back"] is None


def test_block_never_longer_than_the_event():
    ks = by_k(plan(tour(duration_days=3, distance_km=300, climbing_m=0)))
    assert max(ks[k]["back_to_back"]["days"] for k in (5, 4, 2)) == 3
    ks2 = by_k(plan(tour(duration_days=2, distance_km=200, climbing_m=0)))
    assert all(ks2[k]["back_to_back"]["days"] == 2 for k in (5, 4, 2))


def test_block_hours_bounded_by_tour_day_and_week_share():
    p = plan()
    tour_h = p["tour"]["daily_hours"]
    for w in p["weeks"]:
        b = w["back_to_back"]
        if b:
            assert b["hours_per_day"] <= tour_h + 0.05
            assert b["days"] * b["hours_per_day"] <= w["target_hours"] * gc.PLAN_B2B_SHARE + 0.3


def test_two_x_cap_is_not_raised_for_a_tour():
    p = plan()
    assert max(w["target_hours"] for w in p["weeks"]) <= BASE5["hours_per_week"] * 2 + 0.05


# -- readiness -----------------------------------------------------------------------


def test_readiness_warns_when_the_plan_falls_short():
    p = plan()
    r = p["readiness"]
    assert r["reaches_target"] is False
    assert r["tour_daily_hours"] == p["tour"]["daily_hours"]
    assert r["block_days"] == 5
    blocks = [w["back_to_back"] for w in p["weeks"] if w["back_to_back"]]
    best = max(blocks, key=lambda b: (b["days"], b["hours_per_day"]))["hours_per_day"]
    assert r["block_hours_per_day"] == best
    assert r["ratio"] == pytest.approx(best / r["tour_daily_hours"], abs=0.01)
    assert r["ratio"] < gc.PLAN_TOUR_READY_RATIO
    assert "13 days" in r["note"] and "short of tour fitness" in r["note"]
    assert r["note"] in p["notes"]


def test_readiness_is_positive_when_the_block_reaches_the_tour_day():
    p = plan(
        tour(duration_days=3, distance_km=150, climbing_m=0),
        {**BASE5, "hours_per_week": 6.0},
    )
    r = p["readiness"]
    assert r["reaches_target"] is True and r["ratio"] >= gc.PLAN_TOUR_READY_RATIO
    assert "short of tour fitness" not in r["note"]


def test_readiness_with_no_block_in_a_very_short_horizon():
    p = gc.build_training_plan(date(2027, 4, 19), [tour()], BASE5)
    assert p["status"] == "ok"
    r = p["readiness"]
    assert r["reaches_target"] is False and r["block_days"] == 0


# -- event block and compact ---------------------------------------------------------


def test_event_block_spans_the_tour_days_from_the_start_date():
    p = plan()
    assert p["event_block"] == {"start": "2027-05-02", "end": "2027-05-14", "days": 13}


def test_compact_plan_carries_tour_and_readiness():
    c = gc.compact_training_plan(plan())
    assert c["tour"]["days"] == 13
    assert c["readiness"]["reaches_target"] is False
    assert c["event_block"]["days"] == 13
    assert c["readiness"]["note"] in c["notes"]


# -- DB and routes -------------------------------------------------------------------


def test_migration_adds_the_columns_to_an_existing_database():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE target_events (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
        "name TEXT NOT NULL, date TEXT NOT NULL, priority TEXT NOT NULL, "
        "created_at TEXT NOT NULL);"
        "INSERT INTO target_events VALUES ('old','u','Old','2027-05-02','A','t');"
    )
    db._init_schema(conn)
    db._init_schema(conn)  # idempotent
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(target_events)")}
    assert {"duration_days", "distance_km", "climbing_m"} <= cols
    row = conn.execute("SELECT * FROM target_events WHERE id='old'").fetchone()
    assert row["duration_days"] == 1 and row["distance_km"] is None


UIDS = ("md-u1",)


def _clean():
    for u in UIDS:
        db.delete_all_target_events(u)
        db.upsert_profile(u, {"goal_name": "", "goal_date": "", "goal_details": ""})


@pytest.fixture
def api(monkeypatch):
    m.app.dependency_overrides[m.current_user] = lambda: "md-u1"
    monkeypatch.setattr(m, "user_today", lambda uid: TODAY)
    _clean()
    yield TestClient(m.app, raise_server_exceptions=False)
    m.app.dependency_overrides.clear()
    _clean()


def post(c, **extra):
    body = {"name": "Tour", "date": "2027-05-02", "priority": "A", **extra}
    return c.post("/events", json=body)


def test_post_and_get_roundtrip_the_multi_day_fields(api):
    r = post(api, duration_days=13, distance_km=1400, climbing_m=16000)
    assert r.status_code == 201
    ev = r.json()
    assert (ev["duration_days"], ev["distance_km"], ev["climbing_m"]) == (13, 1400, 16000)
    got = api.get("/events").json()["events"][0]
    assert (got["duration_days"], got["distance_km"], got["climbing_m"]) == (13, 1400, 16000)


def test_defaults_are_a_single_day_without_distance(api):
    ev = post(api).json()
    assert ev["duration_days"] == 1 and ev["distance_km"] is None and ev["climbing_m"] is None
    got = api.get("/events").json()["events"][0]
    assert got["duration_days"] == 1 and got["distance_km"] is None


def test_bounds_are_inclusive(api):
    assert post(api, duration_days=60, distance_km=20000, climbing_m=200000).status_code == 201
    api.delete("/events/" + api.get("/events").json()["events"][0]["id"])
    assert post(api, duration_days=1, distance_km=1, climbing_m=0).status_code == 201


@pytest.mark.parametrize(
    "extra",
    [
        {"duration_days": 0},
        {"duration_days": 61},
        {"duration_days": 1.5},
        {"duration_days": "x"},
        {"duration_days": True},
        {"distance_km": 0},
        {"distance_km": 20001},
        {"distance_km": "far"},
        {"climbing_m": -1},
        {"climbing_m": 200001},
    ],
)
def test_bad_multi_day_fields_are_422_and_store_nothing(api, extra):
    assert post(api, **extra).status_code == 422
    assert api.get("/events").json()["events"] == []


def test_training_plan_route_returns_the_tour(api, monkeypatch):
    class G:
        def get_activities_by_date(self, a, b):
            return []

        def get_cycling_ftp(self):
            return {}

        def get_stats(self, d):
            return {}

    class S:
        def __init__(self, uid):
            pass

        def __enter__(self):
            return G()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(m, "GarminSession", S)
    post(api, duration_days=13, distance_km=1400, climbing_m=16000)
    body = api.get("/training-plan").json()
    assert body["event"]["duration_days"] == 13
    assert body["tour"]["days"] == 13 and body["event_block"]["days"] == 13
    assert body["readiness"]["reaches_target"] is False


def test_profile_goal_fallback_stays_a_single_day_event(api):
    db.upsert_profile("md-u1", {"goal_name": "Goal", "goal_date": "2027-05-02"})
    events = m._effective_events("md-u1")
    assert events[0]["source"] == "profile_goal"
    assert "duration_days" not in events[0] or events[0]["duration_days"] == 1
    p = gc.build_training_plan(TODAY, events, BASE5)
    assert p["event"]["duration_days"] == 1 and "tour" not in p


# -- local MCP tool ------------------------------------------------------------------


def test_local_tool_accepts_the_multi_day_parameters(monkeypatch):
    import garmin_mcp as gmcp

    class G:
        def get_activities_by_date(self, a, b):
            return []

        def get_cycling_ftp(self):
            return {}

        def get_stats(self, d):
            return {}

    monkeypatch.setattr(gmcp, "client", lambda: G())
    out = gmcp.get_training_plan(
        "Tour", "2027-05-02", duration_days=13, distance_km=1400, climbing_m=16000
    )
    assert out["event"]["duration_days"] == 13
    assert out["tour"]["days"] == 13 and out["readiness"]["note"]


@pytest.mark.parametrize(
    "kw",
    [{"duration_days": 0}, {"duration_days": 61}, {"distance_km": 0}, {"climbing_m": -5}],
)
def test_local_tool_rejects_bad_multi_day_parameters(kw):
    import garmin_mcp as gmcp

    with pytest.raises(Exception, match="between"):
        gmcp.get_training_plan("Tour", "2027-05-02", **kw)
