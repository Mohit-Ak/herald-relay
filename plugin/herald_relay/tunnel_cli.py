"""``herald-tunnel`` — connect a self-hosted Hermes to the Herald relay.

This is the ONE command a self-hoster runs on any Linux box::

    python3 -m venv ~/.herald-relay
    ~/.herald-relay/bin/pip install "git+https://github.com/Mohit-Ak/herald-relay#subdirectory=plugin"
    ~/.herald-relay/bin/herald-tunnel setup   # register device, write config, install service

Installed anywhere else (Hermes' venv, ``pip --user``), ``setup`` and ``run``
move it into ``~/.herald-relay`` themselves, because only there can it keep
itself up to date (migrate.py). Other subcommands::

    herald-tunnel setup            # register device, write config, install service
    herald-tunnel run              # or run in the foreground without systemd
    herald-tunnel status           # is the tunnel up, end to end?
    herald-tunnel doctor           # what works, what is missing, the next step
    herald-tunnel pair             # show the pairing QR code and link again
    herald-tunnel ensure           # start it in the background if it is down

``setup`` is idempotent: re-running it keeps the existing device token unless
``--new-token`` is passed, so a reinstall never silently orphans the token that
a phone, kiosk or allowlist already references.

WHY A CONSOLE SCRIPT AND NOT "COPY THE RUNNER SCRIPT"
-----------------------------------------------------
The original deployment was a hand-copied ``herald_tunnel.py`` with a
hard-coded ``sys.path.insert`` to one developer's checkout. That works exactly
once, on one machine. A console entry point installed by pip has no path
assumptions, survives venv moves, and gives systemd a stable ExecStart.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .relay_client import HeraldRelayClient

logger = logging.getLogger("herald-tunnel")

HERMES_HOME = Path(os.getenv("HERMES_HOME", Path.home() / ".hermes"))
DEFAULT_RELAY = "https://herald-api.eventhorizonlabs.xyz"

UNIT_NAME = "herald-tunnel.service"
UNIT_TEMPLATE = """\
[Unit]
Description=Herald relay tunnel (outbound SSE to the Herald cloud relay)
Documentation=https://github.com/Mohit-Ak/herald-relay
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


KEEPALIVE_NAME = "herald-tunnel-keepalive"
KEEPALIVE_SCRIPT = "herald_tunnel_keepalive.sh"


# ── keeping the tunnel up without systemd ─────────────────────────────────────

def _lock_path() -> Path:
    return HERMES_HOME / "herald" / "tunnel.lock"


def _try_lock():
    """Hold the single-tunnel lock for this process's life, or None if another
    tunnel already holds it."""
    import fcntl
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")  # noqa: SIM115 - held until exit
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _tunnel_running() -> bool:
    f = _try_lock()
    if f is None:
        return True
    f.close()
    return False


def _spawn_detached_run() -> None:
    log = HERMES_HOME / "herald" / "tunnel.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        subprocess.Popen(_self_exec().split() + ["run"], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, start_new_session=True)


def _has_user_systemd() -> bool:
    try:
        return subprocess.run(["systemctl", "--user", "show-environment"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _hermes_cron(argv: list[str]) -> tuple[int, str]:
    import shutil
    hermes = next(iter(_hermes_launchers()), "")
    if not hermes:
        return 127, "hermes not found"
    try:
        p = subprocess.run([hermes, "cron", *argv], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _install_keepalive() -> bool:
    """Without systemd nothing restarts the tunnel after a reboot. Hermes is
    already kept alive on these machines, so its scheduler re-checks the
    tunnel every few minutes (no LLM, silent unless it fails)."""
    scripts = HERMES_HOME / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    script = scripts / KEEPALIVE_SCRIPT
    script.write_text("#!/bin/sh\n# Herald: restart the relay tunnel if it is not running.\n"
                      f"exec {_self_exec()} ensure\n")
    script.chmod(0o755)
    code, out = _hermes_cron(["list", "--all"])
    if code == 0 and KEEPALIVE_NAME in out:
        return True
    code, out = _hermes_cron(["create", "every 1m", "--name", KEEPALIVE_NAME,
                              "--script", KEEPALIVE_SCRIPT, "--no-agent", "--deliver", "local"])
    if code != 0:
        print(f"WARNING: could not add the keepalive ({out.strip()[-200:]}). "
              "Start the tunnel again after a restart with: herald-tunnel run",
              file=sys.stderr)
        return False
    return True


# ── config plumbing ──────────────────────────────────────────────────────────

def _read_yaml_config() -> dict:
    try:
        import yaml
        cfg = yaml.safe_load((HERMES_HOME / "config.yaml").read_text()) or {}
        section = cfg.get("herald")
        return section if isinstance(section, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("could not read %s/config.yaml", HERMES_HOME, exc_info=True)
        return {}


def _write_yaml_config(relay_url: str, device_token: str) -> None:
    """Update the herald.* block in config.yaml, preserving everything else."""
    import yaml
    path = HERMES_HOME / "config.yaml"
    cfg = {}
    if path.exists():
        cfg = yaml.safe_load(path.read_text()) or {}
    section = cfg.get("herald")
    if not isinstance(section, dict):
        section = {}
    section["relay_url"] = relay_url
    section["device_token"] = device_token
    cfg["herald"] = section
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, default_flow_style=False, sort_keys=True))


def _api_key() -> str:
    from . import onboard  # noqa: PLC0415
    return onboard.read_api_key(HERMES_HOME)


def _register_device(relay_url: str, label: str) -> str:
    req = urllib.request.Request(
        relay_url.rstrip("/") + "/push/register",
        data=json.dumps({"fcm_token": label, "platform": "linux"}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        body = json.load(r)
    token = body.get("device_token", "")
    if not token:
        raise SystemExit(f"relay did not return a device_token: {body}")
    return token


# ── commands ─────────────────────────────────────────────────────────────────

def _say(text: str = "") -> None:
    print(text)


def _show_pairing(relay_url: str, token: str, key: str, *, qr: bool = True) -> None:
    """The QR code and the same link as text. They carry the agent key."""
    from . import onboard  # noqa: PLC0415
    link = onboard.pairing_link(relay_url, token, key, host=os.uname().nodename.split(".")[0])
    _say("\nPair the Herald app with this computer")
    _say("  Herald → Connect an agent → Scan QR code\n")
    art = onboard.render_qr(link) if qr else ""
    if art:
        _say(art)
    _say("  Or paste this into Herald:\n")
    _say(f"  {link}\n")
    _say("  This code and link contain this computer's agent key. Show them to your own\n"
         "  phone only: never a shared screen, a screenshot, a chat or a ticket.")
    if relay_url.startswith("http://"):
        _say("  WARNING: this relay is http://, so the key travels unencrypted.")


def _readiness(key: str) -> tuple[str, dict, object, str]:
    """(next step, Hermes' own state, the Hermes found, gateway state)."""
    from . import onboard  # noqa: PLC0415
    hermes = onboard.find_hermes()
    local = os.getenv("HERALD_LOCAL_HERMES_URL", "http://127.0.0.1:8642")
    gateway = onboard.gateway_state(local, key) if hermes else "down"
    state = onboard.read_state(_hermes_command(), HERMES_HOME) if hermes else {}
    return (onboard.next_step(hermes=hermes, key=key, gateway=gateway, state=state),
            state, hermes, gateway)


def _log_setup(event: str) -> None:
    """One line per setup step in herald/setup.log. Never a key, token or link."""
    import time  # noqa: PLC0415
    try:
        path = HERMES_HOME / "herald" / "setup.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {event}\n")
    except OSError:
        pass


def _hermes_run(hermes, *argv: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run([hermes.launcher, *argv], capture_output=True, text=True,
                          timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                          env=dict(os.environ, HERMES_HOME=str(HERMES_HOME)))


def cmd_setup(args: argparse.Namespace) -> int:
    """``herald-tunnel setup``: make this computer's Hermes reachable from the
    Herald app and show the pairing code.

    Works on a Hermes that was installed and never configured: it creates the
    API key, turns on what creating agents from the phone needs, and starts
    Hermes' gateway, asking before each change (``--yes`` answers yes,
    ``--dry-run`` only prints). Once the computer is registered it always ends
    with the pairing code, also when no agent can answer yet, and says what is
    still missing. Exit codes: 0 pairing code shown; 1 a step was declined or
    failed; 3 Hermes is not installed; 4 Hermes is too old.
    """
    from . import onboard  # noqa: PLC0415
    relay_url = (args.relay_url or _read_yaml_config().get("relay_url")
                 or DEFAULT_RELAY).rstrip("/")
    dry = getattr(args, "dry_run", False)
    yes = getattr(args, "yes", False)
    local = os.getenv("HERALD_LOCAL_HERMES_URL", "http://127.0.0.1:8642")
    if dry:
        _say("DRY RUN: nothing is written, started or registered.\n")

    # 1. Hermes itself. Herald never installs it.
    hermes = onboard.find_hermes()
    if hermes is None:
        if not dry:
            _log_setup("stop hermes_not_found")
        print(onboard.no_hermes_screen(
            HERMES_HOME, port_answers=onboard.gateway_state(local, "") != "down"), file=sys.stderr)
        return 3
    _say(f"Hermes {onboard.version_text(hermes.version)} found: {hermes.launcher}")
    policy = onboard.support_policy(relay_url)
    minimum = onboard.parse_version(policy["minimum_supported"])
    if hermes.version is not None and minimum is not None and hermes.version < minimum:
        if not dry:
            _log_setup(f"stop hermes_too_old {onboard.version_text(hermes.version)}")
        print(f"\nHermes {onboard.version_text(hermes.version)} is too old for Herald (it needs "
              f"{policy['minimum_supported']} or newer).\n"
              "Update it with:  hermes update\nthen run:        herald-tunnel setup", file=sys.stderr)
        return 4
    if hermes.newer_than_tested:
        _say(f"note: this Bridge was tested up to Hermes {onboard.TESTED_HERMES[0]}."
             f"{onboard.TESTED_HERMES[1]}; a feature that newer Hermes changed turns itself off.")

    # 2. The key apps use. Created here when missing; never rotated, never printed.
    key = _api_key()
    minted = False
    if not onboard.usable_key(key):
        if not onboard.confirm("Hermes has no API key for apps yet. Create one in "
                               f"{HERMES_HOME}/.env?", assume_yes=yes or dry):
            print(f"ERROR: no API_SERVER_KEY in {HERMES_HOME}/.env. Run `herald-tunnel setup "
                  "--yes` to create one and start what is needed, or `herald-tunnel setup "
                  "--dry-run` to see every change first.", file=sys.stderr)
            return 1
        minted = True
        if dry:
            _say(f"would write: API_SERVER_KEY (a new random key) to {HERMES_HOME}/.env, mode 600")
        else:
            onboard.mint_api_key(HERMES_HOME)
            key = _api_key()
            _log_setup("api_key created")
            _say(f"API key created in {HERMES_HOME}/.env (not shown)")

    if not dry and _move_before_setup(args):
        return 0  # not reached: setup re-ran from ~/.herald-relay

    # 3. Creating agents from the phone needs named profiles served on one port.
    state = onboard.read_state(_hermes_command(), HERMES_HOME)
    changed_config = False
    if state.get("can_create") and state.get("multiplex") is False:
        if onboard.confirm("Let Herald create agents on this computer from your phone? "
                           "(turns on Hermes' gateway.multiplex_profiles)", assume_yes=yes or dry):
            if dry:
                _say("would run: hermes config set gateway.multiplex_profiles true")
            else:
                done = _hermes_run(hermes, "config", "set", "gateway.multiplex_profiles", "true")
                changed_config = done.returncode == 0
                _log_setup(f"multiplex_profiles set rc={done.returncode}")
                _say("agents can be created from the phone (gateway.multiplex_profiles on)"
                     if changed_config else
                     "WARNING: could not turn on gateway.multiplex_profiles; "
                     "agents can't be created from the phone yet")
        else:
            _say("left off: agents can't be created from the phone")

    # 4. Hermes' gateway. Started when it is down; a running one is only
    #    restarted when someone at the keyboard says so.
    gateway = onboard.gateway_state(local, "" if dry and minted else key)
    if gateway == "down":
        if onboard.confirm("Hermes' gateway isn't running. Start it now?", assume_yes=yes or dry):
            if dry:
                _say("would start Hermes' gateway: `hermes gateway install` and `hermes gateway "
                     "start`, or a background\n  `hermes gateway run` where there are no user services")
            else:
                how = onboard.start_gateway(hermes, HERMES_HOME)
                gateway = onboard.wait_for_gateway(local, key)
                _log_setup(f"gateway start how={how} state={gateway}")
                if gateway == "ok" and how == "background":
                    _say("Hermes' gateway started in the background. This computer has no user "
                         "services (systemd), so after a\n  restart start it again with: "
                         "hermes gateway run")
                elif gateway == "ok":
                    _say("Hermes' gateway started (Hermes' own background service)")
                else:
                    _say("WARNING: Hermes' gateway did not come up. Start it yourself with: "
                         f"hermes gateway run\n  (its log: {HERMES_HOME}/logs/gateway.log)")
        else:
            _say("Hermes' gateway is not running. Start it with: hermes gateway run")
    elif gateway != "ok" or changed_config:
        # It runs, with the settings from before this setup.
        if not dry and sys.stdin.isatty() and onboard.confirm(
                "Hermes' gateway must restart to load the new settings. Restart it now? "
                "Anything your agents are doing is interrupted.", assume_yes=False, default=False):
            _hermes_run(hermes, "gateway", "restart")
            gateway = onboard.wait_for_gateway(local, key)
            _log_setup(f"gateway restart state={gateway}")
        else:
            _say("One more step: Hermes' gateway must restart to load the new settings.\n"
                 "  From a normal terminal (not from inside a Hermes chat): hermes gateway restart")

    if dry:
        existing = _read_yaml_config().get("device_token", "")
        _say("would keep: the existing device token" if existing and not args.new_token else
             f"would register: this computer with {relay_url}")
        _say(f"would write: herald.relay_url and herald.device_token in {HERMES_HOME}/config.yaml")
        _say("would install: Herald's skills into this Hermes, and the tunnel service (a systemd "
             "user unit, or a\n  background process kept up by a Hermes scheduled check)")
        _say("would show: the pairing QR code and link")
        _say("\nDry run finished. Nothing was changed.")
        return 0

    # 5. Register with the relay, write config, install skills and the service.
    existing = _read_yaml_config().get("device_token", "")
    if existing and not args.new_token:
        token = existing
        print("device token: kept (pass --new-token to replace)")
    else:
        try:
            token = _register_device(relay_url, args.label)
        except (OSError, ValueError) as e:
            _log_setup(f"stop register_failed {type(e).__name__}")
            print(f"ERROR: could not reach the relay at {relay_url} ({type(e).__name__}). "
                  "Check this computer's internet connection (behind a proxy, set HTTPS_PROXY), "
                  "then run `herald-tunnel setup` again.", file=sys.stderr)
            return 1
        print("device token: registered")

    _write_yaml_config(relay_url, token)
    print(f"config written: {HERMES_HOME}/config.yaml (herald.relay_url, herald.device_token)")
    _install_skills()
    _log_setup("registered config_written")

    if args.no_systemd:
        print("\nRun the tunnel with: herald-tunnel run")
    elif not _has_user_systemd():
        # Containers and many hosted agents: no systemd. Start now, and let
        # Hermes' scheduler bring the tunnel back after restarts.
        if not _tunnel_running():
            _spawn_detached_run()
        kept = _install_keepalive()
        print("tunnel started" + (" (kept running by a Hermes scheduled check every minute)"
                                  if kept else ""))
    else:
        exec_start = _self_exec() + " run"
        unit_dir = Path.home() / ".config/systemd/user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / UNIT_NAME).write_text(UNIT_TEMPLATE.format(exec_start=exec_start))
        for cmd in (["systemctl", "--user", "daemon-reload"],
                    ["systemctl", "--user", "enable", "--now", UNIT_NAME]):
            subprocess.run(cmd, check=False)
        print(f"systemd user unit installed and started: {UNIT_NAME}")
        print("NOTE: user units stop at logout unless lingering is on:\n"
              f"  sudo loginctl enable-linger {os.getenv('USER', '<user>')}")

    # 6. Always: the pairing code, then what (if anything) is still missing.
    _show_pairing(relay_url, token, key, qr=not getattr(args, "no_qr", False))
    step = _readiness(key)[0]
    _log_setup(f"done next_step={step}")
    _say(f"\n{onboard.STEP_TEXT[step]}")
    _say("Check any time with: herald-tunnel doctor")
    return 0


def cmd_pair(args: argparse.Namespace) -> int:
    """``herald-tunnel pair``: show the pairing QR code and link again."""
    cfg = _read_yaml_config()
    key, token = _api_key(), cfg.get("device_token", "")
    if not key or not token:
        print("This computer is not set up yet. Run: herald-tunnel setup", file=sys.stderr)
        return 1
    relay = (cfg.get("relay_url") or DEFAULT_RELAY).rstrip("/")
    if getattr(args, "private_push", None):
        if not sys.stdout.isatty() or args.no_qr or not relay.startswith("https://"):
            print("Private push pairing requires a private interactive terminal, QR, and HTTPS relay.",
                  file=sys.stderr)
            return 2
        from . import onboard, private_push  # noqa: PLC0415
        try:
            secret = private_push.rotate(HERMES_HOME, args.private_push)
        except (ValueError, OSError):
            print("Could not rotate the private push key for that phone label.", file=sys.stderr)
            return 2
        link = onboard.pairing_link(relay, token, key, host=os.uname().nodename.split(".")[0])
        # Use an unregistered scheme: only Herald's camera intake accepts it,
        # so an OS camera cannot forward the preview key through app links.
        private_link = link.replace("herald://", "herald-private://", 1) + "&pp=" + secret
        art = onboard.render_qr(private_link)
        if not art:
            print("QR rendering is unavailable.", file=sys.stderr)
            return 2
        _say("Scan this on your own phone with Herald. Do not save or share the QR.")
        _say(art)
        return 0
    _show_pairing(relay, token, key, qr=not args.no_qr)
    return 0


def cmd_forget_private_push(args: argparse.Namespace) -> int:
    from . import private_push  # noqa: PLC0415
    try:
        private_push.forget(HERMES_HOME, args.phone)
    except (ValueError, OSError):
        print("Could not remove the private push key for that phone label.", file=sys.stderr)
        return 2
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """``herald-tunnel doctor``: where this computer stands, one line per part,
    and the single next step. Exit 0 only when an agent can answer."""
    from . import bridge_update, onboard  # noqa: PLC0415
    cfg = _read_yaml_config()
    key = _api_key()
    step, state, hermes, gateway = _readiness(key)
    creds = state.get("has_model_credentials")
    profiles = state.get("profiles")
    can_create = bool(state.get("can_create") and state.get("multiplex"))
    in_use = bool(profiles) or state.get("default_used") is True
    rows = [
        ("Herald Bridge", True, bridge_update.current_version()),
        ("Hermes", hermes is not None and not hermes.too_old,
         "not installed for this user" if hermes is None else
         f"{onboard.version_text(hermes.version)} ({hermes.launcher})"
         + (f", too old: needs {onboard.version_text(onboard.MIN_HERMES)}+"
            if hermes.too_old else "")),
        ("API key for apps", onboard.usable_key(key),
         "present" if onboard.usable_key(key) else "missing"),
        ("Hermes gateway", gateway == "ok",
         {"ok": "running, accepts the key", "down": "not running",
          "key_refused": "running, but it has not loaded the key (restart it)",
          "no_api": "running without the API server (restart it)"}[gateway]),
        ("Model", creds is True,
         "unknown" if creds is None else
         (f"configured ({state.get('model')})" if state.get("model") else "configured")
         if creds else "none configured"),
        ("Agents", in_use,
         "unknown" if profiles is None else
         (f"{len(profiles)} named" + (", default in use" if state.get("default_used") else ""))
         if in_use else "none yet"),
        ("Create agents from the phone", can_create, "on" if can_create else "off"),
        ("Registered with the relay", bool(cfg.get("device_token")),
         "yes" if cfg.get("device_token") else "no"),
        ("Tunnel", _tunnel_running(), "running" if _tunnel_running() else "not running"),
    ]
    if getattr(args, "json", False):
        print(json.dumps({
            "next_step": step, "checks": {label: bool(ok) for label, ok, _ in rows},
            "hermes_version": onboard.version_text(hermes.version) if hermes else None,
            "has_model_credentials": creds}))
    else:
        for label, ok, detail in rows:
            print(f"  {'OK' if ok else '--'}  {label}: {detail}")
        print(f"\n{onboard.STEP_TEXT[step]}")
    return 0 if step == "ready" else 1


def _move_before_setup(args: argparse.Namespace, *, reexec=None) -> bool:
    """Running from a venv Herald doesn't own? Install the owned copy in
    ~/.herald-relay and run setup from there, so the unit, keepalive and
    skills name the copy that updates itself. A failure only warns: setup
    then carries on here, as before."""
    from . import bridge_update, migrate  # noqa: PLC0415
    ok, reason = migrate.eligibility(_read_yaml_config(), hermes_home=HERMES_HOME)
    if not ok:
        if reason not in ("already_managed", "source_checkout"):
            print(f"note: Herald Bridge stays where it is ({reason}), so it won't "
                  "update itself.", file=sys.stderr)
        return False
    target = migrate.target_layout()
    relay_url = (args.relay_url or _read_yaml_config().get("relay_url")
                 or DEFAULT_RELAY).rstrip("/")
    print(f"Moving Herald Bridge into {target.root} so it keeps itself up to date…")
    try:
        version = asyncio.run(migrate.prepare(
            target, fetch=lambda: bridge_update.fetch_manifest(relay_url),
            download=lambda m: bridge_update.download_wheel(target, m)))
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", type(e).__name__)
        print(f"WARNING: could not install Herald Bridge into {target.root} ({code}). "
              "Continuing here; this copy will not update itself.", file=sys.stderr)
        return False
    migrate.record(HERMES_HOME, {"from": migrate.from_where(), "to": str(target.root),
                                 "version": version, "changed": ["setup"], "result": "moved"})
    print(f"Herald Bridge {version} installed in {target.root}; finishing setup from there.")
    (reexec or migrate.reexec)(target.root, ["setup", *sys.argv[2:]])
    return True


def _self_exec() -> str:
    """Absolute ExecStart for systemd: the installed console script if it
    exists (survives shell PATH differences), else `python -m`.

    After a self-update this process runs from a versioned venv
    (~/.herald-relay-versions/0.8.0); the unit, keepalive and skills must
    still name the STABLE path (~/.herald-relay), or the next update's swap
    would not reach them."""
    from . import bridge_update  # noqa: PLC0415
    layout = bridge_update.Layout.detect()
    if layout is not None and layout.bin.exists():
        return str(layout.bin)
    candidate = Path(sys.executable).parent / "herald-tunnel"
    if candidate.exists():
        return str(candidate)
    return f"{sys.executable} -m herald_relay.tunnel_cli"


def cmd_run(args: argparse.Namespace) -> int:
    """``herald-tunnel run``: hold the tunnel in the foreground until stopped."""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = _read_yaml_config()
    relay_url = cfg.get("relay_url") or os.getenv("HERALD_RELAY_URL", "")
    device_token = cfg.get("device_token") or os.getenv("HERALD_DEVICE_TOKEN", "")
    local_hermes = os.getenv("HERALD_LOCAL_HERMES_URL", "http://127.0.0.1:8642")
    key = _api_key()

    if not relay_url or not device_token:
        logger.error("missing config — run `herald-tunnel setup` first "
                     "(needs herald.relay_url and herald.device_token in "
                     "%s/config.yaml)", HERMES_HOME)
        return 1

    lock = _try_lock()
    if lock is None:
        logger.info("a tunnel is already running for this machine; not starting another")
        return 0

    from . import bridge_update  # noqa: PLC0415
    layout = bridge_update.Layout.detect()
    boot = bridge_update.on_boot(layout)
    if boot == "rolled_back" and layout is not None:
        # The version we just swapped in keeps crashing: the previous one is
        # back in place, so start that instead.
        lock.close()
        bridge_update.exec_restart(layout)

    from . import local_skills  # noqa: PLC0415
    local_skills.sync_on_startup(HERMES_HOME, command=_self_exec())

    logger.info("starting tunnel relay=%s local_hermes=%s api_key=%s herald_bridge=%s%s",
                relay_url, local_hermes, "set" if key else "MISSING",
                bridge_update.current_version(), " (new, on probation)" if boot else "")
    client = HeraldRelayClient(
        relay_url=relay_url,
        device_token=device_token,
        local_hermes_url=local_hermes,
        hermes_key=key,
    )
    updater = bridge_update.BridgeUpdater(
        relay_url=relay_url, device_token=device_token, busy=client.busy, cfg=cfg,
        layout=layout, detect=False, probation=(boot == "probation"),
        hermes_home=HERMES_HOME)
    if layout is None:
        logger.info("Herald Bridge runs from %s, which it can't update%s", sys.prefix,
                    "; it moves itself into ~/.herald-relay once the tunnel is idle"
                    if updater.migration else f" ({updater.migration_reason})")
    client.updater = updater
    from . import hermes_update  # noqa: PLC0415
    hermes_updater = hermes_update.HermesUpdater(
        relay_url=relay_url, device_token=device_token, api_key=key,
        hermes_home=HERMES_HOME, cfg=cfg, busy=client.busy, local_url=local_hermes,
        # Herald Cloud machines get Hermes from their image (cloud-ops).
        cloud=layout is not None and layout.root == Path.home() / ".herald" / "venv")
    client.hermes_updater = hermes_updater

    async def _main() -> None:
        updates = asyncio.create_task(updater.run_forever())
        hermes_updates = asyncio.create_task(hermes_updater.run_forever())
        try:
            await client.run_forever()
        finally:
            updates.cancel()
            hermes_updates.cancel()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    """Prove this install can start: every module imports. A staged update
    must pass this before it replaces the running version."""
    import importlib  # noqa: PLC0415
    from . import bridge_update  # noqa: PLC0415
    for mod in ("relay_client", "edge_tunnel", "local_screen", "local_passwords",
                "local_bridge", "local_job_runs", "agent_info", "local_skills", "bridge_update", "plugin",
                "migrate", "hermes_update", "secure_entry", "secure_entry_cli", "phone_tools",
                "local_model_default", "model_default_helper", "onboard", "local_setup"):
        importlib.import_module(f"herald_relay.{mod}")
    import cryptography.hazmat.primitives.asymmetric.ed25519  # noqa: F401,PLC0415
    print(json.dumps({"version": bridge_update.current_version()}))
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    """Herald Bridge updates itself every few hours; this asks for it now."""
    from . import bridge_update  # noqa: PLC0415
    cfg = _read_yaml_config()
    if args.status:
        st = bridge_update.load_state()
        print(json.dumps({"version": bridge_update.current_version(),
                          "auto_update": not bridge_update.opted_out(cfg)
                          and bridge_update.Layout.detect() is not None,
                          "last_result": st.get("last_result"),
                          "pending": bool(st.get("pending")),
                          "bad": st.get("bad", {}),
                          "hermes": _hermes_update_summary()}))
        return 0
    if bridge_update.opted_out(cfg):
        print("Automatic updates are turned off on this computer "
              "(HERALD_BRIDGE_AUTO_UPDATE=0 or herald.auto_update: false).")
        return 2
    layout = bridge_update.Layout.detect()
    if layout is None:
        from . import migrate  # noqa: PLC0415
        ok, reason = migrate.eligibility(cfg, hermes_home=HERMES_HOME, managed=False)
        if not ok:
            print("This Herald Bridge was not installed in its own venv "
                  f"(~/.herald-relay) and can't move there ({reason}), so it "
                  "can't update itself. Update it with pip.")
            return 2
        if not _tunnel_running():
            return _move_now(cfg)
    if _tunnel_running():
        # The running tunnel owns the swap (it knows when nothing is in
        # flight); it picks this request up within half a minute.
        path = bridge_update.request_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(int(__import__("time").time())))
        print("Asked the running tunnel to update now. Check with: "
              "herald-tunnel update --status")
        return 0
    relay_url = (cfg.get("relay_url") or DEFAULT_RELAY).rstrip("/")
    upd = bridge_update.BridgeUpdater(
        relay_url=relay_url, device_token=cfg.get("device_token", ""), busy=lambda: False,
        cfg=cfg, layout=layout, detect=False, restart=lambda _l: None)
    res = asyncio.run(upd.check_and_apply(force=True))
    print(json.dumps({"result": res, "version": bridge_update.current_version(),
                      "target": upd.target}))
    return 0 if res in ("current", "restarting") else 1


def _move_now(cfg: dict) -> int:
    """`update` with no tunnel running, from a venv Herald doesn't own:
    install the owned copy and point the launchers at it."""
    from . import bridge_update, migrate  # noqa: PLC0415
    target = migrate.target_layout()
    relay_url = (cfg.get("relay_url") or DEFAULT_RELAY).rstrip("/")
    try:
        version = asyncio.run(migrate.prepare(
            target, fetch=lambda: bridge_update.fetch_manifest(relay_url),
            download=lambda m: bridge_update.download_wheel(target, m)))
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"result": "move_failed", "error": getattr(e, "code", type(e).__name__)}))
        return 1
    changed = migrate.repoint_launchers(target.root, hermes_home=HERMES_HOME)
    migrate.record(HERMES_HOME, {"from": migrate.from_where(), "to": str(target.root),
                                 "version": version, "changed": changed, "result": "moved"})
    print(json.dumps({"result": "moved", "version": version, "root": str(target.root),
                      "changed": changed}))
    return 0


def _hermes_update_summary() -> dict:
    """What Herald Bridge last did about Hermes itself (hermes_update.py)."""
    from . import hermes_update  # noqa: PLC0415
    hs = hermes_update.load_state(hermes_update.state_path(HERMES_HOME))
    return {"auto_update": not hermes_update.opted_out(_read_yaml_config()),
            "last_result": hs.get("last_result"), "pending": bool(hs.get("pending")),
            "halted": hs.get("halted"), "bad": hs.get("bad", {})}


def cmd_ensure(args: argparse.Namespace) -> int:
    """Start the tunnel in the background if it is not running. Silent."""
    if not _tunnel_running():
        _spawn_detached_run()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Prove the path end to end: local Hermes, relay, and the tunnel itself."""
    cfg = _read_yaml_config()
    relay_url = (cfg.get("relay_url") or DEFAULT_RELAY).rstrip("/")
    token = cfg.get("device_token", "")
    ok = True

    def check(label: str, url: str, down: str = "") -> bool:
        try:
            with urllib.request.urlopen(url, timeout=8) as r:
                body = r.read().decode(errors="replace")[:120]
            print(f"  OK    {label}: {body}")
            return True
        except urllib.error.HTTPError as e:
            if down and e.code == 503:
                print(f"  FAIL  {label}: {down}")
            else:
                print(f"  FAIL  {label}: HTTP {e.code}")
            return False
        except Exception as e:  # noqa: BLE001
            print(f"  FAIL  {label}: {type(e).__name__}: {e}")
            return False

    local = os.getenv("HERALD_LOCAL_HERMES_URL", "http://127.0.0.1:8642")
    ok &= check("local Hermes", local + "/health")
    ok &= check("relay", relay_url + "/health")
    if token:
        # THE test: can a phone reach THIS device's Hermes through the relay?
        # Same address the app uses. (The old /hermes/health?device_token=
        # form answers 400 on Herald's backend, so a working tunnel read FAIL.)
        ok &= check("tunnel (this device)",
                    f"{relay_url}/hermes/d/{token}/health",
                    down="not connected. Is `herald-tunnel run` (or its systemd unit) running?")
        print(f"  device-scoped base for remote callers:\n"
              f"    {relay_url}/hermes/d/{token}")
    else:
        print("  FAIL  no device_token configured — run `herald-tunnel setup`")
        ok = False
    try:
        from . import onboard  # noqa: PLC0415
        step = _readiness(_api_key())[0]
        if step != "ready":
            print(f"  NOTE  {onboard.STEP_TEXT[step]}")
    except Exception:  # noqa: BLE001  the summary must never break the checks above
        pass
    return 0 if ok else 1


def _install_skills() -> None:
    from . import local_skills  # noqa: PLC0415
    try:
        written = local_skills.install(HERMES_HOME, command=_self_exec(), all_profiles=True)
        n = len(written) // len(local_skills.SKILLS)
        print("skills installed: " + ", ".join(local_skills.SKILLS)
              + (f" (this Hermes and {n - 1} profile{'s' if n != 2 else ''})" if n > 1 else ""))
    except OSError as e:
        print(f"could not install Herald skills ({type(e).__name__}); "
              "re-run: herald-tunnel skills", file=sys.stderr)


def cmd_skills(args: argparse.Namespace) -> int:
    """``herald-tunnel skills``: rewrite the Herald skills in every profile."""
    _install_skills()
    return 0


def _hermes_python() -> str:
    """The interpreter Hermes itself runs on (its vault lives in that venv):
    HERMES_PYTHON, else the python next to the `hermes` launcher, else the
    one its shebang names. Never something that isn't a python: a launcher
    that is a shell script (`#!/bin/sh`) or `#!/usr/bin/env python3` used to
    hand back `/bin/sh` or `/usr/bin/env`."""
    import shlex  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    cands = [os.getenv("HERMES_PYTHON", "")]
    # PATH first, then where Hermes' installer puts things: a service or a
    # non-login shell often has no ~/.local/bin on PATH (seen on a real box:
    # "hermes_not_found" with Hermes installed and running).
    launcher = next(iter(_hermes_launchers()), "")
    if launcher:
        real = Path(launcher).resolve()
        cands += [str(real.parent / "python"), str(real.parent / "python3")]
        try:
            with open(real, "rb") as f:
                first = f.readline(300).decode("utf-8", "replace").strip()
        except OSError:
            first = ""
        if first.startswith("#!"):
            try:
                parts = shlex.split(first[2:])
            except ValueError:
                parts = []
            if parts and Path(parts[0]).name == "env":
                parts = [shutil.which(x) or "" for x in parts[1:2]]
            cands += parts[:1]
    cands += [str(Path.home() / ".hermes/hermes-agent/venv/bin/python"),
              "/usr/local/lib/hermes/hermes-agent/venv/bin/python"]
    for c in cands:
        if c and "python" in Path(c).name and os.access(c, os.X_OK):
            return c
    return ""


# Runs a helper script under Hermes' own runtime the way Hermes' launcher does:
# isolated (-I), Hermes' checkout first on sys.path, then hermes_bootstrap,
# which puts Hermes' managed environment (aiohttp and the rest) on the path.
#   argv: python -I -c BOOT <hermes checkout> <script> [args...]
_BOOT = (
    "import os, sys, runpy\n"
    "for k in ('PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV'): os.environ.pop(k, None)\n"
    "root, script = sys.argv[1], sys.argv[2]\n"
    "sys.argv = [script] + sys.argv[3:]\n"
    "sys.path.insert(0, root)\n"
    "try:\n"
    "    import hermes_bootstrap\n"
    "except ImportError:\n"
    "    pass\n"
    "runpy.run_path(script, run_name='__main__')\n"
)
_RUNTIME_ROOT = re.compile(r"sys\.path\.insert\(0,\s*(['\"])(?P<root>[^'\"]+)\1\)")
_cmd_cache: dict = {"at": 0.0, "cmd": []}


def _hermes_launchers() -> list[str]:
    from . import onboard  # noqa: PLC0415
    return onboard.launcher_candidates()


def _runtime_command() -> list[str]:
    """Hermes 0.23+ has no venv: its launcher is a shell script that execs a
    managed interpreter with Hermes' checkout put on sys.path by hand. Ask the
    launcher (`--print-runtime-command`, its machine-readable contract) which
    interpreter and checkout it uses. Empty when the launcher predates it."""
    import subprocess  # noqa: PLC0415
    for launcher in _hermes_launchers():
        try:
            done = subprocess.run([launcher, "--print-runtime-command"], capture_output=True,
                                  timeout=20, stdin=subprocess.DEVNULL, check=False)
            cmd = json.loads(done.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except Exception:  # noqa: BLE001  an old launcher runs Hermes and prints help or an error
            continue
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
            continue
        py = cmd[0]
        m = _RUNTIME_ROOT.search(" ".join(cmd[1:]))
        if not (m and "python" in Path(py).name and os.access(py, os.X_OK)):
            continue
        root = m.group("root")
        if (Path(root) / "hermes_constants.py").is_file():
            return [py, "-I", "-c", _BOOT, root]
    return []


def _hermes_command() -> list[str]:
    """argv prefix that runs a helper script with Hermes' own code importable:
    `[*prefix, script, *args]`. Empty when Hermes isn't found. Cached for a
    minute (an update can move the managed interpreter)."""
    import time  # noqa: PLC0415
    if os.getenv("HERMES_PYTHON"):
        return [os.environ["HERMES_PYTHON"]]
    now = time.monotonic()
    if _cmd_cache["cmd"] and now - _cmd_cache["at"] < 60:
        return list(_cmd_cache["cmd"])
    cmd = _runtime_command()
    if not cmd:
        py = _hermes_python()
        cmd = [py] if py else []
    _cmd_cache.update(at=now, cmd=cmd)
    return list(cmd)


def cmd_passwords(args: argparse.Namespace) -> int:
    """``herald-tunnel passwords``: import or count vault logins with Hermes' interpreter."""
    cmd = _hermes_command()
    if not cmd:
        print(json.dumps({"error": "hermes_not_found"}))
        return 2
    prog = Path(__file__).with_name("passwords_import.py")
    argv = [*cmd, str(prog)]
    if args.action == "count":
        argv.append("--count")
    else:
        if not args.file:
            print(json.dumps({"error": "file_required"}))
            return 2
        argv += ["--file", args.file, "--profile", args.profile]
        if args.delete:
            argv.append("--delete")
    env = dict(os.environ, HERMES_HOME=str(HERMES_HOME))
    r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=300)
    # The import program prints one JSON line of counts; pass only that on.
    lines = (r.stdout or "").strip().splitlines()
    print(lines[-1] if lines else json.dumps({"error": "no_output"}))
    return r.returncode


def main() -> int:
    """Parse the command line and run one subcommand. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="herald-tunnel",
        description="Connect a self-hosted Hermes to the Herald cloud relay.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="register this device and install the service")
    p_setup.add_argument("--relay-url", default="",
                         help=f"relay base URL (default: {DEFAULT_RELAY})")
    p_setup.add_argument("--label", default=os.uname().nodename,
                         help="device label shown in the relay (default: hostname)")
    p_setup.add_argument("--new-token", action="store_true",
                         help="register a fresh device token even if one exists")
    p_setup.add_argument("--no-systemd", action="store_true",
                         help="only write config; do not install the systemd unit")
    p_setup.add_argument("--yes", "-y", action="store_true",
                         help="answer yes to every question (create the API key, start Hermes' gateway)")
    p_setup.add_argument("--dry-run", action="store_true",
                         help="show every change without making it")
    p_setup.add_argument("--no-qr", action="store_true",
                         help="print the pairing link without the QR code")
    p_setup.set_defaults(func=cmd_setup)

    p_pair = sub.add_parser("pair", help="show the pairing QR code and link again")
    p_pair.add_argument("--no-qr", action="store_true", help="print the link without the QR code")
    p_pair.add_argument("--private-push", metavar="PHONE", help="rotate a per-phone preview key and show a local QR")
    p_pair.set_defaults(func=cmd_pair)

    p_forget = sub.add_parser("forget-private-push", help="revoke a phone's private notification key")
    p_forget.add_argument("phone")
    p_forget.set_defaults(func=cmd_forget_private_push)

    p_doc = sub.add_parser("doctor", help="what works, what is missing, and the next step")
    p_doc.add_argument("--json", action="store_true", help="one machine-readable line")
    p_doc.set_defaults(func=cmd_doctor)

    p_run = sub.add_parser("run", help="run the tunnel in the foreground")
    p_run.set_defaults(func=cmd_run)

    p_ensure = sub.add_parser("ensure", help="start the tunnel in the background if it is not running")
    p_ensure.set_defaults(func=cmd_ensure)

    p_self = sub.add_parser("selfcheck", help="prove this install can start (used by updates)")
    p_self.set_defaults(func=cmd_selfcheck)

    p_upd = sub.add_parser("update", help="update Herald Bridge now (it also does this by itself)")
    p_upd.add_argument("--status", action="store_true", help="show the last update result")
    p_upd.set_defaults(func=cmd_update)

    p_status = sub.add_parser("status", help="check local Hermes, relay, and tunnel")
    p_status.set_defaults(func=cmd_status)

    p_skills = sub.add_parser("skills", help="(re)install Herald's skills into this Hermes")
    p_skills.set_defaults(func=cmd_skills)

    p_pw = sub.add_parser("passwords", help="import a Chrome password export into the vault")
    p_pw.add_argument("action", choices=["import", "count"])
    p_pw.add_argument("--file", default="")
    p_pw.add_argument("--profile", default="Chrome")
    p_pw.add_argument("--delete", action="store_true",
                      help="delete the export file afterwards")
    p_pw.set_defaults(func=cmd_passwords)

    from .secure_entry_cli import add_parser as _secret_parser  # noqa: PLC0415
    _secret_parser(sub)
    from .phone_tools import add_parser as _phone_parser  # noqa: PLC0415
    _phone_parser(sub, HERMES_HOME)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
