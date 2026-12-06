"""Free-text request fields are bounded (422 over the limit, nothing downstream runs).

The global 1 MiB body cap bounds buffering; these limits stop a single field
carrying ~1 MB into a paid Claude call or the database.
"""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m

TEXT_MAX = 4000
HISTORY_TEXT_MAX = 32000
HISTORY_ITEMS_MAX = 20


def _text(t):
    b = MagicMock(spec=["text", "type"])
    b.text = t
    b.type = "text"
    return b


def _reply(*blocks, stop_reason="end_turn"):
    r = MagicMock()
    r.content = list(blocks)
    r.stop_reason = stop_reason
    return r


@pytest.fixture
def api(monkeypatch):
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    monkeypatch.setattr(m, "today_str", lambda uid: "2026-10-27")
    monkeypatch.setattr(m, "latest_model", lambda family: "claude-test")
    inserted = []
    saved = []
    monkeypatch.setattr(m, "insert_food_entry", lambda e: inserted.append(e))
    monkeypatch.setattr(m, "insert_manual_activity", lambda e: inserted.append(e))
    monkeypatch.setattr(m, "save_chat_message", lambda *a, **k: saved.append(a))
    client = MagicMock()
    client.messages.create.return_value = _reply(
        _text('{"type": "food", "parsed": "x", "kcal": 100}')
    )
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    tc = TestClient(m.app, raise_server_exceptions=False)
    tc.claude = client
    tc.inserted = inserted
    tc.saved = saved
    yield tc
    m.app.dependency_overrides.clear()


@pytest.mark.parametrize("path", ["/food", "/activity", "/log"])
def test_log_text_at_limit_passes(api, path):
    resp = api.post(path, json={"text": "a" * TEXT_MAX})
    assert resp.status_code == 200
    assert api.claude.messages.create.call_count == 1
    assert len(api.inserted) == 1


@pytest.mark.parametrize("path", ["/food", "/activity", "/log"])
def test_log_text_over_limit_is_422_and_nothing_runs(api, path):
    resp = api.post(path, json={"text": "a" * (TEXT_MAX + 1)})
    assert resp.status_code == 422
    api.claude.messages.create.assert_not_called()
    assert api.inserted == []


def test_chat_message_at_limit_passes(api):
    api.claude.messages.create.return_value = _reply(_text("ok"))
    resp = api.post("/chat", json={"message": "a" * TEXT_MAX})
    assert resp.status_code == 200
    assert resp.json() == {"response": "ok"}


def test_chat_message_over_limit_is_422_and_nothing_runs(api):
    resp = api.post("/chat", json={"message": "a" * (TEXT_MAX + 1)})
    assert resp.status_code == 422
    api.claude.messages.create.assert_not_called()
    assert api.saved == []


def test_chat_history_with_longest_plausible_assistant_reply_works(api):
    # max_tokens=2048 -> a stored assistant reply is ~8-10k chars; 12k here.
    long_reply = "word " * 2400
    assert len(long_reply) == 12000
    api.claude.messages.create.return_value = _reply(_text("ok"))
    history = [
        {"role": "user", "text": "q" * TEXT_MAX},
        {"role": "assistant", "text": long_reply},
    ] * 5  # the UI sends at most 10 items
    resp = api.post("/chat", json={"message": "next", "history": history})
    assert resp.status_code == 200
    sent = api.claude.messages.create.call_args.kwargs["messages"]
    assert len(sent) == 11
    assert sent[1]["content"] == long_reply


def test_chat_history_item_at_limit_passes_and_over_is_422(api):
    api.claude.messages.create.return_value = _reply(_text("ok"))
    ok = api.post(
        "/chat",
        json={"message": "hi", "history": [{"role": "assistant", "text": "a" * HISTORY_TEXT_MAX}]},
    )
    assert ok.status_code == 200
    api.claude.messages.create.reset_mock()
    bad = api.post(
        "/chat",
        json={
            "message": "hi",
            "history": [{"role": "assistant", "text": "a" * (HISTORY_TEXT_MAX + 1)}],
        },
    )
    assert bad.status_code == 422
    api.claude.messages.create.assert_not_called()


def test_chat_history_list_length_bounded(api):
    api.claude.messages.create.return_value = _reply(_text("ok"))
    item = {"role": "user", "text": "x"}
    ok = api.post("/chat", json={"message": "hi", "history": [item] * HISTORY_ITEMS_MAX})
    assert ok.status_code == 200
    api.claude.messages.create.reset_mock()
    bad = api.post(
        "/chat", json={"message": "hi", "history": [item] * (HISTORY_ITEMS_MAX + 1)}
    )
    assert bad.status_code == 422
    api.claude.messages.create.assert_not_called()


# -- push subscription ---------------------------------------------------------

ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


@pytest.fixture
def push(api, monkeypatch):
    stored = []
    monkeypatch.setattr(
        m, "upsert_push_subscription", lambda *a, **k: stored.append(a) or True
    )
    api.stored = stored
    return api


def test_normal_push_subscription_still_works(push):
    resp = push.post(
        "/push/subscribe",
        json={
            "endpoint": ENDPOINT,
            "expirationTime": None,
            "keys": {"p256dh": "B" * 87, "auth": "a" * 22},
        },
    )
    assert resp.status_code == 200
    assert len(push.stored) == 1


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": "B" * 100_000, "auth": "a"},  # oversized value
        {f"k{i}": "v" for i in range(50)},  # too many entries
        {"k" * 1000: "v"},  # oversized key name
        {"p256dh": {"nested": "x" * 10}},  # non-string value
    ],
)
def test_push_subscription_oversized_keys_is_422_and_not_stored(push, keys):
    resp = push.post("/push/subscribe", json={"endpoint": ENDPOINT, "keys": keys})
    assert resp.status_code == 422
    assert push.stored == []


def test_push_subscription_oversized_endpoint_is_422_and_not_stored(push):
    resp = push.post(
        "/push/subscribe",
        json={"endpoint": ENDPOINT + "a" * 3000, "keys": {"p256dh": "B", "auth": "a"}},
    )
    assert resp.status_code == 422
    assert push.stored == []
