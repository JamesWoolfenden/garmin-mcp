"""GarminSession must not leave plaintext tokens on disk when __enter__ fails.

__enter__ used to mkdtemp and write every stored token file before calling
client.login. If login (or Garmin(), or a token write) raised, __exit__ never
ran, so the garmin_* dir with the tokens stayed in the temp dir.
"""

import glob
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

import garmin_client

TOKENS = {"oauth1_token.json": "{}", "oauth2_token.json": {"a": 1}}


def _leftovers(base):
    return glob.glob(os.path.join(str(base), "garmin_*"))


@pytest.fixture
def tmp_base(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def _patched(garmin_cls, tokens=TOKENS):
    save = MagicMock()
    cm = (
        patch.object(garmin_client, "load_garmin_tokens", return_value=json.dumps(tokens)),
        patch.object(garmin_client, "save_garmin_tokens", save),
        patch.object(garmin_client, "Garmin", garmin_cls),
    )
    return cm, save


def test_failed_login_removes_tmpdir_and_does_not_save(tmp_base):
    boom = RuntimeError("login failed")
    fake = MagicMock()
    fake.return_value.login.side_effect = boom
    (a, b, c), save = _patched(fake)
    with a, b, c:
        session = garmin_client.GarminSession("u1")
        with pytest.raises(RuntimeError) as ei:
            session.__enter__()
        assert ei.value is boom
        assert _leftovers(tmp_base) == []
        # the chat loop's finally still calls __exit__ on the failed session
        session.__exit__(None, None, None)
    assert _leftovers(tmp_base) == []
    save.assert_not_called()


def test_failed_garmin_construction_removes_tmpdir(tmp_base):
    fake = MagicMock(side_effect=OSError("no client"))
    (a, b, c), save = _patched(fake)
    with a, b, c:
        session = garmin_client.GarminSession("u1")
        with pytest.raises(OSError):
            session.__enter__()
        session.__exit__(None, None, None)
    assert _leftovers(tmp_base) == []
    save.assert_not_called()


def test_failed_token_write_removes_tmpdir(tmp_base):
    # The second token write raises after mkdtemp and one file already written.
    (a, b, c), save = _patched(MagicMock())
    real_write = garmin_client.Path.write_text

    def bad_write(self, *args, **kw):
        if self.name == "oauth2_token.json":
            raise OSError("disk full")
        return real_write(self, *args, **kw)

    with a, b, c, patch.object(garmin_client.Path, "write_text", bad_write):
        session = garmin_client.GarminSession("u1")
        with pytest.raises(OSError, match="disk full"):
            session.__enter__()
        session.__exit__(None, None, None)
    assert _leftovers(tmp_base) == []
    save.assert_not_called()


def test_success_path_still_cleans_up_and_saves_refreshed_tokens(tmp_base):
    fake = MagicMock()

    def login(path):
        # simulate garminconnect refreshing a token file in place
        with open(os.path.join(path, "oauth1_token.json"), "w") as f:
            f.write('{"refreshed": true}')

    fake.return_value.login.side_effect = login
    (a, b, c), save = _patched(fake)
    with a, b, c:
        session = garmin_client.GarminSession("u1")
        client = session.__enter__()
        assert client is fake.return_value
        assert len(_leftovers(tmp_base)) == 1
        session.__exit__(None, None, None)
    assert _leftovers(tmp_base) == []
    save.assert_called_once()
    uid, payload = save.call_args.args
    assert uid == "u1"
    assert json.loads(payload)["oauth1_token.json"] == {"refreshed": True}
