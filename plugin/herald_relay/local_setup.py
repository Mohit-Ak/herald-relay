"""What this computer can do for a first-time Herald user.

    GET [/p/<profile>]/_herald/capabilities

The app calls this right after pairing, and again on "Check again", to decide
honestly what to show: Talk, "Create your first agent", or "this computer has
no model yet" with the command to run there. Answer for the unprefixed route
(the default profile's key, which administers the computer)::

    {"supported": true,
     "bridge_version": "0.10.0", "hermes_version": "1.0.0",
     "profiles_door": true,          # /_herald/profiles exists in this Bridge
     "can_create_agent": true,       # ... and this Hermes can create one now
     "has_model_credentials": false, # null = this Hermes can't tell
     "model": "",                    # name only, never a key or endpoint
     "agents": 0,                    # named profiles
     "first_agent": true,            # nobody has made this Hermes theirs yet
     "next_step": "configure_model", # ready | create_agent | configure_model
     "fix_command": "hermes model"}

A named profile's key gets only what concerns that agent: versions,
``has_model_credentials``, ``model`` and ``next_step``.

A Bridge older than this door hands the call to Hermes, which answers 404:
that is how the app knows to behave as before. No secret, path or provider
endpoint is ever in the answer.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from . import bridge_update, onboard
from .local_screen import _caller_owns, argv_of

_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/capabilities/?$")


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is this module's route."""
    return _ROUTE.match((path or "").split("?", 1)[0]) is not None


def describe(state: dict, *, named: bool, hermes_version: str | None) -> dict:
    """The public answer for one Hermes state (see the module docstring)."""
    creds = state.get("has_model_credentials")
    creds = creds if isinstance(creds, bool) else None
    out = {
        "supported": True,
        "bridge_version": bridge_update.current_version(),
        "hermes_version": hermes_version,
        "has_model_credentials": creds,
        "model": state.get("model") if isinstance(state.get("model"), str) else "",
    }
    if named:
        out["next_step"] = "configure_model" if creds is False else "ready"
    else:
        profiles = state.get("profiles") if isinstance(state.get("profiles"), list) else None
        can_create = bool(state.get("can_create") and state.get("multiplex"))
        first = onboard.first_agent(state) and can_create
        out.update(
            profiles_door=True,
            can_create_agent=can_create,
            agents=len(profiles) if profiles is not None else None,
            first_agent=first,
            next_step=("create_agent" if first
                       else "configure_model" if creds is False else "ready"),
        )
    if out["next_step"] == "configure_model":
        out["fix_command"] = "hermes model"
    return out


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python) -> tuple[int, dict]:
    """Answer the capability probe. Returns ``(status, json_body)``."""
    m = _ROUTE.match((path or "").split("?", 1)[0])
    if not m:
        return 404, {"error": "not_found"}
    if (method or "GET").upper() != "GET":
        return 405, {"error": "method_not_allowed"}
    profile = m.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await _caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required",
                     "message": "That computer didn't accept this agent's key."}
    home = Path(hermes_home)
    if profile and profile != "default":
        home = home / "profiles" / profile
        if not home.is_dir():
            return 404, {"error": "not_found"}
    named = bool(profile and profile != "default")
    loop = asyncio.get_running_loop()
    state = await loop.run_in_executor(
        None, lambda: onboard.read_state(argv_of(hermes_python), home, named=named))
    hermes = await loop.run_in_executor(None, lambda: onboard.find_hermes(cache_s=600))
    version = onboard.version_text(hermes.version) if hermes and hermes.version else None
    answer = describe(state, named=named, hermes_version=version)
    if named and answer["next_step"] == "configure_model":
        answer["fix_command"] = f"hermes -p {profile} model"
    return 200, answer
