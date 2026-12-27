"""Proxy HTTP requests from the Flutter app through the relay tunnel to local Hermes.

Transport note
--------------
The hermes-herald plugin connects over **SSE** (``GET /tunnel/events``), not a
WebSocket. ``relay_manager`` only tracks WebSocket registrations, so its
registry is permanently empty for SSE plugins -- every ``/hermes/*`` call used
to answer ``device_offline`` even with a healthy tunnel, and ``/hermes/health``
reported ``hermes_connected: false``.

These endpoints therefore prefer the SSE tunnel (``routers.tunnel``) and fall
back to the WebSocket relay when one is registered, so both transports work.
"""
from fastapi import APIRouter, Request, Response, HTTPException
from fastapi.responses import StreamingResponse
from services.relay_manager import relay_manager
from services import edge_client
from routers import tunnel as tunnel_mod
import asyncio
import json
import os
import logging
import re
from typing import NoReturn

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/hermes", tags=["hermes-proxy"])

SSE_PATHS = {"/v1/runs", "/v1/chat/completions"}
_AI_PAGE = re.compile(r"^(?:/p/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?/_herald/ai/page(?:/(?:redeem|state|start|code))?/?$")

_GEMINI_ENTRY = re.compile(
    r"^(?:/p/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?/_herald/secure-entry/gemini(?:/[a-f0-9]{32})?/?$")


def _google_entry_allowed(path: str) -> bool:
    return not _GEMINI_ENTRY.fullmatch(path.split("?", 1)[0]) or os.getenv("HERALD_ENABLE_GEMINI_KEY") == "1"


def _ai_browser_path(method: str, path: str) -> bool:
    """The sole keyless exception. The machine validates a one-use ticket and cookie."""
    action = path.split("?", 1)[0]
    if not _AI_PAGE.fullmatch(action):
        return False
    return (method == "GET" and action.rstrip('/').split('/')[-1] in {"page", "state"}
            or method == "POST" and action.rstrip('/').split('/')[-1] in {"redeem", "start", "code"})

# Request headers the relay is allowed to carry through to the caller's local
# Hermes. Deliberately an allowlist, not a blocklist.
#
# WHY THIS EXISTS
# ---------------
# Hermes multiplexes profiles on one port (``/p/<profile>/**``) and each named
# profile has its OWN ``API_SERVER_KEY``, failing CLOSED when the key does not
# match. The tunnel client, however, is constructed with a single key (the
# default profile's) and stamped it onto every forwarded call, so a QR code
# advertising "one scan adds all 6 agents" produced 5 agents that answered 401
# through the relay while working fine on the LAN.
#
# Forwarding the CALLER's Authorization fixes that: the caller already holds a
# per-profile key, the local gateway is the thing that validates it, and the
# relay stays a dumb pipe. The plugin falls back to its local key when this
# header is absent, so older clients keep working.
#
# Hop-by-hop and framing headers (Host, Content-Length, Connection, …) must NOT
# be forwarded: the plugin builds its own request and a stale Content-Length
# would corrupt it.
_FORWARDABLE_HEADERS = ("authorization", "x-hermes-key")


def _caller_headers(request: Request) -> dict:
    """Auth headers from the inbound request, for the caller's local Hermes.

    ``X-Hermes-Key`` is accepted as an alias so a client that only speaks the
    Herald backend's header convention still authenticates the right profile.
    """
    out: dict = {}
    for name in _FORWARDABLE_HEADERS:
        value = request.headers.get(name)
        if not value:
            continue
        if name == "x-hermes-key":
            # Never let the alias override an explicit Authorization.
            out.setdefault("Authorization", f"Bearer {value}")
        else:
            out["Authorization"] = value
    return out


def _require_key() -> bool:
    return os.getenv("HERALD_REQUIRE_AGENT_KEY", "1") != "0"


def _has_key(headers: dict) -> bool:
    value = (headers.get("Authorization") or "").strip()
    if value.lower().startswith("bearer"):
        value = value[6:].strip()
    return bool(value)


def _keyed_headers(request: Request) -> dict:
    """The caller's auth headers, or 401 when it sent no agent key.

    WHY: the tunnel client on the agent's machine adds that machine's own key
    to a forwarded request that carries none. So a keyless request used to be
    answered as if it were authenticated, and the relay address alone
    (``/hermes/d/<device_token>``) was enough to read sessions and start runs.
    Refusing here covers every installed machine at once, old plugins included.

    The relay does not judge the key (per-profile keys differ and only the
    agent knows them); it only requires that one is sent. Call this AFTER the
    offline check so a sleeping machine still reads as ``device_offline``.
    """
    headers = _caller_headers(request)
    if _require_key() and not _has_key(headers):
        # Path only: the device token is in the URL and must not be logged.
        logger.warning("[auth] refused keyless %s (ua=%s)", request.method,
                       (request.headers.get("user-agent") or "")[:40])
        raise HTTPException(
            401,
            detail={
                "error": "agent_key_required",
                "message": "Send this agent's API key with the request.",
            },
        )
    return headers


def _device_token(request: Request) -> str:
    token = (
        request.headers.get("X-Device-Token")
        or request.headers.get("device_token")
        or request.query_params.get("device_token")
    )
    if not token:
        # Single-tenant fallback: when exactly ONE plugin is connected, use it.
        #
        # Upstream callers (the Herald backend's HermesClient) build request
        # URLs as f"{base_url}{path}", so a base URL carrying a query string
        # produces ".../hermes?device_token=X/v1/models" -> 404. There is no
        # header passthrough for a device token either, which left NO way to
        # address the tunnel from the Herald backend at all. Resolving the sole
        # connected device keeps self-hosted single-user setups working with a
        # clean base URL. Multi-tenant callers must still send the token.
        connected = list(tunnel_mod._plugin_queues.keys())
        if len(connected) == 1:
            return connected[0]
        raise HTTPException(400, "Missing device_token header or query param")
    return token


def _is_local(token: str) -> bool:
    """Connected to THIS relay (SSE tunnel or legacy WebSocket)."""
    return tunnel_mod.is_plugin_connected(token) or relay_manager.is_connected(token)


async def _is_connected(token: str) -> bool:
    """Connected here, or on the edge relay (see services/edge_client.py)."""
    return _is_local(token) or await edge_client.is_online(token)


def _offline_response() -> NoReturn:
    raise HTTPException(
        503,
        detail={
            "error": "device_offline",
            "message": "Hermes is not connected. Make sure the herald-relay plugin is running on your local Hermes.",
        },
    )


def _local_answer(method: str, path: str, status: int, body):
    """Only the browser door can turn a device envelope into HTML/cookies."""
    if isinstance(body, dict) and _ai_browser_path(method, path):
        page = body.pop('__herald_page', None)
        cookie = body.pop('__herald_cookie', None)
        if page is not None or cookie:
            h = {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                 'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff'}
            if cookie:
                h['Set-Cookie'] = cookie
            if page is not None:
                h['Content-Security-Policy'] = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
                return Response(content=page, media_type='text/html', status_code=status, headers=h)
            return Response(content=json.dumps(body), media_type='application/json', status_code=status, headers=h)
    safe = {'Cache-Control': 'no-store'} if '/_herald/ai/' in path or _GEMINI_ENTRY.fullmatch(path.split('?', 1)[0]) else None
    return Response(content=json.dumps(body), media_type='application/json', status_code=status,
                    headers=safe)

async def _proxy(token: str, method: str, path: str, body=None, headers: dict | None = None):
    """Single request/response round-trip over whichever transport is live."""
    if not _google_entry_allowed(path):
        raise HTTPException(404, detail={"error": "not_found"})
    if tunnel_mod.is_plugin_connected(token):
        try:
            wire_body = body.decode('utf-8', 'strict') if isinstance(body, bytes) else body
            result = await tunnel_mod.forward_http(token, method, path, wire_body, headers or {})
        except UnicodeDecodeError:
            raise HTTPException(400, detail={"error": "invalid_body"})
        except ConnectionError:
            _offline_response()
        except asyncio.TimeoutError:
            raise HTTPException(
                504,
                detail={
                    "error": "hermes_timeout",
                    "message": "Local Hermes did not respond in time.",
                },
            )
        return _local_answer(method, path, result.get('status', 200), result.get('body'))

    if relay_manager.is_connected(token):
        wire_body = body.decode('utf-8', 'strict') if isinstance(body, bytes) else body
        async for item in relay_manager.forward_request(token, method, path, wire_body, headers or {}):
            if item.get("type") == "response":
                return _local_answer(method, path, item['status'], item['body'])

    if await edge_client.is_online(token):
        try:
            if _ai_browser_path(method, path):
                status, content, ctype, safe_headers = await edge_client.request(
                    token, method, path, body, headers, include_headers=True)
            else:
                status, content, ctype = await edge_client.request(token, method, path, body, headers)
                safe_headers = {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[edge] %s %s failed: %s", method, path, exc)
            raise HTTPException(504, detail={"error": "hermes_timeout",
                                             "message": "Local Hermes did not respond in time."})
        if status == 503:
            _offline_response()
        return Response(content=content, media_type=ctype.split(";")[0] or "application/json",
                        status_code=status, headers=safe_headers)
    _offline_response()


@router.get("/health")
async def hermes_health(request: Request):
    """Whether this device's machine is reachable, answered without a tunnel round trip."""
    token = _device_token(request)
    connected = await _is_connected(token)
    # Return relay connection status immediately — don't block on a tunnel round-trip.
    # Flutter uses this to show the "Hermes connected" indicator.
    return {"hermes_connected": connected, "relay_connected": connected}


@router.get("/health/detailed")
async def hermes_health_detailed(request: Request):
    """Debug-panel health. Herald's HermesClient.health() calls this path."""
    token = _device_token(request)
    connected = await _is_connected(token)
    if not connected:
        return {
            "status": "offline",
            "hermes_connected": False,
            "relay_connected": False,
        }
    if not _is_local(token):
        try:
            status, content, _ = await edge_client.request(
                token, "GET", "/health", None, _caller_headers(request))
            return {"status": "ok" if status == 200 else "degraded", "hermes_connected": True,
                    "relay_connected": True, "transport": "edge",
                    "hermes": json.loads(content or b"null") if status == 200 else None}
        except Exception:  # noqa: BLE001
            return {"status": "degraded", "hermes_connected": True, "relay_connected": True}
    try:
        result = await tunnel_mod.forward_http(
            token, "GET", "/health", None, _caller_headers(request)
        )
        return {
            "status": "ok",
            "hermes_connected": True,
            "relay_connected": True,
            "hermes": result.get("body"),
        }
    except (ConnectionError, asyncio.TimeoutError):
        # Tunnel is up but local Hermes did not answer.
        return {"status": "degraded", "hermes_connected": True, "relay_connected": True}


@router.get("/v1/models")
async def get_models(request: Request):
    """Proxy ``GET /v1/models`` to the device's Hermes."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    return await _proxy(token, "GET", "/v1/models", None, _keyed_headers(request))


@router.get("/v1/channels")
async def get_channels(request: Request):
    """Proxy ``GET /v1/channels`` to the device's Hermes."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    return await _proxy(token, "GET", "/v1/channels", None, _keyed_headers(request))


async def _sse_generator(token: str, method: str, path: str, body, headers: dict):
    """SSE passthrough.

    Streams the plugin's response chunks through as they arrive so spoken
    checkpoints reach the user DURING a long run. Older plugins that answer
    with a single ``/tunnel/http_response`` still work — ``open_stream()``
    falls back to emitting that one payload.
    """
    if tunnel_mod.is_plugin_connected(token):
        try:
            async for chunk in tunnel_mod.open_stream(
                token, method, path, body, headers, timeout=300.0
            ):
                if not chunk:
                    continue
                text = chunk if isinstance(chunk, str) else json.dumps(chunk)
                # Pass through already-framed SSE verbatim; otherwise frame it.
                if text.lstrip().startswith("data:"):
                    yield text if text.endswith("\n\n") else text + "\n\n"
                else:
                    yield f"data: {text}\n\n"
        except ConnectionError:
            yield f"data: {json.dumps({'error': 'device_offline'})}\n\n"
        except asyncio.TimeoutError:
            yield f"data: {json.dumps({'error': 'hermes_timeout'})}\n\n"
        yield "data: [DONE]\n\n"
        return

    if not relay_manager.is_connected(token) and await edge_client.is_online(token):
        # Verbatim passthrough: the device streams Hermes' own SSE framing
        # (including ``id:`` lines that Last-Event-ID resume depends on).
        try:
            async for text in edge_client.stream(token, method, path, body, headers):
                yield text
        except Exception as exc:  # noqa: BLE001
            logger.warning("[edge] stream %s %s failed: %s", method, path, exc)
            yield f"data: {json.dumps({'error': 'device_offline'})}\n\n"
        return

    async for item in relay_manager.forward_request(token, method, path, body, headers):
        if item["type"] == "sse_chunk":
            yield item["data"]
        elif item["type"] == "response":
            yield f"data: {json.dumps(item['body'])}\n\n"
        elif item["type"] == "sse_done":
            yield "data: [DONE]\n\n"
            break
        elif item["type"] == "error":
            yield f"data: {json.dumps({'error': item['message']})}\n\n"
            break


@router.post("/v1/runs")
async def start_run(request: Request):
    """Start a Hermes run and stream its events back as SSE."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    body = await request.json()
    return StreamingResponse(
        _sse_generator(token, "POST", "/v1/runs", body, _keyed_headers(request)),
        media_type="text/event-stream",
    )


@router.get("/v1/runs/{run_id}/events")
async def run_events(run_id: str, request: Request):
    """Stream the events of an existing run as SSE."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    return StreamingResponse(
        _sse_generator(token, "GET", f"/v1/runs/{run_id}/events", None, _keyed_headers(request)),
        media_type="text/event-stream",
    )


@router.post("/v1/runs/{run_id}/stop")
async def stop_run(run_id: str, request: Request):
    """Proxy a stop request for one run."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    return await _proxy(token, "POST", f"/v1/runs/{run_id}/stop", None, _keyed_headers(request))


@router.post("/v1/runs/{run_id}/approval")
async def approve_run(run_id: str, request: Request):
    """Proxy the user's approve/deny answer for one run."""
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()
    body = await request.json()
    return await _proxy(
        token, "POST", f"/v1/runs/{run_id}/approval", body, _keyed_headers(request)
    )


# ---------------------------------------------------------------------------
# Device-scoped addressing — /hermes/d/{device_token}/**
# ---------------------------------------------------------------------------
#
# The single-tenant fallback in _device_token() only works while exactly ONE
# plugin is connected. The moment a second Hermes host dials in (e.g. a kiosk
# alongside a laptop) EVERY tokenless call starts failing with
# "400 Missing device_token header or query param" — including calls from the
# Herald backend, which has no way to send one: HermesClient builds URLs as
# f"{base_url}{path}", and normalize_hermes_base_url() strips any query string
# precisely because a query in the base would land before the path.
#
# Putting the token in the PATH is the only form that survives that
# concatenation, so a caller can address one specific tunnel with a clean base
# URL:  http://relay:8082/hermes/d/<device_token>
#
# Declared BEFORE the generic catch-all below, which would otherwise swallow
# "d/<token>/..." as an ordinary Hermes path.
@router.api_route(
    "/d/{device_token}/{full_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def device_scoped(device_token: str, full_path: str, request: Request):
    """Proxy any Hermes path for the device named in the URL.

    ``/hermes/d/<device_token>/<path>`` carries the token in the path, so a
    caller that builds URLs as ``base + path`` can use it as its base URL.
    """
    if not await _is_connected(device_token):
        _offline_response()

    path = "/" + full_path.lstrip("/")
    query = request.url.query
    if query:
        kept = "&".join(
            p for p in query.split("&") if not p.startswith("device_token=")
        )
        if kept:
            path = f"{path}?{kept}"

    body = None
    if request.method in ("POST", "PUT", "PATCH"):
        if _ai_browser_path(request.method, path):
            # Provider codes and one-use tickets are opaque to Herald's
            # backend. Bound the byte stream; parse it only on the machine.
            raw = await request.body()
            if len(raw) > 4096:
                raise HTTPException(413, detail={"error": "body_too_large"})
            body = raw
        else:
            try:
                body = await request.json()
            except Exception:
                body = None

    # SSE endpoints must stream, not buffer — a run's events arrive over the
    # life of the run and the client renders them incrementally.
    is_sse = full_path.rstrip("/") == "v1/runs" and request.method == "POST"
    is_sse = is_sse or full_path.endswith("/events")
    # Liveness only ("is the tunnel up"): no agent data, and callers such as
    # `herald-tunnel status` send no key.
    if request.method == "GET" and full_path.strip("/") == "health":
        headers = _caller_headers(request)
    elif _ai_browser_path(request.method, path):
        headers = _caller_headers(request)
        for name in ("Cookie", "X-Herald-AI-CSRF"):
            value = request.headers.get(name)
            if value and len(value) <= 1024:
                headers[name] = value
    else:
        headers = _keyed_headers(request)
    if is_sse:
        return StreamingResponse(
            _sse_generator(device_token, request.method, path, body, headers),
            media_type="text/event-stream",
        )

    return await _proxy(device_token, request.method, path, body, headers)


# ---------------------------------------------------------------------------
# Generic passthrough — MUST be declared last so the explicit routes above win.
# ---------------------------------------------------------------------------
#
# Herald calls more of the Hermes API than the hand-written routes covered
# (e.g. POST /api/sessions for durable conversation sessions), and every
# uncovered path returned a confusing 404 that surfaced as
# "create_session failed: HTTP 404" with session continuity silently broken.
# Forwarding anything under /hermes/** keeps the proxy in step with the Hermes
# API without needing a new route per endpoint.
@router.api_route(
    "/{full_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def passthrough(full_path: str, request: Request):
    """Proxy any other ``/hermes/<path>`` to the device's Hermes.

    The device comes from the ``X-Device-Token`` header or the
    ``device_token`` query parameter, or is the only connected device when
    neither is sent. The parameter is removed before the request is forwarded.
    """
    token = _device_token(request)
    if not await _is_connected(token):
        _offline_response()

    body = None
    if request.method in ("POST", "PUT", "PATCH"):
        try:
            body = await request.json()
        except Exception:
            body = None

    path = "/" + full_path.lstrip("/")
    query = request.url.query
    # Drop device_token from the forwarded query — it addresses the tunnel,
    # not the Hermes endpoint behind it.
    if query:
        kept = "&".join(
            p for p in query.split("&") if not p.startswith("device_token=")
        )
        if kept:
            path = f"{path}?{kept}"

    return await _proxy(token, request.method, path, body, _keyed_headers(request))
