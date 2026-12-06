"""/food, /activity and /log map an unparseable Claude reply to 502, not a bare 500."""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m

PROSE = "Sorry, I can't tell what that is. Could you say more?"


def _text(t):
    b = MagicMock(spec=["text", "type"])
    b.text = t
    b.type = "text"
    return b


def _thinking():
    b = MagicMock(spec=["thinking", "type"])
    b.thinking = "hmm"
    b.type = "thinking"
    return b


def _reply(*blocks):
    r = MagicMock()
    r.content = list(blocks)
    return r


@pytest.fixture
def api(monkeypatch):
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    monkeypatch.setattr(m, "today_str", lambda uid: "2026-10-27")
    monkeypatch.setattr(m, "latest_model", lambda family: "claude-test")
    inserted = []
    monkeypatch.setattr(m, "insert_food_entry", lambda e: inserted.append(e))
    monkeypatch.setattr(m, "insert_manual_activity", lambda e: inserted.append(e))

    def say(*blocks):
        client = MagicMock()
        client.messages.create.return_value = _reply(*blocks)
        monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)

    client = TestClient(m.app, raise_server_exceptions=False)
    client.say = say
    client.inserted = inserted
    yield client
    m.app.dependency_overrides.clear()


ROUTES = ["/food", "/activity", "/log"]


@pytest.mark.parametrize("path", ROUTES)
def test_prose_reply_is_502(api, path):
    api.say(_text(PROSE))
    resp = api.post(path, json={"text": "something"})
    assert resp.status_code == 502
    assert "Claude parse failed" in resp.json()["detail"]
    assert api.inserted == []


@pytest.mark.parametrize("path", ROUTES)
def test_prose_after_thinking_block_is_502(api, path):
    api.say(_thinking(), _text(PROSE))
    resp = api.post(path, json={"text": "something"})
    assert resp.status_code == 502
    assert api.inserted == []


@pytest.mark.parametrize("path", ROUTES)
def test_non_object_json_reply_is_502(api, path):
    api.say(_text("42"))
    resp = api.post(path, json={"text": "something"})
    assert resp.status_code == 502


@pytest.mark.parametrize("path", ROUTES)
def test_anthropic_error_is_502(api, monkeypatch, path):
    client = MagicMock()
    client.messages.create.side_effect = RuntimeError("anthropic down")
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    assert api.post(path, json={"text": "something"}).status_code == 502


def test_log_empty_text_is_400(api):
    api.say(_text(PROSE))
    assert api.post("/log", json={"text": "   "}).status_code == 400
    assert api.inserted == []


FOOD_JSON = (
    '{"type":"food","parsed":"1 banana","kcal":100,'
    '"carbs_g":25,"protein_g":1,"fat_g":0}'
)
ACTIVITY_JSON = '{"type":"activity","name":"Run","kcal":300}'


def test_good_food_reply_still_200_on_food(api):
    api.say(_thinking(), _text(FOOD_JSON))
    resp = api.post("/food", json={"text": "banana"})
    assert resp.status_code == 200
    assert resp.json()["kcal"] == 100


def test_good_food_reply_still_200_on_log(api):
    api.say(_text(FOOD_JSON))
    resp = api.post("/log", json={"text": "banana"})
    assert resp.status_code == 200
    assert resp.json()["type"] == "food"
    assert resp.json()["carbs_g"] == 25


def test_good_activity_reply_still_200_on_log_and_activity(api):
    api.say(_text(ACTIVITY_JSON))
    for path in ("/log", "/activity"):
        resp = api.post(path, json={"text": "ran"})
        assert resp.status_code == 200
        assert resp.json()["type"] == "activity"
        assert resp.json()["kcal"] == 300


@pytest.mark.parametrize("path", ROUTES)
def test_failure_is_logged_with_cause_and_model_but_not_leaked(api, path, monkeypatch, caplog):
    client = MagicMock()
    client.messages.create.side_effect = RuntimeError("bad key sk-ant-LEAK")
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    with caplog.at_level("ERROR", logger=m.logger.name):
        resp = api.post(path, json={"text": "something"})
    assert resp.status_code == 502
    assert "sk-ant-LEAK" not in resp.text
    rec = [r for r in caplog.records if "parse" in r.getMessage().lower()]
    assert rec, "the failure must be logged"
    assert rec[0].exc_info and "sk-ant-LEAK" in str(rec[0].exc_info[1])
    assert "claude-test" in rec[0].getMessage()


def test_food_rejects_an_activity_classification_with_502(api):
    api.say(_text('{"type": "activity", "name": "ride", "kcal": 300}'))
    resp = api.post("/food", json={"text": "rode 20 miles"})
    assert resp.status_code == 502
    assert api.inserted == []
