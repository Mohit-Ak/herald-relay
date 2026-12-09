"""Profile-keyed context breakdown from Hermes's persisted conversation.

GET [/p/<profile>]/_herald/sessions/<id>/context
The tunnel has no live agent; Hermes's stored estimator returns categories and
an explicitly estimated window occupancy. Older Hermes answers 404 so the app
can retain its cumulative-tokens fallback.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re

from . import local_screen

_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?"
    r"/_herald/sessions/(?P<session>[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})/context/?$"
)
_HELPER = Path(__file__).with_name("context_helper.py")


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return _ROUTE.fullmatch((path or "").split("?", 1)[0]) is not None


async def _run(argv: list[str], home: Path, session_id: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HERMES_HOME"] = str(home)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), cwd=str(home), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return {"error": "unsupported"}
    try:
        stdout, _ = await asyncio.wait_for(
            process.communicate(json.dumps({"session_id": session_id}).encode()), timeout=20)
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return {"error": "unavailable"}
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    if process.returncode != 0 or len(stdout) > 16384:
        return {"error": "unavailable"}
    try:
        result = json.loads(stdout.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "unavailable"}
    return result if isinstance(result, dict) else {"error": "unavailable"}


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
    if method != "GET":
        return 405, {"error": "method_not_allowed"}
    profile = match.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    home = local_screen._home(Path(hermes_home), profile)
    if home is None:
        return 404, {"error": "not_found"}
    argv = local_screen.argv_of(hermes_python)
    if not argv:
        return 404, {"error": "unsupported"}
    result = await _run(argv, home, match.group("session"))
    if result.get("error") in {"not_found", "unsupported"}:
        return 404, {"error": result["error"]}
    if result.get("error") or not isinstance(result.get("categories"), list):
        return 502, {"error": "unavailable"}
    return 200, result
