"""A minimal door: the smallest route the Bridge can answer by itself.

    GET [/p/<profile>]/_herald/hello   -> {"hello": "<profile or default>"}

A door is a path under ``/_herald/`` that the tunnel answers on the user's
computer. Local Hermes never sees the request. Every door has the same two
functions, ``matches`` and ``handle``, and checks the caller's key first.

This file is an example. It is not part of the ``herald_relay`` package and
no released Bridge serves it. docs/EXTENDING.md explains how to wire a real
door in.
"""
from __future__ import annotations

import re

from herald_relay.local_screen import _caller_owns

_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/hello/?$")


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is this door's route."""
    return _ROUTE.match((path or "").split("?", 1)[0]) is not None


async def handle(method: str, path: str, headers: dict, body, *,
                 hermes_url: str) -> tuple[int, dict]:
    """Answer one request. Returns ``(status, json_body)``.

    The order matters: route, then method, then the key check, then the work.
    Nothing about the machine is read before the caller has shown the key of
    the profile named in the path.
    """
    m = _ROUTE.match((path or "").split("?", 1)[0])
    if m is None:
        return 404, {"error": "not_found"}
    if (method or "GET").upper() != "GET":
        return 405, {"error": "method_not_allowed"}
    profile = m.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await _caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    return 200, {"hello": profile or "default"}
