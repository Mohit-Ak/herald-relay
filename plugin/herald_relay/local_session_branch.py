"""Owner-keyed, profile-scoped point-in-time conversation branch door."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path

from . import local_screen

_ROUTE = re.compile(r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/sessions/(?P<session>api_[A-Za-z0-9_-]{1,120})/branch/?$")
_HELPER = Path(__file__).with_name("session_branch_helper.py")


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return _ROUTE.fullmatch((path or "").split("?", 1)[0]) is not None


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python) -> tuple[int, dict]:
    """Answer one app request for this door.

    Returns ``(status, json_body)``. The caller must present the API key of
    the profile named in the path; it is checked against local Hermes before
    anything else is read or done.
    """
    match = _ROUTE.fullmatch((path or "").split("?", 1)[0])
    if match is None:
        return 404, {"error": "not_found"}
    profile = match.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    if method not in ("GET", "POST"):
        return 405, {"error": "method_not_allowed"}
    if method == "POST" and (not isinstance(body, dict) or set(body) != {"before_message_id"}
            or type(body["before_message_id"]) is not int or body["before_message_id"] <= 0):
        return 422, {"error": "invalid_target"}
    home = local_screen._home(Path(hermes_home), profile)
    if home is None:
        return 404, {"error": "not_found"}
    argv = local_screen.argv_of(hermes_python)
    if not argv:
        return 501, {"error": "unsupported"}
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HERMES_HOME"] = str(home)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            cwd=str(home), env=env)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(json.dumps({
                "action": "probe" if method == "GET" else "branch",
                "session_id": match.group("session"),
                **({"before_message_id": body["before_message_id"]} if method == "POST" else {}),
            }).encode()), timeout=30)
        except (TimeoutError, asyncio.CancelledError):
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise
        result = json.loads(out.decode().strip().splitlines()[-1])
    except TimeoutError:
        return 504, {"error": "timeout"}
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, IndexError):
        return 502, {"error": "branch_failed"}
    if not isinstance(result, dict):
        return 502, {"error": "branch_failed"}
    error = result.get("error")
    if error:
        return ({"not_found": 404, "invalid_target": 409, "too_large": 413,
                 "unsupported": 501}.get(error, 502), {"error": error})
    if method == "GET":
        return (200, {"supported": True}) if result.get("supported") is True else (501, {"error": "unsupported"})
    return 201, result
