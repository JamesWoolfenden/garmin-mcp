"""The container CMD must not replicate after a failed litestream restore.

If restore fails (bad creds, network) and the CMD carries on anyway, the
container boots on an empty DB and `litestream replicate` pushes it over the
replica that holds the tokens and subscriptions.

These tests run the real CMD string from backend/Dockerfile under sh, with a
stub `litestream` on PATH.
"""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parent.parent / "backend" / "Dockerfile"

STUB = """#!/bin/sh
echo "$1" >> "$STUB_LOG"
if [ "$1" = "restore" ]; then
  exit "$STUB_RESTORE_RC"
fi
exit 0
"""


def _find_sh():
    for cand in (
        shutil.which("sh"),
        "C:/Program Files/Git/bin/sh.exe",
        "C:/Program Files/Git/usr/bin/sh.exe",
    ):
        if cand and Path(cand).exists():
            return cand
    return None


def _cmd_string() -> str:
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("CMD "):
            argv = json.loads(line[len("CMD "):])
            assert argv[:2] == ["/bin/sh", "-c"], argv
            return argv[2]
    raise AssertionError("no CMD line in backend/Dockerfile")


def _run_cmd(tmp_path, restore_rc):
    sh = _find_sh()
    if sh is None:
        pytest.skip("no POSIX sh available (looked on PATH and in Git for Windows)")
    stub = tmp_path / "litestream"
    stub.write_text(STUB, encoding="utf-8", newline="\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    env = dict(os.environ)
    env["PATH"] = str(tmp_path) + os.pathsep + env.get("PATH", "")
    env["STUB_LOG"] = str(log)
    env["STUB_RESTORE_RC"] = str(restore_rc)
    env["PORT"] = "8080"
    proc = subprocess.run(
        [sh, "-c", _cmd_string()], env=env, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text().split() if log.exists() else []
    return proc, calls


def test_failed_restore_does_not_replicate(tmp_path):
    proc, calls = _run_cmd(tmp_path, restore_rc=1)
    assert calls == ["restore"], f"replicate must not run after failed restore: {calls}"
    assert proc.returncode != 0


def test_successful_restore_then_replicates(tmp_path):
    proc, calls = _run_cmd(tmp_path, restore_rc=0)
    assert calls == ["restore", "replicate"], calls
    assert proc.returncode == 0
