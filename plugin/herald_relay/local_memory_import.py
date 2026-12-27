"""Owner-only, memory-only import over the Bridge door on either relay transport."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from . import import_sources as sources
from . import local_memory, local_screen

_ROUTE = re.compile(r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/memory-import/?$")
CHUNK = 192 * 1024
_UPLOAD_TTL = 120
_REVIEW_TTL = 600
_MAX_PENDING = 8
_workers = asyncio.Semaphore(2)


@dataclass
class Pending:
    owner: str
    expiry: asyncio.TimerHandle
    raw: bytearray = field(default_factory=bytearray)
    facts: list[str] = field(default_factory=list)
    size: int = 0


_uploads: dict[str, Pending] = {}
_reviews: dict[str, Pending] = {}
_policy: tuple[str, float, bool] = ("", 0, False)
_policy_lock = asyncio.Lock()


async def _rollout_enabled(relay_url: str) -> bool:
    # Stock pairing uses one HTTPS origin for the API and relay. No owner
    # credentials, upload tokens, or import material leave in this lookup.
    global _policy
    async with _policy_lock:
        now = time.monotonic()
        if _policy[0] == relay_url and now < _policy[1]:
            return _policy[2]
        try:
            relay = urlsplit(relay_url)
            if relay.scheme != "https" or not relay.hostname or relay.username is not None:
                return False
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4), auto_decompress=False) as session:
                async with session.get(f"https://{relay.netloc}/version", allow_redirects=False,
                                       headers={"Accept-Encoding": "identity"}) as response:
                    raw = bytearray()
                    if response.status == 200 and not response.headers.get("Content-Encoding"):
                        async for chunk in response.content.iter_chunked(1024):
                            raw.extend(chunk)
                            if len(raw) > 16384:
                                raw.clear()
                                break
                    value = json.loads(raw) if raw else None
                    enabled = isinstance(value, dict) and value.get("memory_import_enabled") is True
        except (aiohttp.ClientError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError):
            enabled = False
        _policy = (relay_url, now + 30, enabled)
        return enabled


def matches(path: str) -> bool:
    return _ROUTE.fullmatch(path.split("?", 1)[0]) is not None


def _error(code: str, status: int = 422):
    return status, {"error": code}


def _forget(store, token):
    pending = store.pop(token, None)
    if pending is not None:
        pending.expiry.cancel()
        pending.raw.clear()


def _start(store, owner, ttl, **kwargs):
    token = secrets.token_urlsafe(24)
    expiry = asyncio.get_running_loop().call_later(ttl, _forget, store, token)
    store[token] = Pending(owner, expiry, **kwargs)
    return token


def _find(store, token, owner):
    pending = store.get(token) if isinstance(token, str) else None
    return pending if pending is not None and pending.owner == owner else None


async def _preview(texts, owner):
    if _workers.locked():
        return _error("busy", 429)
    # The worker does not receive a gateway, credentials, or a model client.
    # Even on caller disconnect, let bounded validation finish before releasing
    # the worker slot; a cancelled request must not publish a review afterwards.
    async with _workers:
        task = asyncio.create_task(asyncio.to_thread(lambda: sources.candidates(texts())))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except sources.InvalidImport:
                pass
            raise
        except sources.InvalidImport as exc:
            return _error(str(exc))
    if not result["facts"]:
        return 200, result
    if len(_reviews) >= _MAX_PENDING:
        return _error("busy", 429)
    result["review"] = _start(_reviews, owner, _REVIEW_TTL, facts=result["facts"])
    return 200, result


async def handle(method, path, headers, body, *, hermes_url, hermes_home, hermes_python, relay_url):
    match = _ROUTE.fullmatch(path.split("?", 1)[0])
    if match is None:
        return _error("not_found", 404)
    profile = match.group("profile")
    prefix = f"/p/{profile}" if profile else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return _error("agent_key_required", 401)
    home = local_screen._home(Path(hermes_home), profile)
    if home is None or home.is_symlink() or (profile and home.parent.is_symlink()):
        return _error("not_found", 404)
    argv = local_screen.argv_of(hermes_python)
    if not argv:
        return _error("not_found", 404)
    owner = str(home.resolve())
    if method == "GET":
        if not await _rollout_enabled(relay_url):
            return _error("not_found", 404)
        res = await local_memory._run(argv, home, {"op": "import_status"}, 30)
        if not res.get("supported"):
            return _error("not_found", 404)
        return 200, {"version": 1, "sources": await asyncio.to_thread(sources.available_sources, Path.home()),
                     "maxZip": sources.MAX_ZIP, "maxChunk": CHUNK}
    if method != "POST":
        return _error("method_not_allowed", 405)
    if isinstance(body, str):
        if len(body) > CHUNK * 2:
            return _error("too_large", 413)
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return _error("invalid_request")
    if not isinstance(body, dict):
        return _error("invalid_request")
    op, token = body.get("op"), body.get("token")
    if op == "cancel":
        for store in (_uploads, _reviews):
            if _find(store, token, owner) is not None:
                _forget(store, token)
        return 200, {"ok": True}
    if not await _rollout_enabled(relay_url):
        if _find(_uploads, token, owner) is not None:
            _forget(_uploads, token)
        if _find(_reviews, token, owner) is not None:
            _forget(_reviews, token)
        return _error("not_found", 404)
    if op == "begin":
        size = body.get("size")
        if type(size) is not int or not 0 < size <= sources.MAX_ZIP:
            return _error("too_large", 413)
        if len(_uploads) >= _MAX_PENDING or any(p.owner == owner for p in _uploads.values()):
            return _error("busy", 429)
        return 200, {"token": _start(_uploads, owner, _UPLOAD_TTL, size=size)}
    if op in ("chunk", "finish"):
        pending = _find(_uploads, token, owner)
        if pending is None:
            return _error("expired", 409)
        if body.get("offset") != len(pending.raw):
            _forget(_uploads, token)
            return _error("invalid_request")
        if op == "finish":
            blob = bytes(pending.raw) if len(pending.raw) == pending.size else None
            _forget(_uploads, token)
            if blob is None:
                return _error("invalid_zip")
            return await _preview(lambda: sources.export_texts(blob), owner)
        try:
            data = body.get("data")
            if not isinstance(data, str) or len(data) > (CHUNK + 2) // 3 * 4:
                raise ValueError
            decoded = base64.b64decode(data, validate=True)
            if not 0 < len(decoded) <= CHUNK or len(pending.raw) + len(decoded) > pending.size:
                raise ValueError
        except (ValueError, binascii.Error):
            _forget(_uploads, token)
            return _error("invalid_request")
        pending.raw.extend(decoded)
        return 200, {"offset": len(pending.raw)}
    if op == "paste":
        text = body.get("text")
        if not isinstance(text, str) or len(text) > sources.MAX_TEXT:
            return _error("too_large", 413)
        return await _preview(lambda: sources.pasted_summary(text), owner)
    if op == "local":
        name = body.get("source")
        if not isinstance(name, str) or name not in sources.LOCAL_SOURCES:
            return _error("invalid_request")
        return await _preview(lambda: sources.local_texts(Path.home(), name), owner)
    if op == "commit":
        review = _find(_reviews, token, owner)
        if review is None:
            return _error("expired", 409)
        indices = body.get("keep")
        if (not isinstance(indices, list) or not 0 < len(indices) <= len(review.facts)
                or any(type(i) is not int or not 0 <= i < len(review.facts) for i in indices)
                or len(set(indices)) != len(indices)):
            return _error("invalid_request")
        res = await local_memory._run(argv, home, {"op": "import_save",
                "facts": [review.facts[i] for i in sorted(indices)]}, 30)
        err = res.get("error")
        if err == "too_long":
            # Keep this reviewed list alive so the owner can pick fewer facts.
            return _error("too_long")
        if res.get("ok") is not True:
            return _error("save_failed", 503)
        _forget(_reviews, token)
        return 200, {"ok": True}
    return _error("invalid_request")
