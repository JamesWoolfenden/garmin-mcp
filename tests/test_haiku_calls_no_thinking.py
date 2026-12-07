"""Haiku calls with tight token budgets must not think, and must tolerate
a sentence before the JSON. Regression for the 'Activity data unavailable'
banner: claude-haiku-5-5 spent the whole max_tokens budget on thinking."""

import json
import logging
from unittest.mock import MagicMock

import pytest

import backend.main as m


def _msg(*blocks):
    msg = MagicMock()
    msg.content = list(blocks)
    return msg


def _text(t):
    return MagicMock(spec=["text"], text=t)


def _thinking():
    return MagicMock(spec=["thinking"], thinking="hmm")


@pytest.fixture
def client(monkeypatch):
    c = MagicMock()
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", c)
    monkeypatch.setattr(m, "latest_model", lambda family: "claude-haiku-test")
    return c


def test_parse_log_turns_thinking_off(client):
    client.messages.create.return_value = _msg(
        _text('{"type":"activity","name":"ride","kcal":450}')
    )
    m.claude_parse_log("45 min ride")
    assert client.messages.create.call_args.kwargs["thinking"] == {"type": "disabled"}


def test_recommend_turns_thinking_off(client):
    client.messages.create.return_value = _msg(
        _text('{"status":"under","recommendation":"Eat more."}')
    )
    out = m.claude_recommend(1000, 500, 2000, [], "15:00")
    assert out["status"] == "under"
    assert client.messages.create.call_args.kwargs["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        'I will combine these into one entry.\n\n{"a": 1}',
        'Note: {not json} then {"a": 1}',
    ],
)
def test_json_from_reply_accepts_preamble_and_fences(raw):
    assert m._json_from_reply(raw) == {"a": 1}


def test_json_from_reply_still_accepts_a_list():
    assert m._json_from_reply('[{"a": 1}]') == [{"a": 1}]


@pytest.mark.parametrize("raw", ["", "Sorry, I cannot estimate that.", '{"a": "unterminated'])
def test_json_from_reply_rejects_garbage_as_jsondecodeerror(raw):
    with pytest.raises(json.JSONDecodeError):
        m._json_from_reply(raw)


def test_parse_log_survives_a_preamble_before_the_json(client):
    client.messages.create.return_value = _msg(
        _thinking(),
        _text('Two items, so one entry.\n{"type":"food","parsed":"lager and crisps","kcal":420}'),
    )
    assert m.claude_parse_log("pint and crisps")["kcal"] == 420


def test_balance_logs_when_the_recommendation_fails(caplog):
    """The 'Activity data unavailable' fallback used to swallow the error silently."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    async def fake_threadpool(fn, *args, **kwargs):
        if fn is m.claude_recommend:
            raise RuntimeError("haiku down")
        return {"status": "on_track", "recommendation": "ok"}

    garmin = {"active_kcal": 300, "steps": 1000, "distance_km": 1.0,
              "active_minutes": 10, "body_battery": {}}
    with (
        patch("backend.main.today_str", return_value="2026-06-16"),
        patch("backend.main.get_food_entries", return_value=[]),
        patch("backend.main.get_profile", return_value={"kcal_target": 2000}),
        patch("backend.main.get_manual_activities", return_value=[]),
        patch("backend.main._fetch_garmin_data",
              new=AsyncMock(return_value=(garmin, [], {}))),
        patch("backend.main.run_in_threadpool", new=fake_threadpool),
        patch("backend.main.latest_model", return_value="claude-haiku-test"),
        caplog.at_level(logging.WARNING, logger=m.logger.name),
    ):
        result = asyncio.run(m._compute_balance("uid", None))
    assert "Activity data unavailable" in result["recommendation"]
    assert any(
        "claude recommend failed" in r.getMessage() and "haiku down" in r.getMessage()
        for r in caplog.records
    )
