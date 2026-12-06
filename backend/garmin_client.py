"""
Helper to load/save Garmin tokens from the DB and create a Garmin client.

Tokens are stored as a JSON dict mapping filename → file content.
On each use we write to a temp directory, create the Garmin client,
make the API call, then read back any refreshed tokens.
"""

import json
import shutil
import tempfile
from pathlib import Path

from garminconnect import Garmin

from db import load_garmin_tokens, save_garmin_tokens


def validate_token_keys(tokens) -> None:
    """Raise ValueError unless tokens is a dict whose keys are all bare filenames.

    Keys are written as files in a temp dir, so a key such as '../../app/main.py'
    would otherwise write outside it.
    """
    if not isinstance(tokens, dict):
        raise ValueError("tokens must be a JSON object")
    for key in tokens:
        if (
            not isinstance(key, str)
            or key in ("", ".", "..")
            or "\\" in key
            or "\x00" in key
            or Path(key).name != key
        ):
            raise ValueError("invalid token filename")


class GarminSession:
    """Context manager that creates a Garmin client from stored tokens."""

    def __init__(self, user_id: str):
        self.user_id = user_id
        self._tmpdir: str | None = None
        self.client: Garmin | None = None

    def __enter__(self) -> Garmin:
        tokens_json = load_garmin_tokens(self.user_id)
        if not tokens_json:
            raise RuntimeError(
                "No Garmin tokens found for this user. "
                "Run garmin-upload-tokens to set up your Garmin connection."
            )

        tokens = json.loads(tokens_json)
        validate_token_keys(tokens)
        tmpdir = tempfile.mkdtemp(prefix="garmin_")
        try:
            for filename, content in tokens.items():
                (Path(tmpdir) / filename).write_text(
                    content if isinstance(content, str) else json.dumps(content)
                )

            client = Garmin()
            client.login(tmpdir)
        except BaseException:
            # __exit__ never runs when __enter__ raises: remove the plaintext
            # tokens here. self._tmpdir stays None so a later __exit__ is a
            # no-op and does not save half-written tokens over the stored ones.
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise
        self._tmpdir = tmpdir
        self.client = client
        return client

    def __exit__(self, *_):
        if self._tmpdir:
            # Read back tokens (they may have been refreshed)
            updated = {}
            for f in Path(self._tmpdir).iterdir():
                try:
                    updated[f.name] = json.loads(f.read_text())
                except Exception:
                    updated[f.name] = f.read_text()
            if updated:
                save_garmin_tokens(self.user_id, json.dumps(updated))
            shutil.rmtree(self._tmpdir, ignore_errors=True)
