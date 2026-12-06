"""One global request-body cap (MAX_REQUEST_BODY_BYTES, 1 MiB) for the whole app.

Only the two Garmin token PUT routes were capped (64 KiB); every other route
that reads a body (/food, /activity, /log, /chat, /push/*, /profile, the /mcp
mount) buffered whatever it was sent, so one signed-in user could push the
single 512Mi Cloud Run instance out of memory. The cap is a pure ASGI
middleware: early 413 on an over-limit Content-Length, and a streaming count so
a missing or lying Content-Length cannot bypass it.
"""

import asyncio
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.main as m

LIMIT = 1024 * 1024
ORIGIN = "https://fuel.wlfdn.dev"


@pytest.fixture(autouse=True)
def _auth():
    m.app.dependency_overrides[m.current_user] = lambda: "u1"
    yield
    m.app.dependency_overrides.clear()


@pytest.fixture
def client():
    return TestClient(
        m.app,
        raise_server_exceptions=False,
        headers={"content-type": "application/json"},
    )


def _json(n: int, key="text") -> bytes:
    """A JSON object whose serialised size is at least n bytes."""
    return json.dumps({key: "x" * n}).encode()


def test_constant_is_one_mib():
    assert m.MAX_REQUEST_BODY_BYTES == LIMIT


# (path, method, handler sentinel to patch, body factory)
CASES = {
    "food": ("/food", "post", "parse_log_or_502"),
    "chat": ("/chat", "post", "today_str"),
    "unsubscribe": ("/push/unsubscribe", "post", "delete_push_subscription"),
    "profile": ("/profile", "put", "upsert_profile"),
}


@pytest.mark.parametrize("name", list(CASES))
def test_over_limit_content_length_is_413_before_handler(client, name):
    path, method, sentinel = CASES[name]
    body = _json(LIMIT + 10, key="message" if name == "chat" else "text")
    with patch.object(m, sentinel) as handler_reached:
        r = getattr(client, method)(path, content=body)
    assert r.status_code == 413, r.text
    assert r.json() == {"detail": "Request body too large"}
    assert r.headers["content-type"].startswith("application/json")
    handler_reached.assert_not_called()


def test_over_limit_under_api_prefix_is_413(client):
    with patch.object(m, "delete_push_subscription") as handler_reached:
        r = client.post("/api/push/unsubscribe", content=_json(LIMIT + 10))
    assert r.status_code == 413
    handler_reached.assert_not_called()


def test_413_carries_cors_header_for_allowed_origin(client):
    with patch.object(m, "delete_push_subscription"):
        r = client.post(
            "/push/unsubscribe",
            content=_json(LIMIT + 10),
            headers={"Origin": ORIGIN},
        )
    assert r.status_code == 413
    assert r.headers.get("access-control-allow-origin") == ORIGIN


def test_413_has_no_cors_header_for_unknown_origin(client):
    with patch.object(m, "delete_push_subscription"):
        r = client.post(
            "/push/unsubscribe",
            content=_json(LIMIT + 10),
            headers={"Origin": "https://evil.example"},
        )
    assert r.status_code == 413
    assert "access-control-allow-origin" not in r.headers


def test_body_just_under_limit_passes_through_unchanged(client):
    body = _json(LIMIT - 200)
    assert len(body) < LIMIT
    with patch.object(m, "delete_push_subscription") as deleted:
        r = client.post("/push/unsubscribe", content=body)
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    deleted.assert_called_once()


def test_normal_profile_put_still_works(client):
    with patch.object(m, "upsert_profile", return_value={"ok": True}) as up:
        r = client.put("/profile", json={"kcal_target": 2200})
    assert r.status_code == 200
    up.assert_called_once()


def test_get_without_body_is_untouched(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_cors_preflight_is_untouched(client):
    r = client.options(
        "/push/unsubscribe",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ORIGIN


def test_token_routes_keep_their_own_64k_cap_for_mid_size_bodies(client):
    """Between 64 KiB and 1 MiB the 413 must still come from _read_token_body."""
    body = json.dumps({"oauth1_token.json": "x" * (200 * 1024)}).encode()
    with (
        patch.object(m, "consume_upload_token", return_value="u1"),
        patch.object(m, "save_garmin_tokens") as save,
    ):
        r = client.put("/garmin/tokens", content=body, headers={"X-Upload-Token": "t"})
    assert r.status_code == 413
    # not the global middleware's body
    assert r.json() != {"detail": "Request body too large"}
    save.assert_not_called()


# ── raw ASGI: no / lying Content-Length ──────────────────────────────────────


def _scope(path, method="POST", headers=()):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), *headers],
        "client": ("testclient", 5000),
        "server": ("testserver", 80),
    }


def _drive(path, headers, chunk=b"x" * 1024, total_chunks=100 * 1024, method="POST"):
    """Run the real app over raw ASGI with a counting receive(); returns
    (status, response body bytes, bytes served, response header dict)."""
    served = [0]
    sent = []
    n = [0]

    async def receive():
        n[0] += 1
        if n[0] > total_chunks:  # runaway guard (~100 MB)
            return {"type": "http.request", "body": b"", "more_body": False}
        served[0] += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": n[0] < total_chunks}

    async def send(message):
        sent.append(message)

    asyncio.run(m.app(_scope(path, method, headers), receive, send))
    start = next(s for s in sent if s["type"] == "http.response.start")
    body = b"".join(s.get("body", b"") for s in sent if s["type"] == "http.response.body")
    return start["status"], body, served[0], dict(start["headers"])


@pytest.mark.parametrize(
    "path,method,sentinel",
    [
        ("/push/unsubscribe", "POST", "delete_push_subscription"),
        ("/food", "POST", "parse_log_or_502"),
        ("/profile", "PUT", "upsert_profile"),
    ],
)
def test_chunked_over_limit_no_content_length_is_413_and_bounded(path, method, sentinel):
    with patch.object(m, sentinel) as handler_reached:
        status, body, served, _ = _drive(
            path, [(b"transfer-encoding", b"chunked")], method=method
        )
    assert status == 413
    assert json.loads(body) == {"detail": "Request body too large"}
    handler_reached.assert_not_called()
    # limit + one chunk, not the 100 MB runaway
    assert served <= LIMIT + 1024


def test_lying_small_content_length_with_bigger_body_is_413_and_bounded():
    with patch.object(m, "delete_push_subscription") as handler_reached:
        status, _, served, _ = _drive("/push/unsubscribe", [(b"content-length", b"10")])
    assert status == 413
    handler_reached.assert_not_called()
    assert served <= LIMIT + 1024


def test_chunked_under_limit_is_served_whole():
    """A streamed body that stays under the cap reaches the handler intact."""
    chunk = b" " * 1024
    # 100 chunks of 1 KiB of whitespace around a JSON object
    seen = []

    def fake_delete(endpoint, uid):
        seen.append((endpoint, uid))

    served = [0]
    sent = []
    parts = [b'{"endpoint": "e1"'] + [chunk] * 100 + [b"}"]
    it = iter(parts)

    async def receive():
        try:
            p = next(it)
        except StopIteration:
            return {"type": "http.request", "body": b"", "more_body": False}
        served[0] += len(p)
        return {"type": "http.request", "body": p, "more_body": True}

    async def send(message):
        sent.append(message)

    with patch.object(m, "delete_push_subscription", side_effect=fake_delete):
        asyncio.run(
            m.app(
                _scope("/push/unsubscribe", headers=[(b"transfer-encoding", b"chunked")]),
                receive,
                send,
            )
        )
    status = next(s["status"] for s in sent if s["type"] == "http.response.start")
    assert status == 200
    assert seen == [("e1", "u1")]


def test_websocket_and_lifespan_scopes_pass_through():
    """Only http scopes are limited."""
    got = []

    async def inner(scope, receive, send):
        got.append((scope["type"], await receive()))

    mw = m._BodyLimit(inner)

    async def receive():
        return {"type": "websocket.receive", "bytes": b"x" * (LIMIT * 2)}

    asyncio.run(mw({"type": "websocket", "headers": []}, receive, None))
    assert got[0][0] == "websocket"
    assert len(got[0][1]["bytes"]) == LIMIT * 2

# The /mcp mount needs the real mcp library (tests/conftest.py stubs it), so
# its coverage lives in tests_integration/test_mcp_real.py.
