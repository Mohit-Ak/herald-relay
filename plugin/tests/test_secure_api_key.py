"""An API key typed in the Herald app is saved by name; the agent never sees it."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from herald_relay import secure_entry, secure_entry_cli

KEY = "sk-test-NEVER-SHOWN-0123456789"


@pytest.fixture
def user(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "hermes").mkdir()
    return tmp_path


def ask(user, name="OPENAI_API_KEY", file="", secret=KEY, cmd=None, extra=None):
    seen = {}

    def wait(home, req, **_):
        seen.update(req)
        return {"answer": secure_entry.seal(req, {"secret": secret, **(extra or {})})}
    out = secure_entry_cli.request(user / "hermes", "api_key", file, name, "OpenAI",
                                   cmd or [sys.executable], wait=wait)
    return out, seen


@pytest.mark.parametrize("name", ["", "PATH", "LD_PRELOAD", "openai_api_key", "API_SERVER_KEY",
                                  "HERALD_TOKEN", "HERMES_API_KEY", "GATEWAY_TOKEN", "A B_KEY", "X_KEY\nY_KEY"])
def test_only_key_settings_can_be_asked_for(user, name):
    out, seen = ask(user, name)
    assert out["error"] == "invalid_request" and not seen


@pytest.mark.parametrize("file", ["/etc/app/.env", "relative/.env", "~/app/main.py", "~/nowhere/.env",
                                  "~/app/../../../etc/.env", "~/.hermes/.env"])
def test_only_a_project_env_file_in_the_home_folder(user, monkeypatch, file):
    monkeypatch.setenv("HOME", str(user))
    (user / ".hermes").mkdir(exist_ok=True)
    out, seen = ask(user, file=file)
    assert out["error"] == "invalid_request" and not seen


def test_a_link_out_of_the_home_folder_is_refused(user, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / ".env"
    outside.write_text("")
    (user / "app" / ".env").symlink_to(outside)
    assert ask(user, file=str(user / "app" / ".env"))[0]["error"] == "invalid_request"


def test_the_signed_request_names_the_key_and_where_it_goes(user, monkeypatch):
    monkeypatch.setattr(secure_entry_cli, "_store", lambda *a, **k: {"saved": True})
    f = user / "app" / ".env"
    _, req = ask(user, file=str(f))
    assert (req["kind"], req["username"], req["label"], req["origin"]) == (
        "api_key", "OPENAI_API_KEY", "OpenAI", f"file://{f.resolve()}")
    assert secure_entry.verify(req)
    for change in ({"username": "OTHER_KEY"}, {"origin": ""}):
        assert not secure_entry.verify({**req, **change})


def test_the_answer_cannot_change_the_name_or_place(user, monkeypatch):
    jobs = []
    monkeypatch.setattr(secure_entry_cli, "_store", lambda h, job, c: jobs.append(job) or {"saved": True})
    out, _ = ask(user, extra={"username": "OTHER_KEY", "file": "/tmp/x"})
    assert jobs == [{"op": "env", "name": "OPENAI_API_KEY", "file": "", "value": KEY}]
    assert KEY not in json.dumps(out) and out["name"] == "OPENAI_API_KEY"


def test_a_key_that_was_not_saved_is_never_called_saved(user, monkeypatch):
    monkeypatch.setattr(secure_entry_cli, "_store", lambda *a, **k: {})
    out, _ = ask(user)
    assert out["ok"] is False and KEY not in json.dumps(out)


HERMES = [p for p in os.environ.get("HERALD_TEST_HERMES", "").split(":") if p]


@pytest.mark.skipif(not HERMES, reason="set HERALD_TEST_HERMES to Hermes interpreters")
@pytest.mark.parametrize("python", HERMES)
def test_real_hermes_saves_it(user, python, monkeypatch):
    monkeypatch.setenv("HOME", str(user))
    own = user / "hermes" / ".env"
    own.write_text("KEEP=1\nOPENAI_API_KEY=old\n")
    out, _ = ask(user, cmd=[python])
    assert out["ok"], out
    text = own.read_text()
    assert KEY in text and "old" not in text and "KEEP=1" in text and KEY not in json.dumps(out)
    f = user / "app" / ".env"
    out, _ = ask(user, name="STRIPE_SECRET_KEY", file=str(f), cmd=[python])
    assert out["ok"], out
    assert f"STRIPE_SECRET_KEY={KEY}" in f.read_text() and "STRIPE" not in own.read_text()
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert ask(user, secret="two words", cmd=[python])[0]["error"] == "not_a_key"
    log = (user / "hermes" / "herald" / "secure-entry" / "audit.log").read_text()
    assert KEY not in log and "OPENAI_API_KEY" in log
