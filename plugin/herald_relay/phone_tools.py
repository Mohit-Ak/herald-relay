"""Short-lived, profile-local mailbox for Herald phone tools (no device grants).

Only the owner-key-authenticated server can pick up a pending request on the
observed run. The CLI cannot grant anything, even when run on the computer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import time

DOOR = "/_herald/phone-tools"
ID = r"[a-f0-9]{24}-[a-f0-9]{8}"
ROUTE = re.compile(rf"(?:/p/(?P<profile>[a-zA-Z0-9][a-zA-Z0-9_.-]{{0,63}}))?{DOOR}(?:/(?P<ticket>{ID}))?")
MAX_BYTES = 16_384
UNAVAILABLE = {"ok": False, "error": "Phone unavailable."}


def matches(path: str) -> bool:
    return ROUTE.fullmatch(path) is not None


def _root(home: Path) -> Path:
    return home / "herald" / "phone-tools"


def _put(path: Path, value: dict) -> None:
    data = json.dumps(value, allow_nan=False).encode()
    if len(data) > MAX_BYTES:
        raise ValueError("Message too long")
    # Hard-link publication is atomic and refuses duplicate answers.
    tmp = path.with_suffix(".writing")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _get(path: Path) -> dict:
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Message too long")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Expected object")
    return value


def request(home: Path, ticket: str, action: str, arguments: str) -> dict:
    if not re.fullmatch(ID, ticket):
        return UNAVAILABLE
    try:
        args = json.loads(arguments) if len(arguments) <= 4096 else None
        if not isinstance(args, dict):
            return {"ok": False, "error": "Expected a JSON object."}
        root = _root(home)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for stale in root.iterdir():
            if re.fullmatch(ID, stale.name) and stale.is_dir() and time.time() - stale.stat().st_mtime > 120:
                shutil.rmtree(stale, ignore_errors=True)
        mailbox = root / ticket
        mailbox.mkdir(mode=0o700)
    except (OSError, ValueError):
        return UNAVAILABLE
    try:
        _put(mailbox / "request", {"action": action, "arguments": args})
        start = time.monotonic()
        while time.monotonic() - start < 50:
            try:
                return _get(mailbox / "result")
            except FileNotFoundError:
                if time.monotonic() - start > 6 and not (mailbox / "seen").exists():
                    break
                time.sleep(0.1)
    except (OSError, ValueError):
        pass
    finally:
        shutil.rmtree(mailbox, ignore_errors=True)
    return UNAVAILABLE


async def handle(method, path, headers, body, *, hermes_url, hermes_home, command):
    from . import local_screen

    route = ROUTE.fullmatch(path)
    if not route:
        return 404, {}
    profile, ticket = route.group("profile", "ticket")
    if method != "GET" and (method != "POST" or not ticket):
        return 405, {}
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), f"/p/{profile}" if profile else "", headers):
        return 401, {}
    home = local_screen._home(Path(hermes_home), profile)
    if home is None:
        return 404, {}
    if not ticket:
        return 200, {"protocol": 1, "command": command, "profile": profile or "default"}
    mailbox = _root(home) / ticket
    try:
        pending = _get(mailbox / "request")
        if time.time() - (mailbox / "request").stat().st_mtime > 50:
            return 404, {}
        if method == "GET":
            _put(mailbox / "seen", {})
            return 200, pending
        if not (mailbox / "seen").is_file():
            return 409, {}
        if isinstance(body, str):
            body = json.loads(body) if len(body) <= MAX_BYTES else None
        if not isinstance(body, dict) or type(body.get("ok")) is not bool:
            return 400, {}
        _put(mailbox / "result", body)
        return 200, {"accepted": True}
    except FileExistsError:
        return 409, {}
    except (OSError, ValueError):
        return 404, {}


def add_parser(sub, hermes_home):
    def execute(args):
        profile = args.profile
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", profile):
            return 2
        home = hermes_home if profile == "default" else hermes_home / "profiles" / profile
        result = request(home, args.ticket, args.action, args.arguments) if home.is_dir() else UNAVAILABLE
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["ok"] else 1

    parser = sub.add_parser("phone-tool", help="relay one requested action to your phone")
    parser.add_argument("ticket")
    parser.add_argument("action")
    parser.add_argument("arguments")
    parser.add_argument("--profile", default="default")
    parser.set_defaults(func=execute)
