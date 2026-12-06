"""/chat: tool failures are logged, and the reply text goes through _first_text."""

import json
import logging
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m


def _msg(stop_reason, content):
    r = MagicMock()
    r.stop_reason = stop_reason
    r.content = content
    return r


def _text(t):
    b = MagicMock(spec=["text", "type"])
    b.text = t
    b.type = "text"
    return b


def _thinking():
    # a real ThinkingBlock has .thinking/.signature and no .text
    b = MagicMock(spec=["thinking", "type"])
    b.thinking = "hmm"
    b.type = "thinking"
    return b


def _tool(name="get_food_log", i="t1"):
    t = MagicMock()
    t.type = "tool_use"
    t.name = name
    t.id = i
    t.input = {"secret_arg": "tok-SECRET-123"}
    return t


@pytest.fixture
def chat(monkeypatch):
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    monkeypatch.setattr(m, "today_str", lambda uid: "2026-10-27")
    saved = []
    monkeypatch.setattr(m, "save_chat_message", lambda *a, **k: saved.append(a))
    monkeypatch.setattr(m, "latest_model", lambda family: "model-x")
    client = TestClient(m.app, raise_server_exceptions=False)
    client.saved = saved
    yield client
    m.app.dependency_overrides.clear()


def test_failing_tool_is_logged_with_name_and_exc_info_and_turn_completes(
    chat, monkeypatch, caplog
):
    def boom(*a, **k):
        raise RuntimeError("garmin exploded")

    monkeypatch.setattr(m, "_execute_garmin_tool", boom)
    client = MagicMock()
    client.messages.create.side_effect = [
        _msg("tool_use", [_tool("get_food_log")]),
        _msg("end_turn", [_text("sorry about that")]),
    ]
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "hi"})
    assert resp.json() == {"response": "sorry about that"}

    warns = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "get_food_log" in r.getMessage()
    ]
    assert warns, "tool failure produced no WARNING record naming the tool"
    assert warns[0].exc_info is not None
    # the tool input must never be logged
    assert all("tok-SECRET-123" not in r.getMessage() for r in caplog.records)

    # the model still receives the same error tool_result
    second_call_messages = client.messages.create.call_args_list[1].kwargs["messages"]
    tool_result = second_call_messages[-1]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "t1"
    assert json.loads(tool_result["content"]) == {"error": "garmin exploded"}


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens"])
def test_thinking_block_first_reply_returns_the_text(chat, monkeypatch, stop_reason):
    client = MagicMock()
    client.messages.create.return_value = _msg(
        stop_reason, [_thinking(), _text("the answer")]
    )
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    resp = chat.post("/chat", json={"message": "q"})
    assert resp.json() == {"response": "the answer"}
    assert [a[1:] for a in chat.saved] == [("user", "q"), ("assistant", "the answer")]


def test_reply_with_no_text_block_returns_empty_string_and_saves_history(chat, monkeypatch):
    client = MagicMock()
    client.messages.create.return_value = _msg("end_turn", [_thinking()])
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    resp = chat.post("/chat", json={"message": "q"})
    assert resp.status_code == 200
    assert resp.json() == {"response": ""}
    assert [a[1:] for a in chat.saved] == [("user", "q"), ("assistant", "")]


def test_chat_reply_extraction_goes_through_first_text(chat, monkeypatch):
    calls = []
    real = m._first_text

    def spy(msg):
        calls.append(msg)
        return real(msg)

    monkeypatch.setattr(m, "_first_text", spy)
    client = MagicMock()
    client.messages.create.return_value = _msg("end_turn", [_text("hi")])
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    resp = chat.post("/chat", json={"message": "q"})
    assert resp.json() == {"response": "hi"}
    assert len(calls) == 1, "/chat must extract the reply with _first_text"
