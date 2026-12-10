"""First-time setup: find Hermes, make it reachable, show the pairing code.

``herald-tunnel setup`` used to assume a Hermes that was already serving its
API. A new user has a Hermes that was installed and never configured, or no
Hermes at all. This module holds what ``setup``, ``doctor`` and ``pair`` need
to say exactly where such a computer stands and what the next step is:

    find_hermes()      the launcher and its version, wherever it was installed
    mint_api_key()     the API key apps use, written 0600, never printed
    gateway_state()    is Hermes' gateway up, and does it accept the key
    read_state()       model credentials and agents, asked of Hermes itself
    pairing_link()     the ``herald://connect`` link the phone scans or pastes
    next_step()        one of: ready, create_agent, configure_model, ...

Herald Bridge never installs Hermes and never asks for a model provider key:
it names Hermes' own commands for both. Hermes is a separate project by Nous
Research; Herald is not affiliated with it.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

# Bundled fallback while the public /version configuration is unavailable.
# 2026-12-10: latest stable release lines are 1.0, 0.23 and 0.22. Refresh
# this with the checked-in compatibility run before each Bridge release.
MIN_HERMES = (0, 22, 0)
TESTED_HERMES = (1, 0)
POLICY_FALLBACK = {"latest_stable": "1.0.0", "minimum_supported": "0.22.0",
                   "bootstrap_enabled": False}


def support_policy(relay_url: str, *, fetch=None) -> dict:
    """Read the public backend config; reject malformed data and fail closed.

    Bootstrap remains OFF even if the backend says yes until its isolated
    install and rollback contract is separately proved and implemented.
    """
    import urllib.parse
    fetch = fetch or urllib.request.urlopen
    origin = urllib.parse.urlsplit(relay_url)
    if origin.scheme != "https" and origin.hostname not in ("localhost", "127.0.0.1"):
        return dict(POLICY_FALLBACK)
    try:
        with fetch(urllib.parse.urlunsplit((origin.scheme, origin.netloc, "/version", "", "")),
                   timeout=3) as resp:
            raw = json.load(resp).get("hermes_support")
        if not isinstance(raw, dict):
            return dict(POLICY_FALLBACK)
        latest = parse_version(raw.get("latest_stable", ""))
        minimum = parse_version(raw.get("minimum_supported", ""))
        if (latest is None or minimum is None or minimum > latest
                or raw.get("latest_stable") != version_text(latest)
                or raw.get("minimum_supported") != version_text(minimum)
                or type(raw.get("bootstrap_enabled")) is not bool):
            return dict(POLICY_FALLBACK)
        return {"latest_stable": raw["latest_stable"],
                "minimum_supported": raw["minimum_supported"],
                "bootstrap_enabled": False}  # no unsafe auto-installer shipped
    except (OSError, ValueError, TypeError, KeyError):
        return dict(POLICY_FALLBACK)

HERMES_DOCS = "https://hermes-agent.nousresearch.com/docs"
# Hermes' own installer, as its documentation gives it. Printed, never run.
HERMES_INSTALL = ("curl -fsSL https://raw.githubusercontent.com/NousResearch/"
                  "hermes-agent/main/scripts/install.sh | bash")
SETUP_GUIDE = "https://heraldbridge.dev/docs/get-started/start-from-nothing"

_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_ENV_KEY = re.compile(r"^\s*(?:export\s+)?API_SERVER_KEY\s*=\s*(.*)$")


# ── finding Hermes ───────────────────────────────────────────────────────────

def launcher_candidates(home: Path | None = None) -> list[str]:
    """Every place a ``hermes`` launcher is known to land, most specific first.

    PATH alone misses most real installs: Hermes' installer, pipx and uv all
    put the command in ``~/.local/bin``, which a service, a ``curl | bash`` or
    a non-login ssh shell does not have on PATH.
    """
    home = home or Path.home()
    out = [os.getenv("HERMES_BIN", ""), shutil.which("hermes") or ""]
    out += [str(p) for p in (
        home / ".local/bin/hermes",                       # Hermes' installer, pipx, uv tool
        home / ".hermes/hermes-agent/.hermes/bin/hermes",  # Hermes 0.23+ managed runtime
        home / ".hermes/hermes-agent/venv/bin/hermes",     # older source installs
        home / ".local/share/pipx/venvs/hermes-agent/bin/hermes",
        home / ".local/pipx/venvs/hermes-agent/bin/hermes",
        home / ".local/share/uv/tools/hermes-agent/bin/hermes",
        Path("/usr/local/bin/hermes"),
        Path("/opt/hermes/bin/hermes"),
        Path("/opt/homebrew/bin/hermes"),
    )]
    seen: list[str] = []
    for c in out:
        if c and c not in seen and os.access(c, os.X_OK) and not os.path.isdir(c):
            seen.append(c)
    return seen


def parse_version(text: str) -> tuple[int, int, int] | None:
    """``Hermes Agent v0.23.4 (…)`` -> ``(0, 23, 4)``; None when no version is printed."""
    m = _VERSION.search(text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def version_text(v: tuple[int, int, int] | None) -> str:
    return ".".join(str(x) for x in v) if v else "unknown"


@dataclass
class Hermes:
    """One installed Hermes: where its command is and what version it reports."""
    launcher: str
    version: tuple[int, int, int] | None

    @property
    def too_old(self) -> bool:
        return self.version is not None and self.version < MIN_HERMES

    @property
    def newer_than_tested(self) -> bool:
        return self.version is not None and self.version[:2] > TESTED_HERMES


_found: dict = {"at": 0.0, "hermes": None}


def find_hermes(*, home: Path | None = None, run=subprocess.run, cache_s: float = 0) -> Hermes | None:
    """The first launcher that runs, with its version. None: not installed for this user."""
    now = time.monotonic()
    if cache_s and _found["hermes"] is not None and now - _found["at"] < cache_s:
        return _found["hermes"]
    for launcher in launcher_candidates(home):
        try:
            done = run([launcher, "--version"], capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        version = parse_version((done.stdout or "") + (done.stderr or ""))
        if done.returncode != 0 and version is None:
            continue  # a broken or half-installed launcher: try the next place
        hermes = Hermes(launcher, version)
        _found.update(at=now, hermes=hermes)
        return hermes
    return None


def partial_install(hermes_home: Path) -> bool:
    """Hermes' files are there but no command runs: an install that did not finish."""
    return (hermes_home / "hermes-agent").is_dir()


# ── the API key apps use ─────────────────────────────────────────────────────

def read_api_key(hermes_home: Path) -> str:
    try:
        for line in (hermes_home / ".env").read_text(encoding="utf-8").splitlines():
            m = _ENV_KEY.match(line)
            if m:
                return m.group(1).strip().strip("'\"")
    except OSError:
        pass
    return ""


def usable_key(key: str) -> bool:
    """Hermes' API server refuses to start with a key shorter than 16 characters."""
    return len(key or "") >= 16


def mint_api_key(hermes_home: Path) -> None:
    """Write a fresh ``API_SERVER_KEY`` into ``.env`` (mode 0600).

    Keeps every other line. A blank or too-short existing value is replaced;
    a usable one is never rotated (that would unpair every phone). The key is
    not returned and not printed: callers read it back with ``read_api_key``.
    """
    if usable_key(read_api_key(hermes_home)):
        return
    hermes_home.mkdir(parents=True, exist_ok=True)
    path = hermes_home / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    lines = [ln for ln in lines if not _ENV_KEY.match(ln)]
    if lines and lines[-1].strip():
        lines.append("")
    lines += ["# API key for apps that talk to this Hermes (written by herald-tunnel setup).",
              f"API_SERVER_KEY={secrets.token_hex(32)}"]
    tmp = path.with_name(f".env.herald-{os.getpid()}")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


# ── Hermes' gateway ──────────────────────────────────────────────────────────

def _status_of(url: str, key: str = "", timeout: float = 6) -> int:
    """HTTP status of a GET, 0 when nothing answers."""
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001  refused, timed out, DNS
        return 0


def gateway_state(local_url: str, key: str, *, status=_status_of) -> str:
    """``down`` (nothing answers), ``no_api`` (a gateway without the API
    server), ``key_refused`` (running, but it has not loaded this key: it
    needs a restart) or ``ok``."""
    base = local_url.rstrip("/")
    if status(base + "/health") == 0:
        return "down"
    if not key:
        return "no_api"
    code = status(base + "/v1/models", key)
    if code == 200:
        return "ok"
    return "key_refused" if code in (401, 403) else "no_api"


def has_user_services() -> bool:
    try:
        return subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True,
                              timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def start_gateway(hermes: Hermes, hermes_home: Path, *, services: bool | None = None,
                  run=subprocess.run, popen=subprocess.Popen) -> str:
    """Start Hermes' gateway with Hermes' own commands. Never restarts one.

    With user services: ``hermes gateway install`` then ``start`` (Hermes owns
    the unit). Without (containers, WSL without systemd): one detached
    ``hermes gateway run``, which does not survive a reboot. Returns
    ``service`` or ``background``.
    """
    env = dict(os.environ, HERMES_HOME=str(hermes_home))
    if has_user_services() if services is None else services:
        for verb in ("install", "start"):
            run([hermes.launcher, "gateway", verb], capture_output=True, text=True, timeout=180,
                stdin=subprocess.DEVNULL, check=False, env=env)
        return "service"
    log = hermes_home / "logs" / "gateway.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        popen([hermes.launcher, "gateway", "run"], stdin=subprocess.DEVNULL, stdout=out,
              stderr=out, start_new_session=True, env=env)
    return "background"


def wait_for_gateway(local_url: str, key: str, *, seconds: float = 90, state=gateway_state,
                     sleep=time.sleep) -> str:
    deadline = time.monotonic() + seconds
    while True:
        st = state(local_url, key)
        if st == "ok" or time.monotonic() >= deadline:
            return st
        sleep(2)


# ── what Hermes says about itself ────────────────────────────────────────────

_HELPER = Path(__file__).with_name("setup_state_helper.py")


def read_state(hermes_cmd: list[str], hermes_home: Path, *, named: bool = False,
               run=subprocess.run) -> dict:
    """Model credentials and agents, asked of Hermes' own code (setup_state_helper.py).

    Empty when Hermes' interpreter was not found or the helper failed: callers
    treat every missing answer as "unknown", never as "no".
    """
    if not hermes_cmd:
        return {}
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HERMES_HOME"] = str(hermes_home)
    try:
        done = run([*hermes_cmd, str(_HELPER)], input=json.dumps({"named": named}),
                   capture_output=True, text=True, timeout=60, env=env, cwd=str(hermes_home),
                   check=False)
        out = json.loads((done.stdout or "").strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {}
    return out if isinstance(out, dict) and "error" not in out else {}


def next_step(*, hermes: Hermes | None, key: str, gateway: str, state: dict) -> str:
    """The one thing that stands between this computer and a working agent."""
    if hermes is None:
        return "install_hermes"
    if hermes.too_old:
        return "update_hermes"
    if not usable_key(key):
        return "run_setup"
    if gateway == "down":
        return "start_gateway"
    if gateway in ("key_refused", "no_api"):
        return "restart_gateway"
    if first_agent(state) and state.get("can_create") and state.get("multiplex"):
        return "create_agent"  # create first; AI sign-in is the next phone step
    if state.get("has_model_credentials") is False:
        return "configure_model"
    return "ready"


def first_agent(state: dict) -> bool:
    """Nobody has made this Hermes their agent yet: no named profile, and the
    default one has no persona and no conversation."""
    return (state.get("profiles") == [] and state.get("default_used") is False)


STEP_TEXT = {
    "install_hermes": "Hermes isn't installed for this user.",
    "update_hermes": "Hermes is too old for Herald: run `hermes update`.",
    "run_setup": "Not set up yet: run `herald-tunnel setup`.",
    "start_gateway": "Hermes' gateway isn't running: run `herald-tunnel setup`, or `hermes gateway run`.",
    "restart_gateway": "Hermes' gateway must load the new settings: run `hermes gateway restart`.",
    "configure_model": ("No model connected: run `hermes model` on this computer, "
                        "then tap Check again in Herald (phone sign-in is not yet available)."),
    "create_agent": "No agent yet: create one from the phone (Herald asks right after pairing).",
    "ready": "Ready: pair the phone and talk.",
}


# ── the pairing code ─────────────────────────────────────────────────────────

def pairing_link(relay_url: str, device_token: str, key: str, *, profile: str = "default",
                 host: str = "") -> str:
    """The link Herald scans or pastes. It carries the agent key: show it to
    the owner's own phone only."""
    url = f"{relay_url.rstrip('/')}/hermes/d/{device_token}"
    link = (f"herald://connect?url={quote(url, safe='')}&key={quote(key, safe='')}"
            f"&profile={quote(profile, safe='')}")
    if host:
        link += f"&host={quote(host[:32], safe='')}"
    return link


def render_qr(link: str) -> str:
    """The link as a terminal QR code; '' when the QR library is missing."""
    try:
        import io  # noqa: PLC0415

        import qrcode  # noqa: PLC0415
    except ImportError:
        return ""
    q = qrcode.QRCode(border=1)
    q.add_data(link)
    q.make(fit=True)
    buf = io.StringIO()
    q.print_ascii(out=buf, invert=True)
    return buf.getvalue()


def no_hermes_screen(hermes_home: Path, *, port_answers: bool = False) -> str:
    """One screen for a computer with no Hermes: what it is, the exact official
    command, and how to come back. Nothing is installed by Herald."""
    lines = ["", "Hermes isn't installed for this user.", ""]
    if port_answers:
        lines += ["Something answers on this computer's Hermes port (127.0.0.1:8642), so Hermes may run",
                  "under another user account. Run `herald-tunnel setup` as that user instead.", ""]
    elif partial_install(hermes_home):
        lines += [f"There are Hermes files in {hermes_home}/hermes-agent but no `hermes` command runs:",
                  "an earlier install probably stopped half way. Running Hermes' installer again",
                  "continues it.", ""]
    lines += [
        "Herald talks to a Hermes agent on this computer. Hermes is a separate open source",
        "project by Nous Research (Herald is not affiliated with it), and Herald Bridge does",
        "not install it for you. Three steps:",
        "",
        "  1. Install Hermes with its own installer (needs git and curl; allow several GB of disk):",
        "",
        f"       {HERMES_INSTALL}",
        "",
        "  2. Give it a model: run  hermes model  and choose a provider.",
        "  3. Come back and run:    herald-tunnel setup",
        "",
        f"Hermes' documentation: {HERMES_DOCS}",
        f"Herald's guide:        {SETUP_GUIDE}",
        "No computer to run it on? Herald Cloud hosts an agent for you: see the Herald app.",
        "",
    ]
    return "\n".join(lines)


def confirm(prompt: str, *, assume_yes: bool, default: bool = True, stdin=None, out=None) -> bool:
    """Ask before changing this computer. No terminal and no ``--yes``: no."""
    stdin = stdin or sys.stdin
    if assume_yes:
        return True
    if not stdin.isatty():
        return False
    print(f"{prompt} {'[Y/n]' if default else '[y/N]'} ", end="", flush=True, file=out or sys.stdout)
    reply = stdin.readline().strip().lower()
    if not reply:
        return default
    return reply.startswith("y")
