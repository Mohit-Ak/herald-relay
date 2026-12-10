"""A new user's computer: Hermes never configured, or not installed at all.

`herald-tunnel setup` used to stop with "no API_SERVER_KEY" on both. It must
now carry a never-configured Hermes through to a pairing code, say exactly
what is missing, and never install Hermes or print a key by itself.
"""
import argparse
import io
import json
import stat
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_setup, onboard, tunnel_cli  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_screen import hermes  # noqa: E402,F401  a fake local Hermes

RELAY = "https://relay.example"
FRESH = {"has_model_credentials": False, "model": "", "multiplex": False, "can_create": True,
         "profiles": [], "default_used": False}
READY = dict(FRESH, has_model_credentials=True, model="some-model", multiplex=True)


def _args(**kw):
    base = dict(relay_url=RELAY, label="box", new_token=False, no_systemd=True, yes=False,
                dry_run=False, no_qr=True)
    base.update(kw)
    return argparse.Namespace(**base)


class _World:
    """A fake computer: what is installed, what runs, what setup did to it."""

    def __init__(self, monkeypatch, home, *, hermes_version="1.0.0", gateway="down",
                 state=None, tty=False, answers=()):
        self.home = home
        self.gateway = gateway
        self.state = dict(FRESH if state is None else state)
        self.calls: list[list[str]] = []
        self.started = []
        self.registered = 0
        hermes_obj = None if hermes_version is None else onboard.Hermes(
            "/x/bin/hermes", onboard.parse_version(hermes_version))
        monkeypatch.setattr(tunnel_cli, "HERMES_HOME", home)
        monkeypatch.setattr(onboard, "find_hermes", lambda **kw: hermes_obj)
        monkeypatch.setattr(onboard, "support_policy", lambda relay: dict(onboard.POLICY_FALLBACK))
        monkeypatch.setattr(onboard, "gateway_state", lambda url, key, **kw: (
            self.gateway if key or self.gateway == "down" else "no_api"))
        monkeypatch.setattr(onboard, "read_state", lambda cmd, home, **kw: dict(self.state))
        monkeypatch.setattr(onboard, "wait_for_gateway", lambda url, key, **kw: self.gateway)
        monkeypatch.setattr(tunnel_cli, "_hermes_command", lambda: ["/x/python"])
        monkeypatch.setattr(tunnel_cli, "_move_before_setup", lambda args: False)
        monkeypatch.setattr(tunnel_cli, "_install_skills", lambda: None)
        monkeypatch.setattr(tunnel_cli, "_tunnel_running", lambda: False)

        def start(h, hermes_home, **kw):
            self.started.append(h.launcher)
            self.gateway = "ok"
            return "background"
        monkeypatch.setattr(onboard, "start_gateway", start)

        def hermes_run(h, *argv, timeout=180):
            self.calls.append(list(argv))
            if argv[:2] == ("config", "set"):
                self.state["multiplex"] = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        monkeypatch.setattr(tunnel_cli, "_hermes_run", hermes_run)

        def register(relay_url, label):
            self.registered += 1
            return "devtok-1"
        monkeypatch.setattr(tunnel_cli, "_register_device", register)

        class _In(io.StringIO):
            def isatty(self_inner):
                return tty
        monkeypatch.setattr(sys, "stdin", _In("".join(a + "\n" for a in answers)))

    def setup(self, **kw):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = tunnel_cli.cmd_setup(_args(**kw))
        return rc, out.getvalue(), err.getvalue()


# ── S3: no Hermes ────────────────────────────────────────────────────────────

def test_no_hermes_explains_in_one_screen_and_changes_nothing(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    w = _World(monkeypatch, home, hermes_version=None)
    rc, out, err = w.setup(yes=True)
    assert rc == 3
    assert "Hermes isn't installed for this user" in err
    assert onboard.HERMES_INSTALL in err                 # the exact official command
    assert "hermes model" in err and "herald-tunnel setup" in err  # then how to resume
    assert "not affiliated" in err
    assert len(err.splitlines()) <= 24                   # one screen
    assert w.registered == 0 and not w.started
    assert not (home / ".env").exists() and not (home / "config.yaml").exists()


def test_no_hermes_with_leftover_files_names_the_partial_install(tmp_path):
    (tmp_path / "hermes-agent").mkdir()
    assert "stopped half way" in onboard.no_hermes_screen(tmp_path)
    assert "another user" in onboard.no_hermes_screen(tmp_path, port_answers=True)


def test_setup_never_runs_an_installer():
    """The Bridge names Hermes' installer; it must not download or run it."""
    src = (Path(onboard.__file__).read_text() + Path(tunnel_cli.__file__).read_text())
    assert "install.sh | bash" in src
    for line in src.splitlines():
        if "install.sh" in line:
            assert "subprocess" not in line and "urlopen" not in line


def test_old_hermes_is_refused_with_the_fix(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, hermes_version="0.19.4")
    rc, out, err = w.setup(yes=True)
    assert rc == 4 and "0.19.4 is too old" in err and "hermes update" in err
    assert w.registered == 0 and not (tmp_path / ".env").exists()


def test_backend_can_raise_minimum_without_minting_a_key(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, hermes_version='0.22.7')
    monkeypatch.setattr(onboard, 'support_policy', lambda relay: {
        'latest_stable': '1.0.0', 'minimum_supported': '0.23.0',
        'bootstrap_enabled': False})
    rc, out, err = w.setup(yes=True)
    assert rc == 4 and 'needs 0.23.0 or newer' in err
    assert w.registered == 0 and not (tmp_path / '.env').exists()


def test_newer_hermes_than_tested_only_notes_it(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, hermes_version="3.1.0", gateway="ok", state=READY)
    onboard.mint_api_key(tmp_path)
    rc, out, _ = w.setup()
    assert rc == 0 and "tested up to Hermes" in out and "herald://connect" in out


# ── S2: Hermes installed, never configured ───────────────────────────────────

def test_fresh_hermes_ends_with_the_pairing_code_and_names_the_model_gap(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path)
    rc, out, err = w.setup(yes=True)
    assert rc == 0, err
    key = onboard.read_api_key(tmp_path)
    assert len(key) == 64
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    assert w.calls == [["config", "set", "gateway.multiplex_profiles", "true"]]
    assert w.started == ["/x/bin/hermes"]
    # The pairing link is the only place the key appears.
    link = next(ln.strip() for ln in out.splitlines() if ln.strip().startswith("herald://"))
    q = parse_qs(urlparse(link).query)
    assert q["url"] == [f"{RELAY}/hermes/d/devtok-1"] and q["key"] == [key] and q["profile"] == ["default"]
    assert out.count(key) == 1 and key not in err
    assert "devtok-1" not in out.replace(link, "")
    assert "No agent yet: create one from the phone" in out
    assert out.index("herald://connect") < out.index("No agent yet")
    log = (tmp_path / "herald" / "setup.log").read_text()
    assert "next_step=create_agent" in log and key not in log and "devtok-1" not in log


def test_model_but_no_agent_says_create_one_from_the_phone(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, state=dict(FRESH, has_model_credentials=True))
    rc, out, _ = w.setup(yes=True)
    assert rc == 0 and "No agent yet: create one from the phone" in out


def test_setup_is_idempotent(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path)
    w.setup(yes=True)
    key, env = onboard.read_api_key(tmp_path), (tmp_path / ".env").read_text()
    w.calls.clear()
    w.started.clear()
    rc, out, _ = w.setup(yes=True)
    assert rc == 0
    assert onboard.read_api_key(tmp_path) == key and (tmp_path / ".env").read_text() == env
    assert w.registered == 1 and "device token: kept" in out
    assert w.calls == [] and w.started == []          # nothing set or started twice
    assert "herald://connect" in out


def test_without_a_terminal_and_without_yes_nothing_is_changed(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, tty=False)
    rc, out, err = w.setup()
    assert rc == 1 and "herald-tunnel setup --yes" in err
    assert not (tmp_path / ".env").exists() and w.registered == 0 and not w.started


def test_at_a_terminal_each_change_is_asked(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, tty=True, answers=["y", "n", "n"])
    rc, out, _ = w.setup()
    assert rc == 0
    assert out.count("[Y/n]") == 3
    assert w.calls == [] and "left off: agents can't be created from the phone" in out
    assert not w.started and "Hermes' gateway is not running" in out
    assert "herald://connect" in out                  # still ends with the code


def test_dry_run_writes_nothing_and_registers_nothing(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path)
    before = sorted(p.name for p in tmp_path.iterdir())
    rc, out, _ = w.setup(dry_run=True)
    assert rc == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert w.registered == 0 and not w.started and w.calls == []
    for line in ("would write: API_SERVER_KEY", "would run: hermes config set",
                 "would start Hermes' gateway", "would register: this computer",
                 "would show: the pairing QR code", "Nothing was changed"):
        assert line in out
    assert "herald://" not in out


def test_a_running_gateway_is_never_restarted_unattended(monkeypatch, tmp_path):
    """New key on a live gateway: say so, do not restart it from a pipe or with --yes."""
    w = _World(monkeypatch, tmp_path, gateway="key_refused", state=READY)
    rc, out, _ = w.setup(yes=True)
    assert rc == 0 and "One more step: Hermes' gateway must restart" in out
    assert not w.started and ["gateway", "restart"] not in w.calls
    assert "herald://connect" in out


def test_existing_key_is_never_rotated(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("OPENROUTER_API_KEY=sk-keep\nAPI_SERVER_KEY='abcdefghijklmnop1234'\n")
    onboard.mint_api_key(tmp_path)
    assert onboard.read_api_key(tmp_path) == "abcdefghijklmnop1234"
    assert "OPENROUTER_API_KEY=sk-keep" in (tmp_path / ".env").read_text()


def test_blank_key_is_replaced_and_other_lines_kept(tmp_path):
    (tmp_path / ".env").write_text("# c\nFOO=bar\nAPI_SERVER_KEY=\n")
    onboard.mint_api_key(tmp_path)
    text = (tmp_path / ".env").read_text()
    assert "FOO=bar" in text and text.count("API_SERVER_KEY=") == 1
    assert len(onboard.read_api_key(tmp_path)) == 64
    assert not list(tmp_path.glob(".env.herald-*"))


def test_relay_unreachable_stops_with_a_plain_message(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, gateway="ok", state=READY)
    onboard.mint_api_key(tmp_path)

    def boom(relay_url, label):
        raise OSError("no route")
    monkeypatch.setattr(tunnel_cli, "_register_device", boom)
    rc, out, err = w.setup()
    assert rc == 1 and "could not reach the relay" in err and "HTTPS_PROXY" in err
    assert not (tmp_path / "config.yaml").exists()


# ── S1: the control ──────────────────────────────────────────────────────────

def test_configured_hermes_changes_nothing_and_shows_the_code(monkeypatch, tmp_path):
    w = _World(monkeypatch, tmp_path, gateway="ok",
               state=dict(READY, profiles=["work"], default_used=True))
    (tmp_path / ".env").write_text("API_SERVER_KEY=abcdefghijklmnop1234\n")
    rc, out, err = w.setup()                           # no --yes, no terminal
    assert rc == 0, err
    assert (tmp_path / ".env").read_text() == "API_SERVER_KEY=abcdefghijklmnop1234\n"
    assert w.calls == [] and not w.started
    assert "herald://connect" in out and "Ready: pair the phone and talk." in out


# ── S4: where Hermes hides ───────────────────────────────────────────────────

@pytest.mark.parametrize("where", [
    ".local/bin/hermes",
    ".local/share/pipx/venvs/hermes-agent/bin/hermes",
    ".local/share/uv/tools/hermes-agent/bin/hermes",
    ".hermes/hermes-agent/venv/bin/hermes",
])
def test_hermes_is_found_off_path(monkeypatch, tmp_path, where):
    launcher = tmp_path / where
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\necho 'Hermes Agent v0.23.4 (2026.11.1)'\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("HERMES_BIN", raising=False)
    monkeypatch.setattr(onboard.shutil, "which", lambda name: None)
    found = onboard.find_hermes(home=tmp_path)
    assert found is not None and found.launcher == str(launcher) and found.version == (0, 23, 4)
    assert not found.too_old and not found.newer_than_tested


def test_a_broken_launcher_is_skipped(monkeypatch, tmp_path):
    bad = tmp_path / ".local/bin/hermes"
    bad.parent.mkdir(parents=True)
    bad.write_text("#!/bin/sh\nexit 127\n")
    bad.chmod(0o755)
    monkeypatch.delenv("HERMES_BIN", raising=False)
    monkeypatch.setattr(onboard.shutil, "which", lambda name: None)
    assert onboard.find_hermes(home=tmp_path) is None


def test_hermes_bin_names_an_unusual_install(monkeypatch, tmp_path):
    odd = tmp_path / "opt/h"
    odd.parent.mkdir(parents=True)
    odd.write_text("#!/bin/sh\necho 'hermes 0.19.0'\n")
    odd.chmod(0o755)
    monkeypatch.setenv("HERMES_BIN", str(odd))
    found = onboard.find_hermes(home=tmp_path)
    assert found.launcher == str(odd) and found.too_old


# ── next step, doctor, pair ──────────────────────────────────────────────────

H = onboard.Hermes("/x/hermes", (1, 0, 0))
KEY = "k" * 64


@pytest.mark.parametrize("kw,want", [
    (dict(hermes=None, key="", gateway="down", state={}), "install_hermes"),
    (dict(hermes=onboard.Hermes("/x", (0, 1, 0)), key="", gateway="down", state={}), "update_hermes"),
    (dict(hermes=H, key="", gateway="down", state=FRESH), "run_setup"),
    (dict(hermes=H, key=KEY, gateway="down", state=FRESH), "start_gateway"),
    (dict(hermes=H, key=KEY, gateway="key_refused", state=FRESH), "restart_gateway"),
    (dict(hermes=H, key=KEY, gateway="ok", state=FRESH), "configure_model"),
    (dict(hermes=H, key=KEY, gateway="ok", state=dict(FRESH, has_model_credentials=True,
                                                      multiplex=True)), "create_agent"),
    (dict(hermes=H, key=KEY, gateway="ok", state=dict(READY, default_used=True)), "ready"),
    (dict(hermes=H, key=KEY, gateway="ok", state=dict(READY, profiles=["a"])), "ready"),
    # An older Hermes that can't answer is "unknown", never "no model".
    (dict(hermes=H, key=KEY, gateway="ok", state={}), "ready"),
])
def test_next_step(kw, want):
    assert onboard.next_step(**kw) == want
    assert want in onboard.STEP_TEXT


def test_doctor_lines(monkeypatch, tmp_path, capsys):
    w = _World(monkeypatch, tmp_path, gateway="ok")
    onboard.mint_api_key(tmp_path)
    rc = tunnel_cli.cmd_doctor(argparse.Namespace(json=False))
    out = capsys.readouterr().out
    assert rc == 1
    assert "--  Model: none configured" in out and "OK  Hermes: 1.0.0" in out
    assert out.rstrip().endswith("phone sign-in is not yet available).")
    assert onboard.read_api_key(tmp_path) not in out
    w.state.update(has_model_credentials=True, multiplex=True)
    assert tunnel_cli.cmd_doctor(argparse.Namespace(json=True)) == 1
    assert json.loads(capsys.readouterr().out)["next_step"] == "create_agent"
    w.state.update(default_used=True)
    assert tunnel_cli.cmd_doctor(argparse.Namespace(json=False)) == 0


def test_pair_needs_setup_first(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tunnel_cli, "HERMES_HOME", tmp_path)
    assert tunnel_cli.cmd_pair(argparse.Namespace(no_qr=True)) == 1
    assert "herald-tunnel setup" in capsys.readouterr().err


def test_qr_renders_the_link():
    link = onboard.pairing_link(RELAY, "tok", "k" * 64, host="box.local")
    assert link.endswith("&host=box.local") and "%2Fhermes%2Fd%2Ftok" in link
    art = onboard.render_qr(link)
    assert art.count("\n") > 20 and "█" in art


def test_gateway_state():
    def answers(health, models):
        return lambda url, key="", timeout=6: models if url.endswith("/v1/models") else health
    assert onboard.gateway_state("http://h", "k", status=answers(0, 0)) == "down"
    assert onboard.gateway_state("http://h", "k", status=answers(200, 200)) == "ok"
    assert onboard.gateway_state("http://h", "k", status=answers(200, 401)) == "key_refused"
    assert onboard.gateway_state("http://h", "k", status=answers(200, 404)) == "no_api"
    assert onboard.gateway_state("http://h", "", status=answers(200, 200)) == "no_api"


# ── the app's probe: /_herald/capabilities ───────────────────────────────────

def _probe(hermes, tmp_path, key="default-key", path="/_herald/capabilities", method="GET"):  # noqa: F811
    return local_setup.handle(method, path, {"Authorization": f"Bearer {key}"} if key else {},
                              None, hermes_url=hermes, hermes_home=tmp_path,
                              hermes_python=[sys.executable])


def test_capabilities_is_a_local_door():
    assert is_local_door("/_herald/capabilities")
    assert is_local_door("/p/work/_herald/capabilities")
    assert not local_setup.matches("/_herald/capabilities/x")


@pytest.mark.parametrize("key", [None, "wrong"])
async def test_capabilities_needs_the_agent_key(hermes, tmp_path, monkeypatch, key):  # noqa: F811
    monkeypatch.setattr(onboard, "read_state", lambda *a, **kw: pytest.fail("ran before auth"))
    status, data = await _probe(hermes, tmp_path, key)
    assert status == 401 and data["error"] == "agent_key_required"


async def test_capabilities_states(hermes, tmp_path, monkeypatch):  # noqa: F811
    state = dict(FRESH, multiplex=True)
    monkeypatch.setattr(onboard, "read_state", lambda *a, **kw: dict(state))
    monkeypatch.setattr(onboard, "find_hermes", lambda **kw: H)
    status, data = await _probe(hermes, tmp_path)
    assert status == 200
    assert data["supported"] is True and data["hermes_version"] == "1.0.0"
    assert data["bridge_version"] and data["profiles_door"] is True
    assert data["has_model_credentials"] is False and data["next_step"] == "create_agent"
    assert "fix_command" not in data
    assert data["can_create_agent"] is True and data["agents"] == 0 and data["first_agent"] is True

    state.update(has_model_credentials=True, model="m")
    status, data = await _probe(hermes, tmp_path)
    assert data["next_step"] == "create_agent" and "fix_command" not in data

    state.update(default_used=True)
    assert (await _probe(hermes, tmp_path))[1]["next_step"] == "ready"

    # Hermes can't create profiles here: never send the phone to "create an agent".
    state.update(default_used=False, multiplex=False)
    data = (await _probe(hermes, tmp_path))[1]
    assert data["can_create_agent"] is False and data["first_agent"] is False
    assert data["next_step"] == "ready"

    # An old Hermes without the check: unknown, never "no model".
    state.clear()
    data = (await _probe(hermes, tmp_path))[1]
    assert data["has_model_credentials"] is None and data["next_step"] == "ready"
    assert (await _probe(hermes, tmp_path, method="POST"))[0] == 405


async def test_capabilities_for_a_named_agent_shows_only_that_agent(hermes, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "profiles" / "work").mkdir(parents=True)
    seen = {}

    def read(cmd, home, named=False, **kw):
        seen.update(home=home, named=named)
        return {"has_model_credentials": False, "model": ""}
    monkeypatch.setattr(onboard, "read_state", read)
    monkeypatch.setattr(onboard, "find_hermes", lambda **kw: H)
    status, data = await _probe(hermes, tmp_path, key="work-key", path="/p/work/_herald/capabilities")
    assert status == 200 and seen == {"home": tmp_path / "profiles" / "work", "named": True}
    assert data["next_step"] == "configure_model"
    assert data["fix_command"] == "hermes -p work model"
    assert not {"agents", "can_create_agent", "first_agent", "profiles_door"} & set(data)
    assert (await _probe(hermes, tmp_path, path="/p/work/_herald/capabilities"))[0] == 401


def test_answer_never_carries_secrets_or_paths():
    data = local_setup.describe(
        {"has_model_credentials": True, "model": "m", "profiles": ["a"], "can_create": True,
         "multiplex": True, "default_used": True, "api_key": "sk-secret", "base_url": "http://x"},
        named=False, hermes_version="1.0.0")
    assert "sk-secret" not in json.dumps(data) and "http://x" not in json.dumps(data)
    assert set(data) == {"supported", "bridge_version", "hermes_version", "has_model_credentials",
                         "model", "profiles_door", "can_create_agent", "agents", "first_agent",
                         "next_step"}


# ── the Hermes-side helper, against a fake Hermes ────────────────────────────

def test_state_helper_reads_only_and_survives_an_unknown_hermes(tmp_path):
    """Run with a plain interpreter: no hermes_cli importable = everything unknown/false."""
    (tmp_path / "profiles" / "work").mkdir(parents=True)
    (tmp_path / "profiles" / ".deleted").mkdir()
    (tmp_path / "SOUL.md").write_text("<!-- template -->\n\n")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    state = onboard.read_state([sys.executable, "-I", "-S"], tmp_path)
    assert state == {"has_model_credentials": None, "model": "", "multiplex": False,
                     "can_create": False, "profiles": ["work"], "default_used": False}
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before
    (tmp_path / "SOUL.md").write_text("You are Ada.\n")
    assert onboard.read_state([sys.executable, "-I", "-S"], tmp_path)["default_used"] is True
    assert onboard.read_state([], tmp_path) == {}


# ── agents created from the phone must be able to answer (Hermes 1.0) ────────

def _fake_hermes(monkeypatch, root, source_cfg, *, seed_runs=True):
    """Just enough of Hermes for profile_create_helper.seed_model."""
    import types

    import yaml
    (root / "config.yaml").write_text(yaml.safe_dump(source_cfg))
    calls = []

    def _seed_model_config(profile_dir):
        calls.append(profile_dir)
        if (profile_dir / "config.yaml").exists() or not seed_runs:
            return  # Hermes: an existing file is left alone
        (profile_dir / "config.yaml").write_text(yaml.safe_dump({"model": source_cfg.get("model")}))

    mods = {
        "hermes_cli": types.ModuleType("hermes_cli"),
        "hermes_cli.profiles": types.SimpleNamespace(_seed_model_config=_seed_model_config),
        "hermes_constants": types.SimpleNamespace(get_hermes_home=lambda: root),
        "hermes_cli.config": types.SimpleNamespace(
            read_user_config_raw=lambda path: yaml.safe_load(Path(path).read_text()) or {},
            atomic_config_write=lambda path, data: Path(path).write_text(yaml.safe_dump(data))),
        "hermes_cli.profile_model_seed": types.SimpleNamespace(
            launch_model_seed=lambda cfg: {"model": cfg["model"]} if cfg.get("model") else {}),
    }
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return calls


def test_new_agent_gets_the_model_when_hermes_already_wrote_its_config(monkeypatch, tmp_path):
    """Hermes 1.0 writes the profile's config.yaml (default plugins) before the
    Bridge seeds the model; its own seed then skips. Seen live: every agent
    created from the phone answered "has no model provider set"."""
    import yaml

    from herald_relay import profile_create_helper
    model = {"default": "m", "provider": "custom", "base_url": "http://x/v1"}
    _fake_hermes(monkeypatch, tmp_path, {"model": model, "gateway": {"multiplex_profiles": True}})
    prof = tmp_path / "profiles" / "ada"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["google"]}}))
    profile_create_helper.seed_model(prof)
    cfg = yaml.safe_load((prof / "config.yaml").read_text())
    assert cfg == {"plugins": {"enabled": ["google"]}, "model": model}   # added, nothing replaced
    # and never the parent's gateway settings
    assert "gateway" not in cfg


def test_seed_keeps_a_model_the_profile_already_has(monkeypatch, tmp_path):
    import yaml

    from herald_relay import profile_create_helper
    _fake_hermes(monkeypatch, tmp_path, {"model": {"default": "parent"}})
    prof = tmp_path / "profiles" / "ada"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "own"}}))
    profile_create_helper.seed_model(prof)
    assert yaml.safe_load((prof / "config.yaml").read_text()) == {"model": {"default": "own"}}


def test_seed_on_older_hermes_still_uses_hermes_own_seed(monkeypatch, tmp_path):
    import yaml

    from herald_relay import profile_create_helper
    calls = _fake_hermes(monkeypatch, tmp_path, {"model": {"default": "parent"}})
    monkeypatch.delitem(sys.modules, "hermes_cli.profile_model_seed")
    monkeypatch.setitem(sys.modules, "hermes_cli.profile_model_seed", None)   # import fails
    prof = tmp_path / "profiles" / "ada"
    prof.mkdir(parents=True)
    profile_create_helper.seed_model(prof)
    assert calls == [prof]
    assert yaml.safe_load((prof / "config.yaml").read_text()) == {"model": {"default": "parent"}}


def test_seed_never_fails_creation_without_a_parent_model(monkeypatch, tmp_path):
    from herald_relay import profile_create_helper
    _fake_hermes(monkeypatch, tmp_path, {"gateway": {}})
    prof = tmp_path / "profiles" / "ada"
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text("plugins: {}\n")
    profile_create_helper.seed_model(prof)
    assert (prof / "config.yaml").read_text() == "plugins: {}\n"


def test_finds_uv_tool_and_explicit_off_path_venv_without_touching_them(monkeypatch, tmp_path):
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    monkeypatch.delenv('HERMES_BIN', raising=False)
    uv = tmp_path / '.local/share/uv/tools/hermes-agent/bin/hermes'
    uv.parent.mkdir(parents=True)
    uv.write_text('#!/bin/sh\necho "Hermes Agent v1.0.0"\n')
    uv.chmod(0o755)
    found = onboard.find_hermes(home=tmp_path)
    assert found is not None and found.launcher == str(uv) and found.version == (1, 0, 0)
    custom = tmp_path / 'my-venv/bin/hermes'
    custom.parent.mkdir(parents=True)
    custom.write_text('#!/bin/sh\necho "Hermes Agent v0.22.7"\n')
    custom.chmod(0o755)
    monkeypatch.setenv('HERMES_BIN', str(custom))
    found = onboard.find_hermes(home=tmp_path)
    assert found is not None and found.launcher == str(custom) and found.version == (0, 22, 7)
    assert not (tmp_path / '.hermes').exists()


def test_legacy_022_provisioner_only_accepts_fresh_staged_create(monkeypatch):
    import types
    from herald_relay import profile_create_helper
    monkeypatch.setitem(sys.modules, 'hermes_cli.profile_provision', None)
    def create_profile(name, no_alias=False, no_skills=False, description=None, soul=None):
        return Path('/none')
    monkeypatch.setitem(sys.modules, 'hermes_cli', types.ModuleType('hermes_cli'))
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles',
                        types.SimpleNamespace(create_profile=create_profile))
    kind, fn = profile_create_helper._provisioner()
    assert kind == 'legacy' and fn is create_profile
    assert profile_create_helper.can_skip_bundled() is True
    monkeypatch.setattr(sys.modules['hermes_cli.profiles'], 'create_profile', lambda name: None)
    assert profile_create_helper._provisioner() == (None, None)


def test_state_helper_checks_sessions_without_creating_a_database(tmp_path):
    import sqlite3
    from herald_relay import setup_state_helper
    assert setup_state_helper.default_used(tmp_path) is False
    assert not (tmp_path / "state.db").exists()
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO sessions VALUES ('test')")
    before = sorted(str(p) for p in tmp_path.iterdir())
    assert setup_state_helper.default_used(tmp_path) is True
    assert sorted(str(p) for p in tmp_path.iterdir()) == before


def test_support_policy_rejects_untrusted_or_malformed_config():
    assert onboard.support_policy("http://evil.example") == onboard.POLICY_FALLBACK
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            return b'{"hermes_support": {"latest_stable":"1.0.1", "minimum_supported":"0.23.0", "bootstrap_enabled":true}}'
    assert onboard.support_policy("https://relay.example", fetch=lambda url, timeout: Response()) == {
        "latest_stable": "1.0.1", "minimum_supported": "0.23.0", "bootstrap_enabled": False}


def test_state_helper_uses_hermes_own_resolver(monkeypatch, tmp_path):
    """A fresh Hermes 1.0 says "not connected to any AI provider" while its
    first-run guard says a provider is configured (config template carries
    provider: auto). The Bridge must report what a chat turn will meet."""
    import types

    from herald_relay import setup_state_helper

    class AuthError(Exception):
        pass

    def unresolved(requested=None):
        raise AuthError("Hermes is not connected to any AI provider yet.")
    auth = types.SimpleNamespace(AuthError=AuthError, resolve_provider=unresolved)
    main = types.SimpleNamespace(_has_any_provider_configured=lambda **kw: True)
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.auth", auth)
    monkeypatch.setitem(sys.modules, "hermes_cli.main", main)
    assert setup_state_helper.has_model_credentials() is False
    auth.resolve_provider = lambda requested=None: "openrouter"
    assert setup_state_helper.has_model_credentials() is True

    def broken(requested=None):
        raise RuntimeError("config unreadable")
    auth.resolve_provider = broken
    assert setup_state_helper.has_model_credentials() is None
