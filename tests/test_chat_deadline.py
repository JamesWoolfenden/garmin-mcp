"""/chat must finish (or give up gracefully) before Firebase Hosting's 60s proxy cut."""

import logging
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m

PROXY_LIMIT_S = 60
_REAL_LATEST_MODEL = m.latest_model  # the `chat` fixture replaces it per test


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


def _tool(i="t1"):
    t = MagicMock()
    t.type = "tool_use"
    t.name = "get_food_log"
    t.id = i
    t.input = {}
    return t


@pytest.fixture
def chat(monkeypatch):
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    monkeypatch.setattr(m, "today_str", lambda uid: "2026-10-27")
    saved = []
    monkeypatch.setattr(m, "save_chat_message", lambda *a, **k: saved.append(a))
    monkeypatch.setattr(m, "_execute_garmin_tool", lambda *a, **k: {"entries": []})
    # latest_model reads the clock too; keep it out of the scripted tick order
    monkeypatch.setattr(m, "latest_model", lambda family: "model-x")
    client =TestClient(m.app, raise_server_exceptions=False)
    client.saved = saved
    yield client
    m.app.dependency_overrides.clear()


def _records(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("chat turn")]


def test_every_create_call_gets_an_explicit_timeout_within_the_proxy_budget(chat, monkeypatch):
    client = MagicMock()
    client.messages.create.side_effect = [
        _msg("tool_use", [_tool("a")]),
        _msg("tool_use", [_tool("b")]),
        _msg("end_turn", [_text("done")]),
    ]
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    resp = chat.post("/chat", json={"message": "hi"})
    assert resp.json() == {"response": "done"}
    calls = client.messages.create.call_args_list
    assert len(calls) == 3
    for c in calls:
        t = c.kwargs.get("timeout")
        assert t is not None, "messages.create called without an explicit timeout"
        # worst case for one call is (1 + retries) attempts of `t` each
        assert t * (1 + m._ANTHROPIC_MAX_RETRIES) < PROXY_LIMIT_S


def _hung_api_client(clock, events, lookup_fails=True):
    """Fake Anthropic client whose every call hangs until its own timeout.

    A call advances the fake clock by the timeout it was given (retries are
    not modelled: the client is configured with max_retries=0) and raises.
    """

    class FakeTimeout(Exception):
        pass

    class Models:
        def __init__(self, opts):
            self.opts = opts

        def list(self, **kw):
            events.append(("models.list", dict(self.opts)))
            clock[0] += self.opts.get("timeout", m._ANTHROPIC_TIMEOUT_S)
            raise FakeTimeout("hung")

    class Messages:
        def create(self, **kw):
            events.append(("create", kw["timeout"], clock[0]))
            clock[0] += kw["timeout"]
            raise FakeTimeout("hung")

    class Client:
        messages = Messages()
        models = Models({})

        def with_options(self, **opts):
            c = Client()
            c.models = Models(opts)
            return c

    return Client(), FakeTimeout


@pytest.fixture
def real_latest_model(monkeypatch):
    monkeypatch.setattr(m, "latest_model", _REAL_LATEST_MODEL)
    m._model_cache.clear()
    monkeypatch.delenv("MODEL_SONNET", raising=False)
    yield
    m._model_cache.clear()


def test_cold_cache_hung_model_lookup_is_bounded_and_stays_inside_the_deadline(
    chat, real_latest_model, monkeypatch, caplog
):
    clock = [0.0]
    events = []
    client, FakeTimeout = _hung_api_client(clock, events)
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    monkeypatch.setattr(m.anthropic, "APITimeoutError", FakeTimeout, raising=False)
    monkeypatch.setattr(
        m, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "hi"})
    assert "too long" in resp.json()["response"]
    # the lookup used the small timeout and no retries ...
    (kind, opts), create = events
    assert kind == "models.list"
    assert opts == {"timeout": m._MODEL_LOOKUP_TIMEOUT_S, "max_retries": 0}
    # ... so the whole turn (lookup + one hung create) fits the deadline
    assert clock[0] <= m._CHAT_DEADLINE_S < PROXY_LIMIT_S
    assert clock[0] == m._MODEL_LOOKUP_TIMEOUT_S + m._ANTHROPIC_TIMEOUT_S


def test_model_lookup_time_is_taken_out_of_the_create_budget(
    chat, real_latest_model, monkeypatch
):
    """latest_model runs BEFORE the per-call timeout is computed."""
    clock = [0.0]
    events = []
    client, FakeTimeout = _hung_api_client(clock, events)
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    monkeypatch.setattr(m.anthropic, "APITimeoutError", FakeTimeout, raising=False)
    monkeypatch.setattr(
        m, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    # pretend the lookup eats 30s of the 50s budget (20s left)
    monkeypatch.setattr(m, "_MODEL_LOOKUP_TIMEOUT_S", 30.0)
    chat.post("/chat", json={"message": "hi"})
    assert [e[0] for e in events] == ["models.list", "create"]
    _, create_timeout, clock_at_create = events[1]
    assert clock_at_create == 30.0
    assert create_timeout == m._CHAT_DEADLINE_S - 30.0  # not the full 25s
    assert clock[0] <= m._CHAT_DEADLINE_S


def test_lookup_that_leaves_too_little_budget_skips_the_create_call(
    chat, real_latest_model, monkeypatch
):
    clock = [0.0]
    events = []
    client, FakeTimeout = _hung_api_client(clock, events)
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    monkeypatch.setattr(m.anthropic, "APITimeoutError", FakeTimeout, raising=False)
    monkeypatch.setattr(
        m, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    monkeypatch.setattr(m, "_MODEL_LOOKUP_TIMEOUT_S", 45.0)  # leaves 5s < min round
    resp = chat.post("/chat", json={"message": "hi"})
    assert "too long" in resp.json()["response"]
    assert [e[0] for e in events] == ["models.list"]


def test_budget_spent_stops_with_graceful_message_and_saves_nothing(chat, monkeypatch, caplog):
    client = MagicMock()
    client.messages.create.side_effect = [_msg("tool_use", [_tool()])]
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)

    # Fake clock: `started` read at 0, round 1's budget check at 1s, then every
    # later read is 1000s on, so the budget is spent after round 1's tool calls.
    ticks = iter([0.0, 1.0])

    def fake_monotonic():
        return next(ticks, 1000.0)

    # Replace only backend.main's `time` (not the global module, which asyncio uses)
    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=fake_monotonic, time=time.time))
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "big question"})
    assert resp.status_code == 200
    body = resp.json()
    assert "too long" in body["response"]
    # no second round was attempted after the budget was spent
    assert client.messages.create.call_count == 1
    assert chat.saved == []
    (line,) = _records(caplog)
    assert "outcome=timeout" in line


def test_second_round_not_started_when_remaining_budget_too_small(chat, monkeypatch, caplog):
    client = MagicMock()
    client.messages.create.side_effect = [
        _msg("tool_use", [_tool()]),
        _msg("end_turn", [_text("should not be reached")]),
    ]
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    # reads: started=0, round-1 remaining check=1, round-2 check=deadline-1, finally...
    seq = iter([0.0, 1.0, m._CHAT_DEADLINE_S - 1.0])
    fake = SimpleNamespace(
        monotonic=lambda: next(seq, m._CHAT_DEADLINE_S - 1.0), time=time.time
    )
    monkeypatch.setattr(m, "time", fake)
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "q"})
    assert "too long" in resp.json()["response"]
    assert client.messages.create.call_count == 1
    assert chat.saved == []
    assert "outcome=timeout" in _records(caplog)[0]


def test_normal_one_round_turn_unchanged(chat, monkeypatch, caplog):
    client = MagicMock()
    client.messages.create.return_value = _msg("end_turn", [_text("hi")])
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "hello"})
    assert resp.json() == {"response": "hi"}
    assert [a[1:] for a in chat.saved] == [("user", "hello"), ("assistant", "hi")]
    assert "outcome=ok rounds=1" in _records(caplog)[0]


def test_sdk_timeout_exception_is_graceful_and_logged(chat, monkeypatch, caplog):
    class FakeTimeout(Exception):
        pass

    monkeypatch.setattr(m.anthropic, "APITimeoutError", FakeTimeout, raising=False)
    client = MagicMock()
    client.messages.create.side_effect = FakeTimeout("Request timed out.")
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", client)
    with caplog.at_level(logging.INFO, logger=m.logger.name):
        resp = chat.post("/chat", json={"message": "hello"})
    assert resp.status_code == 200
    assert "too long" in resp.json()["response"]
    assert chat.saved == []
    assert "outcome=timeout" in _records(caplog)[0]


def test_client_is_built_with_explicit_timeout_and_retries(monkeypatch):
    """Build the client the way main.py does, via the module constants."""
    assert 0 < m._ANTHROPIC_TIMEOUT_S < PROXY_LIMIT_S
    # The SDK sleeps the full Retry-After between retries, outside any timeout.
    assert m._ANTHROPIC_MAX_RETRIES == 0
    assert m._MODEL_LOOKUP_TIMEOUT_S <= 5.0
    assert m._CHAT_DEADLINE_S < PROXY_LIMIT_S
    ctor = m.anthropic.Anthropic
    assert ctor.call_args.kwargs["timeout"] == m._ANTHROPIC_TIMEOUT_S
    assert ctor.call_args.kwargs["max_retries"] == m._ANTHROPIC_MAX_RETRIES
