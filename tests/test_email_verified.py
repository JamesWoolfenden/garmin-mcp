"""A Firebase ID token only proves email ownership when email_verified is true.

Anyone can register email+password with an address they don't own (Firebase
doesn't verify at sign-up), so an unverified token must never pass the
ALLOWED_EMAILS gate or the access-request flow.
"""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import backend.main as m


def _token(**claims):
    return {"uid": "u1", **claims}


@pytest.fixture
def api(monkeypatch):
    fb = MagicMock()
    monkeypatch.setattr(m, "firebase_auth", fb)
    monkeypatch.setattr(m, "_ALLOWED_EMAILS", set())
    registered = []
    monkeypatch.setattr(m, "register_user", lambda uid, e: registered.append((uid, e)))
    monkeypatch.setattr(m, "get_profile", lambda uid: {"kcal_target": 2000})
    requests = []
    monkeypatch.setattr(
        m, "create_access_request", lambda uid, e: requests.append((uid, e)) or True
    )
    monkeypatch.setattr(m, "ADMIN_UID", "")
    tc = TestClient(m.app, raise_server_exceptions=False)
    tc.fb = fb
    tc.registered = registered
    tc.requests = requests
    yield tc


H = {"Authorization": "Bearer t"}


def test_unverified_token_is_403_on_current_user_routes(api):
    api.fb.verify_id_token.return_value = _token(email="a@x.com", email_verified=False)
    r = api.get("/profile", headers=H)
    assert r.status_code == 403
    assert r.json()["detail"] == "Email not verified"
    assert api.registered == []  # never recorded as a registered user


def test_missing_claim_is_403(api):
    api.fb.verify_id_token.return_value = _token(email="a@x.com")
    r = api.get("/profile", headers=H)
    assert r.status_code == 403
    assert r.json()["detail"] == "Email not verified"


@pytest.mark.parametrize("val", [None, "true", 1, "", 0])
def test_only_literal_true_counts_as_verified(api, val):
    api.fb.verify_id_token.return_value = _token(email="a@x.com", email_verified=val)
    assert api.get("/profile", headers=H).status_code == 403


def test_no_email_claim_is_rejected_even_when_open(api):
    # phone / anonymous sign-in: no verified email, so no identity we can trust
    api.fb.verify_id_token.return_value = _token()
    assert api.get("/profile", headers=H).status_code == 403
    api.fb.verify_id_token.return_value = _token(email_verified=True)
    assert api.get("/profile", headers=H).status_code == 403
    api.fb.verify_id_token.return_value = _token(email="", email_verified=True)
    assert api.get("/profile", headers=H).status_code == 403


def test_unverified_token_is_403_on_access_request(api):
    api.fb.verify_id_token.return_value = _token(email="a@x.com", email_verified=False)
    r = api.post("/access-request", headers=H)
    assert r.status_code == 403
    assert r.json()["detail"] == "Email not verified"
    assert api.requests == []


def test_verified_token_passes_both(api):
    api.fb.verify_id_token.return_value = _token(email="A@x.com", email_verified=True)
    assert api.get("/profile", headers=H).status_code == 200
    assert api.registered == [("u1", "a@x.com")]
    assert api.post("/access-request", headers=H).status_code == 200
    assert api.requests == [("u1", "a@x.com")]


def test_google_style_verified_token_passes(api):
    api.fb.verify_id_token.return_value = {
        "uid": "g1",
        "email": "g@gmail.com",
        "email_verified": True,
        "firebase": {"sign_in_provider": "google.com"},
    }
    assert api.get("/profile", headers=H).status_code == 200


def test_allowlist_still_applies_after_verification(api, monkeypatch):
    monkeypatch.setattr(m, "_ALLOWED_EMAILS", {"ok@x.com"})
    api.fb.verify_id_token.return_value = _token(
        email="other@x.com", email_verified=True
    )
    r = api.get("/profile", headers=H)
    assert r.status_code == 403
    assert r.json()["detail"] == "Access not permitted"
    api.fb.verify_id_token.return_value = _token(email="ok@x.com", email_verified=True)
    assert api.get("/profile", headers=H).status_code == 200


def test_bad_and_missing_tokens_stay_401(api):
    assert api.get("/profile").status_code == 401
    api.fb.verify_id_token.side_effect = ValueError("bad")
    assert api.get("/profile", headers=H).status_code == 401
