"""Owner-keyed door that adds a scheduled job's result to a Herald chat.

GET  [/p/<profile>]/_herald/session-notes                 -> probe (supported?)
POST [/p/<profile>]/_herald/session-notes/<api_session>   -> append one note

Herald's backend calls this after a job the user created from the app has
run, when they chose "Deliver into a Herald chat" (Mohit-Ak/herald#665). The
note is a normal assistant row in that Herald conversation, so it shows in the
chat and the agent sees it on the next turn. Only `api_*` sessions whose
source is the API server (Herald's own chats) can receive one; the write runs
under Hermes' own interpreter (session_note_helper.py) so it uses Hermes' store.
No content is logged.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path

from . import local_screen

_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?"
    r"/_herald/session-notes(?:/(?P<session>api_[A-Za-z0-9_-]{1,120}))?/?$"
)
_HELPER = Path(__file__).with_name("session_note_helper.py")
MAX_CONTENT = 16000
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return _ROUTE.fullmatch((path or "").split("?", 1)[0]) is not None


def _valid_note(body) -> dict | None:
    if not isinstance(body, dict) or not set(body) <= {"content", "job_id", "run_id", "title"}:
        return None
    content = body.get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > MAX_CONTENT:
        return None
    meta = {}
    for key in ("job_id", "run_id"):
        value = body.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not _ID.fullmatch(value):
            return None
        meta[key] = value
    title = body.get("title")
    if title is not None:
        if not isinstance(title, str) or len(title) > 200:
            return None
        meta["title"] = title
    return {"content": content, "meta": meta}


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
    session = match.group("session")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    if (method, bool(session)) not in (("GET", False), ("POST", True)):
        return 405, {"error": "method_not_allowed"}
    note = None
    if method == "POST":
        note = _valid_note(body)
        if note is None:
            return 422, {"error": "invalid_note"}
    home = local_screen._home(Path(hermes_home), profile)
    if home is None:
        return 404, {"error": "not_found"}
    argv = local_screen.argv_of(hermes_python)
    if not argv:
        return 501, {"error": "unsupported"}
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["HERMES_HOME"] = str(home)
    job = {"action": "probe"} if note is None else {
        "action": "append", "session_id": session, **note}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            cwd=str(home), env=env)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(json.dumps(job).encode()), timeout=30)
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
        return 502, {"error": "note_failed"}
    if not isinstance(result, dict):
        return 502, {"error": "note_failed"}
    error = result.get("error")
    if error:
        return ({"not_found": 404, "closed": 409, "unsupported": 501}.get(error, 502),
                {"error": error})
    if note is None:
        return (200, {"supported": True}) if result.get("supported") is True else (
            501, {"error": "unsupported"})
    return 201, {"appended": True}
