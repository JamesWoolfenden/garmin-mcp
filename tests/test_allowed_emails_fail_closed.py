"""An empty or unset ALLOWED_EMAILS must stop backend.main loading (fail closed),
like INTERNAL_SECRET, unless ALLOW_OPEN_ACCESS=1 is set explicitly.

Each case imports backend.main in a fresh subprocess, so the real import-time
path runs and no module state leaks into the rest of the suite.
"""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# argv: ALLOWED_EMAILS value, ALLOW_OPEN_ACCESS value ("" = leave unset), caller email.
# tests.conftest stubs the cloud deps and sets the test env (including the
# opt-out), so drop the opt-out again before the import under test.
SCRIPT = """
import asyncio, json, os, sys
from unittest.mock import MagicMock
sys.path.insert(0, sys.argv[4])
import tests.conftest
os.environ.pop("ALLOW_OPEN_ACCESS", None)
os.environ["ALLOWED_EMAILS"] = sys.argv[1]
if sys.argv[2]:
    os.environ["ALLOW_OPEN_ACCESS"] = sys.argv[2]
import backend.main as m
from fastapi import HTTPException

email = sys.argv[3]
m.firebase_auth = MagicMock()
m.firebase_auth.verify_id_token.return_value = {"uid": "u1", "email": email, "email_verified": True}
m.register_user = lambda uid, e: None
m.get_user_for_mcp_key = lambda h: "u1"
m.get_registered_email = lambda uid: email.lower()  # register_user stores lowercase

req = MagicMock()
req.headers = {"Authorization": "Bearer t"}
try:
    asyncio.run(m.current_user(req))
    cu = 200
except HTTPException as e:
    cu = e.status_code
print(json.dumps({"current_user": cu, "mcp_uid": m._mcp_uid({"X-MCP-Key": "k"})}))
"""


def _load(allowed, open_access="", email="stranger@example.com"):
    return subprocess.run(
        [sys.executable, "-c", SCRIPT, allowed, open_access, email, str(ROOT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_empty_allowed_emails_refuses_to_start():
    proc = _load("")
    assert proc.returncode != 0
    assert "ALLOWED_EMAILS" in proc.stderr


def test_blank_entries_only_refuses_to_start():
    proc = _load(" , ,")
    assert proc.returncode != 0
    assert "ALLOWED_EMAILS" in proc.stderr


def test_listed_email_passes_both_gates():
    proc = _load("a@example.com,b@example.com", email="A@example.com")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"current_user": 200, "mcp_uid": "u1"}


def test_unlisted_email_is_denied_on_current_user_and_mcp_key():
    proc = _load("a@example.com,b@example.com")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"current_user": 403, "mcp_uid": None}


def test_explicit_opt_out_loads_open():
    proc = _load("", open_access="1")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"current_user": 200, "mcp_uid": "u1"}


def test_opt_out_does_not_override_a_non_empty_allowlist():
    """ALLOW_OPEN_ACCESS only skips the startup check; a non-empty list still gates."""
    proc = _load("a@example.com", open_access="1")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"current_user": 403, "mcp_uid": None}


def test_opt_out_only_honours_the_literal_1():
    assert _load("", open_access="0").returncode != 0
