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
    hermes = shutil.which("hermes")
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
    env_path = HERMES_HOME / ".env"
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("API_SERVER_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except FileNotFoundError:
        pass
    return ""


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

def cmd_setup(args: argparse.Namespace) -> int:
    """``herald-tunnel setup``: register this machine, write config, install skills and the service."""
    relay_url = (args.relay_url or _read_yaml_config().get("relay_url")
                 or DEFAULT_RELAY).rstrip("/")

    key = _api_key()
    if not key:
        print(f"ERROR: no API_SERVER_KEY in {HERMES_HOME}/.env — is the Hermes "
              "api_server platform configured on this machine?", file=sys.stderr)
        return 1

    if _move_before_setup(args):
        return 0  # not reached: setup re-ran from ~/.herald-relay

    existing = _read_yaml_config().get("device_token", "")
    if existing and not args.new_token:
        token = existing
        print(f"device token: {token} (existing — pass --new-token to replace)")
    else:
        token = _register_device(relay_url, args.label)
        print(f"device token: {token} (registered)")

    _write_yaml_config(relay_url, token)
    print(f"config written: {HERMES_HOME}/config.yaml (herald.relay_url, herald.device_token)")
    _install_skills()

    if args.no_systemd:
        print("\nRun the tunnel with: herald-tunnel run")
        return 0

    if not _has_user_systemd():
        # Containers and many hosted agents: no systemd. Start now, and let
        # Hermes' scheduler bring the tunnel back after restarts.
        if not _tunnel_running():
            _spawn_detached_run()
        kept = _install_keepalive()
        print("tunnel started" + (" (kept running by a Hermes scheduled check every minute)"
                                  if kept else ""))
        print("\nVerify end-to-end with: herald-tunnel status")
        return 0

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
    print("\nVerify end-to-end with: herald-tunnel status")
    return 0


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
                "migrate", "hermes_update", "secure_entry", "secure_entry_cli",
                "local_model_default", "model_default_helper"):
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
    launcher = shutil.which("hermes") or next(
        (str(c) for c in (Path.home() / ".local/bin/hermes",
                          Path.home() / ".hermes/hermes-agent/venv/bin/hermes",
                          Path("/usr/local/bin/hermes"))
         if os.access(c, os.X_OK)), "")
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
    import shutil  # noqa: PLC0415
    out = [shutil.which("hermes") or ""]
    out += [str(c) for c in (Path.home() / ".local/bin/hermes",
                             Path.home() / ".hermes/hermes-agent/.hermes/bin/hermes",
                             Path("/usr/local/bin/hermes"))]
    seen: list[str] = []
    for c in out:
        if c and c not in seen and os.access(c, os.X_OK):
            seen.append(c)
    return seen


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
    p_setup.set_defaults(func=cmd_setup)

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

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
