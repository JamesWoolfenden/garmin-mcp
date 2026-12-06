"""The two PUT token routes must not buffer an unbounded request body.

They used to do `(await request.body()).decode()`, which reads the whole body
into memory before any check. A real Garmin token blob (oauth1 + oauth2 JSON)
is a few KB, so the cap is MAX_TOKEN_UPLOAD_BYTES (64 KiB). The cap is
enforced while reading (Content-Length can be absent or wrong), plus an early
413 on an over-limit Content-Length.
"""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as m

CAP = 64 * 1024
GOOD = json.dumps({"oauth1_token.json": "{}", "oauth2_token.json": {"a": 1}})


def _big_json(n: int) -> bytes:
    """A valid JSON object with a bare-filename key, at least n bytes long."""
    return json.dumps({"oauth1_token.json": "x" * n}).encode()


@pytest.fixture(params=["/garmin/tokens", "/garmin/tokens/upload"])
def put(request):
    """Call the route under test; yields put(**kwargs) -> (response, save mock)."""
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    c = TestClient(m.app, raise_server_exceptions=False)

    def do(**kwargs):
        headers = dict(kwargs.pop("headers", {}))
        headers["X-Upload-Token"] = "t"
        with (
            patch.object(m, "consume_upload_token", return_value="u1"),
            patch.object(m, "save_garmin_tokens") as save,
        ):
            r = c.put(request.param, headers=headers, **kwargs)
        return r, save

    yield do
    m.app.dependency_overrides.clear()


def test_normal_body_still_200(put):
    r, save = put(content=GOOD)
    assert r.status_code == 200
    save.assert_called_once()


def test_body_just_under_cap_still_200(put):
    body = _big_json(CAP - 100)
    assert len(body) < CAP
    r, save = put(content=body)
    assert r.status_code == 200
    save.assert_called_once()


def test_over_cap_content_length_is_413(put):
    r, save = put(content=_big_json(CAP * 4))
    assert r.status_code == 413
    save.assert_not_called()


@pytest.mark.parametrize("path", ["/garmin/tokens", "/garmin/tokens/upload"])
def test_over_cap_without_content_length_is_413_and_stops_reading(path):
    """A chunked body has no Content-Length; it must be cut off near the cap.

    TestClient pre-reads the whole body before the app runs, so it cannot show
    how much the handler consumed. Drive the real app over raw ASGI instead,
    with a receive() that counts the bytes the handler actually pulls.
    """
    import asyncio

    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    chunk = b"x" * 1024
    served = [0]
    sent = []

    async def receive():
        served[0] += len(chunk)
        if served[0] > 100 * 1024 * 1024:  # runaway guard: ~100 MB
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"x-upload-token", b"t"), (b"transfer-encoding", b"chunked")],
        "client": ("testclient", 5000),
        "server": ("testserver", 80),
    }
    try:
        with (
            patch.object(m, "consume_upload_token", return_value="u1"),
            patch.object(m, "save_garmin_tokens") as save,
        ):
            asyncio.run(m.app(scope, receive, send))
    finally:
        m.app.dependency_overrides.clear()
    status = next(s["status"] for s in sent if s["type"] == "http.response.start")
    assert status == 413
    save.assert_not_called()
    # Stopped shortly after the cap, not draining the stream.
    assert served[0] <= CAP + 16 * 1024


def test_lying_small_content_length_with_bigger_body_is_413(put):
    """Content-Length claims 10 bytes but the body is far larger."""
    r, save = put(content=_big_json(CAP * 2), headers={"Content-Length": "10"})
    assert r.status_code == 413
    save.assert_not_called()


def test_invalid_json_still_400(put):
    r, save = put(content=b"{not json")
    assert r.status_code == 400
    save.assert_not_called()


def test_non_utf8_body_is_400_not_500(put):
    r, save = put(content=b'{"a": "\xff\xfe"}')
    assert r.status_code == 400
    save.assert_not_called()
