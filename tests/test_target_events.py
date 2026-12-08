"""Target events (CRUD, one-A rule, per-user scope, profile-goal fallback), the
/training-plan route and the get_training_plan chat tool."""

import json
from datetime import date, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m
import db
import garmin_core as gc

TODAY = date(2026, 12, 7)
UIDS = ("ev-u1", "ev-u2", "ev-gone")


def _clean():
    for u in UIDS:
        db.delete_all_target_events(u)
        db.upsert_profile(u, {"goal_name": "", "goal_date": "", "goal_details": ""})


@pytest.fixture
def api(monkeypatch):
    who = {"uid": "ev-u1"}
    m.app.dependency_overrides[m.current_user] = lambda: who["uid"]
    monkeypatch.setattr(m, "user_today", lambda uid: TODAY)
    monkeypatch.setattr(m, "today_str", lambda uid: TODAY.isoformat())
    _clean()
    c = TestClient(m.app, raise_server_exceptions=False)
    c.who = who
    yield c
    m.app.dependency_overrides.clear()
    _clean()


def add(c, name="Tour", d="2027-05-02", p="A"):
    return c.post("/events", json={"name": name, "date": d, "priority": p})


# -- CRUD and bounds -----------------------------------------------------------


def test_create_list_delete_roundtrip(api):
    r = add(api)
    assert r.status_code == 201
    ev = r.json()
    assert set(ev) == {
        "id", "name", "date", "priority", "created_at",
        "duration_days", "distance_km", "climbing_m",
    }
    assert "user_id" not in ev
    listed = api.get("/events").json()
    assert [e["id"] for e in listed["events"]] == [ev["id"]]
    assert listed["profile_goal_fallback"] is None and "note" not in listed
    assert api.delete(f"/events/{ev['id']}").json() == {"ok": True}
    assert api.get("/events").json()["events"] == []
    assert api.delete(f"/events/{ev['id']}").status_code == 404


def test_api_prefix_reaches_the_routes(api):
    assert api.post("/api/events", json={"name": "x", "date": "2027-05-02", "priority": "B"}).status_code == 201
    assert len(api.get("/api/events").json()["events"]) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"name": "", "date": "2027-05-02", "priority": "A"},
        {"name": "   ", "date": "2027-05-02", "priority": "A"},
        {"name": "x" * 121, "date": "2027-05-02", "priority": "A"},
        {"name": "x", "date": "2027-5-2", "priority": "A"},
        {"name": "x", "date": "2027-02-30", "priority": "A"},
        {"name": "x", "date": "2027-05-02T10:00", "priority": "A"},
        {"name": "x", "date": "2027-05-02", "priority": "D"},
        {"name": "x", "date": "2027-05-02", "priority": "a"},
        {"name": "x", "date": "2027-05-02"},
        {"date": "2027-05-02", "priority": "A"},
    ],
)
def test_bad_bodies_are_422_and_store_nothing(api, body):
    assert api.post("/events", json=body).status_code == 422
    assert api.get("/events").json()["events"] == []


def test_name_at_the_limit_passes_and_is_stripped(api):
    assert add(api, name="x" * 120).status_code == 201
    assert add(api, name="  Padded  ", p="B").json()["name"] == "Padded"


def test_date_must_be_today_or_later_and_not_absurdly_far(api):
    assert add(api, d=(TODAY - timedelta(days=1)).isoformat()).status_code == 422
    assert add(api, d=TODAY.isoformat()).status_code == 201
    assert add(api, d="2099-01-01", p="B").status_code == 422


def test_only_one_a_event_a_second_a_is_a_409_and_not_demoted(api):
    first = add(api, "First").json()
    r = add(api, "Second")
    assert r.status_code == 409 and "only one" in r.json()["detail"]
    stored = api.get("/events").json()["events"]
    assert [(e["id"], e["priority"]) for e in stored] == [(first["id"], "A")]
    assert add(api, "B one", p="B").status_code == 201
    assert add(api, "C one", p="C").status_code == 201
    # deleting the A frees the slot
    api.delete(f"/events/{first['id']}")
    assert add(api, "Second").status_code == 201


def test_at_most_ten_events_per_user_and_it_is_per_user(api):
    for i in range(10):
        assert add(api, f"e{i}", p="B").status_code == 201
    r = add(api, "eleven", p="B")
    assert r.status_code == 409 and "At most 10" in r.json()["detail"]
    api.who["uid"] = "ev-u2"
    assert add(api, "other", p="B").status_code == 201


def test_events_are_isolated_between_users(api):
    mine = add(api, "Mine").json()
    api.who["uid"] = "ev-u2"
    assert api.get("/events").json()["events"] == []
    assert api.delete(f"/events/{mine['id']}").status_code == 404
    assert add(api, "Theirs").status_code == 201  # their own single A
    api.who["uid"] = "ev-u1"
    assert [e["name"] for e in api.get("/events").json()["events"]] == ["Mine"]


def test_events_are_listed_by_date(api):
    add(api, "late", "2027-06-01", "B")
    add(api, "early", "2027-02-01", "C")
    add(api, "tour", "2027-05-02", "A")
    assert [e["name"] for e in api.get("/events").json()["events"]] == ["early", "tour", "late"]


def test_the_db_enforces_one_a_even_when_the_route_is_bypassed():
    _clean()
    row = {"user_id": "ev-u1", "name": "n", "date": "2027-05-02", "priority": "A", "created_at": "t"}
    assert db.insert_target_event({**row, "id": "a1"}, 10) == "ok"
    assert db.insert_target_event({**row, "id": "a2"}, 10) == "a_exists"
    assert db.insert_target_event({**row, "id": "b1", "priority": "B"}, 1) == "limit"
    _clean()


def test_admin_delete_user_removes_their_events(api, monkeypatch):
    monkeypatch.setattr(m.firebase_auth, "update_user", lambda *a, **k: None)
    api.who["uid"] = "ev-gone"
    add(api, "x", p="B")
    assert len(db.list_target_events("ev-gone")) == 1
    m.admin_delete_user("ev-gone", uid="admin")
    assert db.list_target_events("ev-gone") == []


# -- profile goal fallback -------------------------------------------------------


def test_profile_goal_is_the_read_only_a_event_when_none_is_stored(api):
    db.upsert_profile("ev-u1", {"goal_name": "London to Barcelona", "goal_date": "2027-05-02"})
    body = api.get("/events").json()
    assert body["events"] == []
    fb = body["profile_goal_fallback"]
    assert fb["name"] == "London to Barcelona" and fb["priority"] == "A" and fb["source"] == "profile_goal"
    assert "profile goal is used as the A event" in body["note"]
    # B events do not displace it; a stored A does
    add(api, "club", p="B")
    assert api.get("/events").json()["profile_goal_fallback"] is not None
    add(api, "Real A", p="A")
    assert api.get("/events").json()["profile_goal_fallback"] is None


def test_profile_goal_needs_both_name_and_a_valid_date(api):
    db.upsert_profile("ev-u1", {"goal_name": "Just a name"})
    assert api.get("/events").json()["profile_goal_fallback"] is None
    db.upsert_profile("ev-u1", {"goal_name": "", "goal_date": "2027-05-02"})
    assert api.get("/events").json()["profile_goal_fallback"] is None


def test_goal_context_is_unchanged_for_existing_callers():
    out = m.goal_context(
        {"goal_name": "Tour", "goal_date": "2027-05-02", "goal_details": "1,400 km"}, TODAY
    )
    assert out.startswith("Training goal: Tour on 2027-05-02 (20 weeks to go; base phase")


# -- /training-plan route ----------------------------------------------------------


def _ride(days_ago, hours=1.0, power=150):
    d = TODAY - timedelta(days=days_ago)
    return {
        "activityType": {"typeKey": "road_biking"},
        "startTimeLocal": f"{d.isoformat()} 08:00:00",
        "duration": hours * 3600,
        "avgPower": power,
        "elevationGain": 100,
    }


class FakeGarmin:
    def __init__(self, acts=None):
        self.acts = acts if acts is not None else [_ride(3 + 7 * i, 5.0) for i in range(8)]
        self.calls = 0

    def get_activities_by_date(self, a, b):
        self.calls += 1
        return self.acts

    def get_cycling_ftp(self):
        return {"functionalThresholdPower": 200}

    def get_stats(self, d):
        return {"restingHeartRate": 50}


@pytest.fixture
def plan_api(api, monkeypatch):
    holder = {"g": FakeGarmin(), "sessions": 0}

    class FakeSession:
        def __init__(self, uid):
            holder["sessions"] += 1

        def __enter__(self):
            return holder["g"]

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(m, "GarminSession", FakeSession)
    api.holder = holder
    return api


def test_route_returns_the_plan_for_the_a_event(plan_api):
    add(plan_api, "London to Barcelona")
    r = plan_api.get("/training-plan")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["event_source"] == "events"
    assert body["event"] == {
        "name": "London to Barcelona", "date": "2027-05-02", "priority": "A", "duration_days": 1,
    }
    assert len(body["weeks"]) == 21 and body["weeks"][0]["week_start"] == "2026-12-07"
    assert body["baseline"]["source"] == "actual"
    assert body["progress"]["current_week"]["days_left"] == 6
    assert body["assumptions"] and "not coaching" in " ".join(body["assumptions"])
    assert plan_api.holder["g"].calls == 1  # one listing, no per-ride downloads


def test_route_falls_back_to_the_profile_goal_and_says_so(plan_api):
    db.upsert_profile("ev-u1", {"goal_name": "Tour", "goal_date": "2027-05-02"})
    body = plan_api.get("/api/training-plan").json()
    assert body["status"] == "ok" and body["event_source"] == "profile_goal"
    assert any("profile goal" in n for n in body["notes"])


def test_route_without_an_event_needs_no_garmin_login(plan_api):
    body = plan_api.get("/training-plan").json()
    assert body["status"] == "no_event" and "No A" in body["message"]
    assert plan_api.holder["sessions"] == 0 and plan_api.holder["g"].calls == 0


def test_route_with_a_past_event_says_so_without_garmin(plan_api, monkeypatch):
    monkeypatch.setattr(db, "list_target_events", lambda uid: [
        {"id": "x", "name": "Old", "date": "2026-11-01", "priority": "A", "created_at": "t"}
    ])
    monkeypatch.setattr(m, "list_target_events", db.list_target_events)
    body = plan_api.get("/training-plan").json()
    assert body["status"] == "event_passed"
    assert plan_api.holder["sessions"] == 0


def test_route_garmin_failure_is_a_502(plan_api):
    add(plan_api)

    def boom(*a):
        raise RuntimeError("garmin down")

    plan_api.holder["g"].get_activities_by_date = boom
    assert plan_api.get("/training-plan").status_code == 502


def test_route_requires_auth():
    m.app.dependency_overrides.clear()
    assert TestClient(m.app, raise_server_exceptions=False).get("/training-plan").status_code in (401, 403)
    assert TestClient(m.app, raise_server_exceptions=False).get("/events").status_code in (401, 403)


# -- chat tool -----------------------------------------------------------------


def test_chat_tool_is_registered_with_no_required_input():
    tool = next(t for t in m._GARMIN_TOOLS if t["name"] == "get_training_plan")
    assert tool["input_schema"]["required"] == [] and "generic advice" in tool["description"].lower()


def test_chat_tool_dispatch_returns_a_bounded_compact_result(plan_api):
    add(plan_api)
    out = m._execute_garmin_tool("get_training_plan", {}, "ev-u1", plan_api.holder["g"])
    text = json.dumps(out)
    assert len(text) < 7000
    assert len(out["weeks"]) == 21 and set(out["weeks"][0]) >= {"w", "k", "phase", "h", "load"}
    assert out["assumptions"] and out["progress"]["current_week"]
    full = plan_api.get("/training-plan").json()
    assert len(text) < len(json.dumps(full))


def test_chat_tool_result_stays_bounded_for_a_far_event(plan_api):
    add(plan_api, d="2028-06-04")
    out = m._execute_garmin_tool("get_training_plan", {}, "ev-u1", plan_api.holder["g"])
    assert len(out["weeks"]) == 30 and len(json.dumps(out)) < 8000


def test_chat_system_prompt_mentions_the_tool(plan_api, monkeypatch):
    monkeypatch.setattr(m, "latest_model", lambda family: "model-x")
    monkeypatch.setattr(m, "save_chat_message", lambda *a, **k: None)
    r = MagicMock(stop_reason="end_turn")
    t = MagicMock(spec=["text", "type"])
    t.text, t.type = "ok", "text"
    r.content = [t]
    client = MagicMock()
    client.messages.create.return_value = r
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    assert plan_api.post("/chat", json={"message": "am I on track?"}).status_code == 200
    system = client.messages.create.call_args.kwargs["system"]
    assert "get_training_plan" in system and "not coaching" in system


# -- local MCP tool ------------------------------------------------------------------


def test_local_tool_without_a_date_has_no_plan_and_no_garmin_call(monkeypatch):
    import garmin_mcp as gmcp

    monkeypatch.setattr(gmcp, "client", lambda: pytest.fail("must not log in"))
    out = gmcp.get_training_plan()
    assert out["status"] == "no_event" and out["assumptions"]


def test_local_tool_rejects_a_bad_date():
    import garmin_mcp as gmcp

    with pytest.raises(Exception, match="YYYY-MM-DD"):
        gmcp.get_training_plan("x", "02/05/2027")


def test_local_tool_builds_a_plan_from_a_listing(monkeypatch):
    import garmin_mcp as gmcp

    class Fake(FakeGarmin):
        pass

    g = Fake([_ride(2 + 7 * i, 5.0) for i in range(8)])
    monkeypatch.setattr(gmcp, "client", lambda: g)
    out = gmcp.get_training_plan("Tour", (date.today() + timedelta(weeks=12)).isoformat())
    assert out["status"] == "ok" and out["event"]["name"] == "Tour"
    assert g.calls == 1 and len(out["weeks"]) >= 12
    assert gc.PLAN_HISTORY_DAYS == 100
