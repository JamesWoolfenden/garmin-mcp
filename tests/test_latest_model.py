"""Model IDs are resolved at runtime so a retired model can't take chat down."""

from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

import backend.main as m


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    m._model_cache.clear()
    monkeypatch.delenv("MODEL_SONNET", raising=False)
    monkeypatch.delenv("MODEL_HAIKU", raising=False)
    yield
    m._model_cache.clear()


def _client(*ids_with_created):
    c = MagicMock()
    c.with_options.return_value = c  # lookup goes through with_options(...)
    c.models.list.return_value = NS(data=[NS(id=i, created_at=t) for i, t in ids_with_created])
    return c


def test_picks_newest_of_family_by_created_at(monkeypatch):
    c = _client(("claude-sonnet-4-5", 1), ("claude-haiku-9", 9), ("claude-sonnet-6", 5), ("claude-sonnet-5-5", 3))
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", c)
    assert m.latest_model("sonnet") == "claude-sonnet-6"
    assert m.latest_model("haiku") == "claude-haiku-9"


def test_lookup_uses_short_timeout_and_no_retries(monkeypatch):
    c = _client(("claude-sonnet-6", 5))
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", c)
    m.latest_model("sonnet")
    c.with_options.assert_called_once_with(timeout=m._MODEL_LOOKUP_TIMEOUT_S, max_retries=0)
    assert m._MODEL_LOOKUP_TIMEOUT_S <= 5.0


def test_caches_lookup(monkeypatch):
    c = _client(("claude-sonnet-6", 5))
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", c)
    m.latest_model("sonnet")
    m.latest_model("sonnet")
    assert c.models.list.call_count == 1


def test_falls_back_when_lookup_fails_and_retries_soon(monkeypatch):
    c = MagicMock()
    c.with_options.return_value = c
    c.models.list.side_effect = RuntimeError("boom")
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", c)
    assert m.latest_model("sonnet") == m._MODEL_FALLBACK["sonnet"]
    # fallback must not be cached for the full TTL
    c.models.list.side_effect = None
    c.models.list.return_value = NS(data=[NS(id="claude-sonnet-6", created_at=5)])
    monkeypatch.setattr(m, "_MODEL_TTL_S", 0)  # expire the short-lived fallback entry
    assert m.latest_model("sonnet") == "claude-sonnet-6"


def test_falls_back_when_family_missing(monkeypatch):
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", _client(("claude-opus-5", 1)))
    assert m.latest_model("sonnet") == m._MODEL_FALLBACK["sonnet"]


def test_env_override_wins(monkeypatch):
    monkeypatch.setenv("MODEL_SONNET", "claude-sonnet-pinned")
    monkeypatch.setattr(m, "ANTHROPIC_CLIENT", _client(("claude-sonnet-6", 5)))
    assert m.latest_model("sonnet") == "claude-sonnet-pinned"


def test_first_text_skips_thinking_block():
    msg = NS(content=[NS(type="thinking"), NS(type="text", text="answer")])
    assert m._first_text(msg) == "answer"
    assert m._first_text(NS(content=[NS(type="thinking")])) == ""
