"""Garmin token JSON keys are written as filenames; they must be bare names.

GarminSession.__enter__ used to join every stored key onto its temp dir
unchecked, so a key like '../../escape' wrote outside the temp dir (the
container runs as the owner of /app, so that could overwrite code). Uploads
only checked that the body parsed as JSON.
"""

import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import backend.main as m
import garmin_client

HOSTILE = "../../escape"


def _session_with(tokens: dict, base: str):
    """Enter a real GarminSession whose stored tokens are `tokens`, with the
    temp dir created under `base/a/b` so '../../x' lands inside `base`."""
    nested = os.path.join(base, "a", "b")
    os.makedirs(nested)
    real_mkdtemp = tempfile.mkdtemp

    def fake_mkdtemp(prefix=""):
        return real_mkdtemp(prefix=prefix, dir=nested)

    with (
        patch.object(garmin_client, "load_garmin_tokens", return_value=json.dumps(tokens)),
        patch.object(garmin_client, "save_garmin_tokens"),
        patch.object(garmin_client, "Garmin", MagicMock()),
        patch.object(garmin_client.tempfile, "mkdtemp", fake_mkdtemp),
    ):
        session = garmin_client.GarminSession("u1")
        try:
            session.__enter__()
        finally:
            # temp dir cleanup is a separate concern; just free it here
            session.__exit__(None, None, None)


def test_garmin_session_rejects_traversal_key(tmp_path):
    base = str(tmp_path)
    # tmpdir is base/a/b/garmin_xxx, so '../../escape' resolves to base/escape
    with pytest.raises(ValueError):
        _session_with({HOSTILE: "pwned"}, base)
    assert not os.path.exists(os.path.join(base, "escape"))
    assert not os.path.exists(os.path.join(base, "a", "escape"))


def test_garmin_session_accepts_normal_keys(tmp_path):
    _session_with({"oauth1_token.json": "{}", "oauth2_token.json": {"a": 1}}, str(tmp_path))


@pytest.fixture
def client():
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    yield TestClient(m.app, raise_server_exceptions=False)
    m.app.dependency_overrides.clear()


@pytest.mark.parametrize("bad", [HOSTILE, "/etc/passwd", "a/b.json", "..", "a\\b", ""])
def test_put_tokens_rejects_hostile_key(client, bad):
    with patch.object(m, "save_garmin_tokens") as save:
        r = client.put("/garmin/tokens", content=json.dumps({bad: "x"}))
    assert 400 <= r.status_code < 500
    save.assert_not_called()


def test_put_tokens_rejects_non_object(client):
    with patch.object(m, "save_garmin_tokens") as save:
        r = client.put("/garmin/tokens", content=json.dumps(["x"]))
    assert 400 <= r.status_code < 500
    save.assert_not_called()


def test_put_tokens_accepts_normal(client):
    with patch.object(m, "save_garmin_tokens") as save:
        r = client.put("/garmin/tokens", content=json.dumps({"oauth1_token.json": "{}"}))
    assert r.status_code == 200
    save.assert_called_once()


def test_upload_route_rejects_hostile_key():
    c = TestClient(m.app, raise_server_exceptions=False)
    with (
        patch.object(m, "consume_upload_token", return_value="u1"),
        patch.object(m, "save_garmin_tokens") as save,
    ):
        r = c.put(
            "/garmin/tokens/upload",
            content=json.dumps({HOSTILE: "x"}),
            headers={"X-Upload-Token": "t"},
        )
    assert 400 <= r.status_code < 500
    save.assert_not_called()
