"""
SSE+POST tunnel for cloud ↔ hermes-herald plugin communication.

Endpoints (mounted at /tunnel in main.py):
  POST /tunnel/connect    – plugin registers, sends AgentCard
  GET  /tunnel/events     – plugin subscribes to SSE stream (Cloud→Plugin)
  POST /tunnel/update     – plugin sends classified events back (Plugin→Cloud)

Monitoring endpoint (mounted at / in main.py):
  GET  /monitor/{device_token}/{run_id} – Flutter subscribes to SSE (Cloud→Flutter)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from services.firestore_client import get_db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Two routers: router (prefix /tunnel) and monitor_router (prefix "")
# ---------------------------------------------------------------------------
router = APIRouter(tags=["tunnel"])           # mounted at /tunnel in main.py

# Ring-and-answer-automatically for blocked runs.
#
# When Hermes is BLOCKED on an approval it is worth ringing the phone rather
# than filing a notification that sits unread. With auto-answer on, Herald
# accepts on the user's behalf after a short grace period so the conversation
# resumes hands-free — the "don't make me take my phone out" case. The call UI
# still appears briefly, so it can always be declined.
#
# Off by default would make the feature invisible; on by default matches the
# stated intent. Set HERALD_CALL_AUTO_ANSWER=0 to require a manual answer.
_AUTO_ANSWER = os.getenv("HERALD_CALL_AUTO_ANSWER", "1") not in ("0", "false", "False")
monitor_router = APIRouter(tags=["monitor"])  # mounted at / in main.py

# ---------------------------------------------------------------------------
# In-memory SSE queues (transient – intentionally lost on restart)
# ---------------------------------------------------------------------------
_plugin_queues: dict[str, asyncio.Queue] = {}               # device_token → Queue
_flutter_queues: dict[str, dict[str, asyncio.Queue]] = {}   # device_token → {run_id → Queue}

# request_id → Future resolved by POST /tunnel/http_response.
# Backs the HTTP-over-SSE forwarding used by the /hermes/* proxy: the plugin
# connects with SSE (not a WebSocket), so relay_manager's WS registry is always
# empty for it and cannot be used to reach a plugin-side Hermes.
_http_waiters: dict[str, asyncio.Future] = {}
# Per-request chunk queues for STREAMING forwards (SSE run events). Separate
# from _http_waiters, which holds single-shot replies.
_stream_waiters: dict[str, asyncio.Queue] = {}

# How long the proxy waits for the plugin to answer a forwarded request.
HTTP_FORWARD_TIMEOUT_S = 30.0

# ---------------------------------------------------------------------------
# Rollover safety
#
# The tunnel registry above is in-process memory. On Cloud Run every deploy
# (backend OR relay — they share one service) starts a NEW instance with an
# empty registry, while the plugin's long-lived GET /tunnel/events stays
# pinned to the OLD, draining instance: Cloud Run lets in-flight requests run
# to the request timeout (3600 s) and the old instance keeps heartbeating, so
# the client sees a perfectly healthy stream. Every phone request then lands
# on the new instance, finds no tunnel and answers 503 device_offline — for up
# to an hour after each deploy (observed 2026-10-17, herald-00004).
#
# Three independent defences:
#   1. Every stream is stamped with the revision + instance that holds it
#      (headers + a first ``hello`` event), and GET /tunnel/status reports the
#      revision/instance that a FRESH request reaches. A plugin that sees the
#      two diverge knows its stream is stranded and reconnects within seconds.
#   2. Streams are recycled after TUNNEL_MAX_STREAM_S, so even an old plugin
#      build without (1) is stranded for minutes, not an hour.
#   3. On SIGTERM every stream is closed immediately (see close_all_streams),
#      for runtimes that do signal a draining process.
# ---------------------------------------------------------------------------
INSTANCE_ID = uuid.uuid4().hex[:12]
TUNNEL_MAX_STREAM_S = float(os.getenv("HERALD_TUNNEL_MAX_STREAM_S", "300"))
# After the SERVER recycles a stream, keep the device's queue registered this
# long so a phone request arriving in the ~0.5 s reconnect gap is queued and
# delivered on the new stream instead of answering 503.
TUNNEL_RECYCLE_GRACE_S = float(os.getenv("HERALD_TUNNEL_RECYCLE_GRACE_S", "15"))
_CLOSE_STREAM = {"type": "__close__"}  # queue sentinel; never sent on the wire
# Queues whose stream was recycled by us and that are awaiting a reconnect.
_orphaned: set[int] = set()
# device_token → number of forwards in flight. A stream is never recycled
# while this is non-zero: plugin builds before this change tear down their
# HTTP client when the stream ends, which would cut a long run mid-answer.
_inflight: dict[str, int] = {}


def _inflight_add(token: str, delta: int) -> None:
    n = _inflight.get(token, 0) + delta
    if n > 0:
        _inflight[token] = n
    else:
        _inflight.pop(token, None)


def revision() -> str:
    """Cloud Run revision serving this process (``local`` off Cloud Run)."""
    return os.getenv("K_REVISION", "") or "local"


def _drop_orphan(token: str, queue: asyncio.Queue) -> None:
    """Grace expired with no reconnect: the device really is gone."""
    if id(queue) in _orphaned:
        _orphaned.discard(id(queue))
        if _plugin_queues.get(token) is queue:
            del _plugin_queues[token]
            logger.info(f"[tunnel/events] plugin disconnected: {token[:8]}... (no reconnect)")


def close_all_streams() -> int:
    """End every plugin SSE stream so the plugins reconnect elsewhere.

    Safe to call from any thread / a signal handler's call_soon_threadsafe.
    Returns the number of streams told to close.
    """
    n = 0
    for q in list(_plugin_queues.values()):
        try:
            q.put_nowait(_CLOSE_STREAM)
            n += 1
        except Exception:  # noqa: BLE001
            pass
    if n:
        logger.info(f"[tunnel] closing {n} plugin stream(s) for shutdown")
    return n


def is_plugin_connected(device_token: str) -> bool:
    """True when the plugin holds a live GET /tunnel/events SSE stream."""
    return device_token in _plugin_queues


def plugin_connected_count() -> int:
    """Number of machines holding an SSE tunnel on this instance."""
    return len(_plugin_queues)


async def forward_http(
    device_token: str,
    method: str,
    path: str,
    body: dict | str | None = None,
    headers: dict | None = None,
    timeout: float = HTTP_FORWARD_TIMEOUT_S,
) -> dict:
    """Forward an HTTP request to the plugin over SSE and await its reply.

    Returns ``{"status": int, "body": Any, "headers": dict}``.
    Raises ConnectionError when the plugin is not subscribed, TimeoutError
    when it does not answer in time.
    """
    queue = _plugin_queues.get(device_token)
    if queue is None:
        raise ConnectionError("plugin not connected")

    request_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _http_waiters[request_id] = fut
    _inflight_add(device_token, 1)
    try:
        await queue.put(
            {
                "type": "forward_request",
                "request_id": request_id,
                "method": method,
                "path": path,
                "body": body,
                "headers": headers or {},
            }
        )
        return await asyncio.wait_for(fut, timeout=timeout)
    finally:
        _http_waiters.pop(request_id, None)
        _inflight_add(device_token, -1)


class HttpResponseRequest(BaseModel):
    """Body of ``POST /tunnel/http_response``: the plugin's answer to one forwarded request."""
    device_token: str
    request_id: str
    status: int = 200
    body: object = None
    headers: dict = {}
    error: Optional[str] = None


class HttpStreamChunkRequest(BaseModel):
    """One incremental chunk of a streaming (SSE) forwarded response.

    The plugin POSTs these as upstream data arrives, instead of buffering the
    whole run and answering once. Without it, a 75-second Hermes run delivered
    every spoken checkpoint in a single burst at the END — the user heard
    nothing for over a minute, which is exactly the silence checkpoints exist
    to prevent.
    """

    device_token: str
    request_id: str
    chunk: str
    done: bool = False


async def open_stream(
    device_token: str,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict | None = None,
    timeout: float = HTTP_FORWARD_TIMEOUT_S,
):
    """Forward a request and yield the plugin's response chunks as they land.

    Falls back to a single-shot reply if the plugin is an older build that
    answers with ``/tunnel/http_response`` instead of streaming chunks.
    """
    queue = _plugin_queues.get(device_token)
    if queue is None:
        raise ConnectionError("plugin not connected")

    request_id = str(uuid.uuid4())
    chunk_q: asyncio.Queue = asyncio.Queue()
    _stream_waiters[request_id] = chunk_q
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _http_waiters[request_id] = fut
    _inflight_add(device_token, 1)

    try:
        await queue.put(
            {
                "type": "forward_request",
                "request_id": request_id,
                "method": method,
                "path": path,
                "body": body,
                "headers": headers or {},
                "stream": True,
            }
        )

        while True:
            chunk_task = asyncio.ensure_future(chunk_q.get())
            done_set, _ = await asyncio.wait(
                {chunk_task, fut},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done_set:
                chunk_task.cancel()
                raise asyncio.TimeoutError()

            if chunk_task in done_set:
                item = chunk_task.result()
                if item is None:  # end-of-stream sentinel
                    return
                yield item
                continue

            chunk_task.cancel()
            # Legacy single-shot reply from an older plugin.
            result = fut.result()
            payload = result.get("body")
            if payload is not None:
                yield payload if isinstance(payload, str) else json.dumps(payload)
            return
    finally:
        _http_waiters.pop(request_id, None)
        _stream_waiters.pop(request_id, None)
        _inflight_add(device_token, -1)



# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class TunnelConnectRequest(BaseModel):
    """Body of ``POST /tunnel/connect``: who the plugin is and what it runs."""
    device_token: str
    agent_card: dict          # AgentCard JSON
    hermes_version: str = "unknown"
    # Herald Bridge (hermes-herald) version, sent by 0.8.0+ (herald#505).
    plugin_version: Optional[str] = None
    # Herald Bridge keeps Hermes updated (0.9.0+): Hermes version, target and
    # why a box isn't updating. Stored trimmed for GET /relay/plugin/versions.
    hermes_update: Optional[dict] = None


class TunnelUpdateRequest(BaseModel):
    """Body of ``POST /tunnel/update``: one classified Hermes event."""
    device_token: str
    run_id: str
    seq: int                  # sequence number for ordering
    signal: str               # IGNORE|ACCUMULATE|MILESTONE|QUESTION|DONE
    event: dict               # original Hermes event
    summary: Optional[str] = None       # for MILESTONE/DONE
    spoken_text: Optional[str] = None   # for QUESTION/DONE — what to say aloud


class A2ATask(BaseModel):
    """A task the cloud hands to a machine's agent."""
    task_id: str              # uuid
    device_token: str
    run_id: Optional[str] = None
    command: str              # slash command or plain text
    created_at: str
    status: str = "pending"   # pending|working|input_required|completed|failed


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_device(device_token: str) -> dict:
    """Raise 404 if device_token is not registered in Firestore."""
    db = get_db()
    doc = db.collection("devices").document(device_token).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Device not registered")
    return doc.to_dict()


async def _send_fcm(
    device_token: str,
    title: str,
    body: str,
    data: dict | None = None,
) -> None:
    """
    Send a high-priority FCM push notification to *device_token*.
    Reuses the FCM credential flow from routers/push.py.
    """
    import os
    import httpx

    FCM_PROJECT_ID = os.getenv("FCM_PROJECT_ID", "")
    db = get_db()
    doc = db.collection("devices").document(device_token).get()
    if not doc.exists:
        logger.warning(f"[FCM] device {device_token[:8]}... not found – skipping push")
        return
    fcm_token = doc.to_dict().get("fcm_token")
    if not fcm_token:
        # Same outage as the UNREGISTERED branch below, one push later: after
        # a dead token is cleared every push for a live plugin lands here.
        connected = is_plugin_connected(device_token)
        (logger.error if connected else logger.warning)(
            f"[FCM] no fcm_token for {device_token[:8]}... – skipping push"
            + (" (plugin CONNECTED: push routing broken)" if connected else "")
        )
        return

    # Don't waste a network round-trip (and log an alarming 404) on a token
    # that cannot possibly be real — see is_valid_fcm_token.
    from routers.push import is_valid_fcm_token  # local import: avoids a cycle

    if not is_valid_fcm_token(fcm_token):
        logger.warning(
            f"[FCM] implausible fcm_token (len={len(fcm_token)}) for "
            f"{device_token[:8]}... – skipping push; device must re-register"
        )
        return

    if not FCM_PROJECT_ID:
        logger.info(f"[FCM STUB] push → {device_token[:8]}... title={title!r} body={body!r}")
        return

    try:
        import google.auth
        import google.auth.transport.requests

        credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/firebase.messaging"]
        )
        credentials.refresh(google.auth.transport.requests.Request())
        access_token = credentials.token
    except Exception as exc:
        logger.error(f"[FCM] credential error: {exc}")
        return

    payload_data = {k: str(v) for k, v in (data or {}).items()}

    # The Flutter background isolate (`_firebaseMessagingBackgroundHandler`)
    # only speaks when the DATA payload carries `type`, `message` and
    # `urgency`. Callers previously sent only {task_id, run_id, signal}, so the
    # handler's `type == 'herald_burst' || 'herald_question'` check never
    # matched and **no background push was ever spoken** — the whole
    # app-is-closed audio path was dead. Derive the contract here so every
    # caller gets it right.
    signal = payload_data.get("signal", "")
    payload_data.setdefault(
        "type",
        "herald_question" if signal == "QUESTION" else "herald_burst",
    )
    payload_data.setdefault("message", body or title)
    payload_data.setdefault(
        "urgency", "high" if signal == "QUESTION" else "low"
    )

    payload: dict = {
        "message": {
            "token": fcm_token,
            "notification": {"title": title, "body": body or ""},
            "data": payload_data,
            # `content_available` wakes the background isolate on a killed app;
            # without it iOS silently drops the wake-up and Android delivery is
            # best-effort only.
            "android": {"priority": "high"},
            "apns": {
                "headers": {"apns-priority": "10"},
                "payload": {"aps": {"content-available": 1, "sound": "default"}},
            },
        }
    }
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"https://fcm.googleapis.com/v1/projects/{FCM_PROJECT_ID}/messages:send",
                headers={"Authorization": f"Bearer {access_token}"},
                json=payload,
                timeout=10.0,
            )
            # A 404 (or UNREGISTERED) means FCM has permanently retired this
            # registration — the app was uninstalled, or the token was rotated
            # or restored onto a different install. Retrying it forever just
            # fills the log with scary 404s and hides real failures, so drop it
            # and let the device re-register. This is what keeps the `devices`
            # collection from silently accumulating dead tokens.
            if resp.status_code == 404 or "UNREGISTERED" in resp.text.upper():
                # A plugin streaming for this device RIGHT NOW means a live
                # agent is producing pushes that now have nowhere to go — the
                # app registered its current FCM token somewhere else (#263:
                # the phone registered under one machine's device token only,
                # so the other machine's doc held a token FCM had retired).
                # That is an outage, not housekeeping: ERROR so it alerts.
                if is_plugin_connected(device_token):
                    logger.error(
                        f"[FCM] PUSH ROUTING BROKEN: token for "
                        f"{device_token[:8]}... is UNREGISTERED while its "
                        f"plugin is connected — clearing it; this machine's "
                        f"pushes are dropped until the app re-registers "
                        f"under {device_token[:8]}..."
                    )
                else:
                    logger.warning(
                        f"[FCM] token for {device_token[:8]}... is no longer "
                        f"registered — clearing it (device must re-register)"
                    )
                try:
                    db.collection("devices").document(device_token).update(
                        {"fcm_token": None}
                    )
                except Exception as clear_exc:
                    logger.warning(f"[FCM] could not clear stale token: {clear_exc}")
                return
            resp.raise_for_status()
        logger.info(f"[FCM] push sent to {device_token[:8]}...")
    except Exception as exc:
        logger.error(f"[FCM] send failed for {device_token[:8]}...: {exc}")


async def _event_generator(
    queue: asyncio.Queue,
    heartbeat_interval: float = 25,
    max_lifetime: float | None = None,
    busy=None,
):
    """
    Async generator that yields SSE-formatted strings from *queue*.
    Sends a keep-alive heartbeat comment every *heartbeat_interval* seconds —
    the plugin treats ~60 s of silence as a dead connection and reconnects.

    With *max_lifetime*, the stream ends once it is that old AND nothing is
    queued (so a pending forward is never dropped), which makes the client
    reconnect and land on whichever instance is serving now; ``busy()``
    returning True defers that (forwards in flight). Ends at once on
    the ``_CLOSE_STREAM`` sentinel. Exits cleanly on cancellation.
    """
    started = time.monotonic()
    queue._herald_recycled = False  # type: ignore[attr-defined]

    def _expired() -> bool:
        return (
            max_lifetime is not None
            and time.monotonic() - started >= max_lifetime
            and queue.empty()
            and not (busy and busy())
        )

    while True:
        wait = heartbeat_interval
        if max_lifetime is not None:
            remaining = max_lifetime - (time.monotonic() - started)
            wait = max(0.0, min(wait, remaining)) if remaining > 0 else wait
        try:
            data = await asyncio.wait_for(queue.get(), timeout=wait)
            if data is _CLOSE_STREAM:
                return
            yield f"data: {json.dumps(data)}\n\n"
        except asyncio.TimeoutError:
            if _expired():
                queue._herald_recycled = True  # type: ignore[attr-defined]
                return
            yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            return
        if _expired():
            queue._herald_recycled = True  # type: ignore[attr-defined]
            return


# ---------------------------------------------------------------------------
# Public helper – dispatch an A2A task to a connected plugin
# ---------------------------------------------------------------------------

async def dispatch_task(device_token: str, task: A2ATask) -> None:
    """
    Deliver *task* to the plugin identified by *device_token*.

    If the plugin has an active SSE connection the task is pushed immediately
    via the in-memory queue.  If not, it is persisted in Firestore with
    status='queued' so the plugin can replay it on the next /tunnel/events
    connection via Last-Event-ID.
    """
    from services import edge_client  # noqa: PLC0415

    if device_token in _plugin_queues:
        await _plugin_queues[device_token].put(
            {"type": "task", "task": task.model_dump()}
        )
        logger.info(f"[dispatch_task] task {task.task_id} enqueued for {device_token[:8]}...")
    elif await edge_client.deliver(device_token, {"type": "task", "task": task.model_dump()}):
        logger.info(f"[dispatch_task] task {task.task_id} delivered via edge to {device_token[:8]}...")
    else:
        db = get_db()
        db.collection("tasks").document(task.task_id).set(
            {**task.model_dump(), "status": "queued", "queued_at": time.time()}
        )
        logger.info(
            f"[dispatch_task] plugin {device_token[:8]}... offline – "
            f"task {task.task_id} stored as queued"
        )


# ---------------------------------------------------------------------------
# POST /tunnel/connect
# ---------------------------------------------------------------------------

@router.post("/connect", summary="Plugin registers and sends AgentCard")
async def tunnel_connect(req: TunnelConnectRequest):
    """
    Called by the hermes-herald plugin on startup.
    Verifies the device exists, caches the AgentCard, and returns the SSE URL.
    """
    _require_device(req.device_token)

    from routers import plugin_release  # noqa: PLC0415

    db = get_db()
    fields = {
        "agent_card": req.agent_card,
        "hermes_version": req.hermes_version,
        "last_seen": time.time(),
    }
    plugin_version = (req.plugin_version or "").strip()[:32]
    if plugin_version:
        # Version telemetry: GET /relay/plugin/versions counts these.
        fields["plugin_version"] = plugin_version
        fields["plugin_version_at"] = fields["last_seen"]
    hu = plugin_release.clean_hermes_update(req.hermes_update)
    if hu:
        fields["hermes_update"] = hu
    db.collection("devices").document(req.device_token).update(fields)
    logger.info(
        f"[tunnel/connect] device={req.device_token[:8]}... "
        f"hermes_version={req.hermes_version} plugin_version={plugin_version or '-'}"
    )
    out: dict = {"ok": True, "tunnel_url": "/tunnel/events"}
    # Tells a 0.8.0+ machine a newer release exists, so it checks now instead
    # of at its next 6-hourly check. A hint: it still verifies the signature.
    h = plugin_release.hint()
    if h:
        out["plugin"] = h
    return out


# ---------------------------------------------------------------------------
# GET /tunnel/events  – SSE stream Cloud → Plugin
# ---------------------------------------------------------------------------

@router.get("/events", summary="Plugin subscribes to SSE task stream")
async def tunnel_events(
    device_token: Optional[str] = Query(None, description="Device token (query param auth)"),
    authorization: Optional[str] = Header(None),
    last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
):
    """
    Long-lived SSE stream consumed by the hermes-herald plugin.

    Authentication: pass *device_token* as a query param **or** as a Bearer token
    in the ``Authorization`` header.

    On reconnect, supply ``Last-Event-ID`` to trigger replay of any tasks that
    were queued in Firestore while the plugin was offline.
    """
    # Resolve token from query param or Bearer header
    token: Optional[str] = device_token
    if not token and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1]
    if not token:
        raise HTTPException(
            status_code=400,
            detail="device_token required via query param or Authorization: Bearer <token>",
        )

    _require_device(token)

    # Re-attach to a queue we recycled moments ago, so anything a phone sent
    # during the reconnect gap is delivered rather than lost.
    queue = _plugin_queues.get(token)
    if queue is None or id(queue) not in _orphaned:
        queue = asyncio.Queue()
    _orphaned.discard(id(queue))
    _plugin_queues[token] = queue
    logger.info(f"[tunnel/events] plugin connected: {token[:8]}...")

    # Replay tasks queued while plugin was offline
    if last_event_id is not None:
        try:
            db = get_db()
            queued = (
                db.collection("tasks")
                .where("device_token", "==", token)
                .where("status", "==", "queued")
                .order_by("queued_at")
                .stream()
            )
            for doc in queued:
                t = doc.to_dict()
                await queue.put({"type": "task", "task": t})
                doc.reference.update({"status": "replayed"})
                logger.info(f"[tunnel/events] replayed task {doc.id} to {token[:8]}...")
        except Exception as exc:
            logger.warning(f"[tunnel/events] Last-Event-ID replay failed: {exc}")

    rev = revision()

    async def _generator():
        try:
            # First frame names who holds this stream, so the plugin can tell
            # when fresh requests are being served by someone else (a newer
            # revision) and move over. Older plugins ignore unknown types.
            hello = {"type": "hello", "revision": rev, "instance": INSTANCE_ID}
            yield f"data: {json.dumps(hello)}\n\n"
            async for chunk in _event_generator(
                queue,
                max_lifetime=TUNNEL_MAX_STREAM_S or None,
                busy=lambda: _inflight.get(token, 0) > 0,
            ):
                yield chunk
        finally:
            recycled = getattr(queue, "_herald_recycled", False)
            if recycled and TUNNEL_RECYCLE_GRACE_S > 0 and _plugin_queues.get(token) is queue:
                _orphaned.add(id(queue))
                asyncio.get_running_loop().call_later(
                    TUNNEL_RECYCLE_GRACE_S, _drop_orphan, token, queue
                )
                logger.info(f"[tunnel/events] recycled stream: {token[:8]}...")
            else:
                if _plugin_queues.get(token) is queue:
                    del _plugin_queues[token]
                logger.info(f"[tunnel/events] plugin disconnected: {token[:8]}...")

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Herald-Revision": rev,
            "X-Herald-Instance": INSTANCE_ID,
        },
    )


@router.get("/status", summary="Which revision/instance a fresh request reaches")
async def tunnel_status(device_token: Optional[str] = Query(None)):
    """Cheap probe the plugin polls to detect a stranded stream.

    Deliberately no Firestore read: it is polled every ~20 s per device and
    reveals nothing beyond what /hermes/health already does.
    """
    return {
        "revision": revision(),
        "instance": INSTANCE_ID,
        "connected": bool(device_token) and device_token in _plugin_queues,
    }


# ---------------------------------------------------------------------------
# POST /tunnel/update  – Plugin → Cloud classified events / results
# ---------------------------------------------------------------------------

@router.post("/http_response", summary="Plugin returns a forwarded HTTP response")
async def tunnel_http_response(req: HttpResponseRequest):
    """Completion half of the HTTP-over-SSE forwarding started by forward_http().

    The plugin receives ``{"type": "forward_request", ...}`` on its SSE stream,
    performs the call against its local Hermes, and POSTs the result here.
    """
    fut = _http_waiters.get(req.request_id)
    if fut is None or fut.done():
        # Late or duplicate reply — the proxy already gave up.
        return {"ok": False, "reason": "no_waiter"}

    if req.error:
        fut.set_result({"status": 502, "body": {"error": req.error}, "headers": {}})
    else:
        fut.set_result(
            {"status": req.status, "body": req.body, "headers": req.headers or {}}
        )
    return {"ok": True}


@router.post("/http_stream", summary="Plugin streams an incremental response chunk")
async def tunnel_http_stream(req: HttpStreamChunkRequest):
    """Incremental half of a STREAMING forward started by ``open_stream()``.

    The plugin POSTs each SSE chunk here the moment its local Hermes produces
    it, so spoken checkpoints reach the user DURING a long run rather than all
    at once when it ends. ``done=True`` closes the stream.
    """
    q = _stream_waiters.get(req.request_id)
    if q is None:
        return {"ok": False, "reason": "no_waiter"}
    if req.chunk:
        await q.put(req.chunk)
    if req.done:
        await q.put(None)  # end-of-stream sentinel
    return {"ok": True}


@router.post("/update", summary="Plugin sends classified events / task results")
async def tunnel_update(req: TunnelUpdateRequest):
    """
    Receives a classified Hermes event from the plugin.

    - Always persists to Firestore ``tasks/{task_id}/updates/{seq}``.
    - ``MILESTONE``: updates task status to *working* in Firestore.
    - ``QUESTION``: updates task status to *input_required* + sends FCM push.
    - ``DONE``: updates task status to *completed* + sends FCM push.
    - All signals except ``IGNORE``: forwarded to active Flutter SSE monitor.
    """
    _require_device(req.device_token)

    db = get_db()

    # task_id is expected inside the event payload; fall back to run_id
    task_id: str = req.event.get("task_id") or req.run_id

    # --- Persist update ---
    try:
        db.collection("tasks").document(task_id).collection("updates").document(
            str(req.seq)
        ).set(
            {
                "seq": req.seq,
                "signal": req.signal,
                "event": req.event,
                "summary": req.summary,
                "spoken_text": req.spoken_text,
                "received_at": time.time(),
            }
        )
    except Exception as exc:
        logger.error(f"[tunnel/update] Firestore write failed: {exc}")
        raise HTTPException(status_code=500, detail="Firestore write failed")

    # --- Update task document status ---
    try:
        if req.signal == "MILESTONE":
            db.collection("tasks").document(task_id).set(
                {"status": "working", "last_milestone_seq": req.seq, "run_id": req.run_id},
                merge=True,
            )
        elif req.signal == "QUESTION":
            db.collection("tasks").document(task_id).set(
                {"status": "input_required", "run_id": req.run_id},
                merge=True,
            )
        elif req.signal == "DONE":
            db.collection("tasks").document(task_id).set(
                {"status": "completed", "completed_at": time.time(), "run_id": req.run_id},
                merge=True,
            )
    except Exception as exc:
        logger.warning(f"[tunnel/update] task status update failed (signal={req.signal}): {exc}")

    # --- FCM push for QUESTION / DONE / spoken MILESTONE ---
    #
    # MILESTONE only pushes when the plugin attached ``spoken_text``. The
    # plugin's PushTriggerPolicy is the rate limiter, so by the time a
    # milestone carries spoken text it has already been judged worth saying.
    # Without this branch a long-running task was silent from start to finish
    # while the app was closed — the user heard nothing for an hour, then
    # "Task complete".
    if req.signal == "QUESTION":
        # A blocked run is the one case worth RINGING the device: Hermes cannot
        # continue until the user answers. `herald_call` makes the client raise
        # a real incoming call (full-screen intent over the lockscreen) instead
        # of a notification that can sit unread for an hour.
        #
        # The server does not — and cannot — dial the phone: a swiped-away app
        # has no listening process. This push is what wakes it; the CLIENT then
        # presents the call and redials WebRTC on accept. Same model as
        # Teams/Meet.
        await _send_fcm(
            req.device_token,
            title="Hermes needs your input",
            body=req.spoken_text or "",
            data={
                "task_id": task_id,
                "run_id": req.run_id,
                "signal": req.signal,
                "type": "herald_call",
                "message": req.spoken_text or "Hermes needs your input",
                "urgency": "high",
                # Hands-free: answer automatically so the user doesn't have to
                # take the phone out. The client still shows the call UI briefly
                # so it can be declined.
                "auto_answer": "true" if _AUTO_ANSWER else "false",
            },
        )
    elif req.signal == "DONE":
        # The FCM data payload is a CONTRACT: the client's handler dispatches on
        # `type` and speaks `message`/`urgency`. A payload without them is
        # delivered by FCM, logged here as a success, and then silently dropped
        # by the client — which is exactly how "a long task finished and the
        # user was never told" happens. Send the full envelope.
        summary = req.summary or req.spoken_text or "Your task is done."
        await _send_fcm(
            req.device_token,
            title="Task complete",
            body=summary,
            data={
                "task_id": task_id,
                "run_id": req.run_id,
                "signal": req.signal,
                "session_id": getattr(req, "session_id", "") or "",
                "type": "herald_burst",
                "message": summary,
                # A finished task the user walked away from is worth speaking
                # aloud, but it must not preempt live speech the way an
                # approval does — the work is already complete.
                "urgency": "low",
            },
        )
    elif req.signal == "MILESTONE" and req.spoken_text:
        await _send_fcm(
            req.device_token,
            title="Still working",
            body=req.spoken_text,
            data={
                "task_id": task_id,
                "run_id": req.run_id,
                "signal": req.signal,
                "session_id": getattr(req, "session_id", "") or "",
                "type": "herald_burst",
                "message": req.spoken_text,
                "urgency": "low",
            },
        )

    # --- Forward to Flutter SSE monitor (skip IGNORE) ---
    if req.signal != "IGNORE":
        flutter_q = _flutter_queues.get(req.device_token, {}).get(req.run_id)
        if flutter_q is not None:
            payload = {
                "type": "update",
                "seq": req.seq,
                "signal": req.signal,
                "event": req.event,
                "summary": req.summary,
                "spoken_text": req.spoken_text,
            }
            try:
                flutter_q.put_nowait(payload)
            except asyncio.QueueFull:
                logger.warning(
                    f"[tunnel/update] Flutter queue full for "
                    f"{req.device_token[:8]}... run={req.run_id}"
                )

    logger.info(
        f"[tunnel/update] device={req.device_token[:8]}... "
        f"run={req.run_id} seq={req.seq} signal={req.signal}"
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# GET /monitor/{device_token}/{run_id}  – SSE stream Cloud → Flutter
# Mounted on monitor_router (prefix="") in main.py
# ---------------------------------------------------------------------------

@monitor_router.get(
    "/monitor/{device_token}/{run_id}",
    summary="Flutter monitors a run via SSE",
)
async def monitor_run(device_token: str, run_id: str):
    """
    Flutter opens this endpoint to receive live filtered events for a specific run.
    Events are forwarded here from POST /tunnel/update (all signals except IGNORE).
    """
    _require_device(device_token)

    queue: asyncio.Queue = asyncio.Queue(maxsize=256)

    if device_token not in _flutter_queues:
        _flutter_queues[device_token] = {}
    _flutter_queues[device_token][run_id] = queue
    logger.info(f"[monitor] Flutter connected: device={device_token[:8]}... run={run_id}")

    async def _generator():
        try:
            async for chunk in _event_generator(queue):
                yield chunk
        finally:
            run_map = _flutter_queues.get(device_token, {})
            if run_map.get(run_id) is queue:
                del run_map[run_id]
            if not run_map and device_token in _flutter_queues:
                del _flutter_queues[device_token]
            logger.info(
                f"[monitor] Flutter disconnected: device={device_token[:8]}... run={run_id}"
            )

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# POST /tunnel/dispatch  – Cloud/test injects an A2A task to a device
# ---------------------------------------------------------------------------

class DispatchRequest(BaseModel):
    """Body of ``POST /tunnel/dispatch``."""
    device_token: str
    task: A2ATask


# ---------------------------------------------------------------------------
# POST /tunnel/approval  – Flutter sends approve/deny for a QUESTION event
# ---------------------------------------------------------------------------

class ApprovalRequest(BaseModel):
    """Body of ``POST /tunnel/approval``: the user's answer to a QUESTION."""
    device_token: str
    run_id: str
    approved: bool
    message: Optional[str] = None   # optional free-text response


@router.get("/pending_approvals", summary="Plugin fetches offline-queued approvals on reconnect")
async def get_pending_approvals(device_token: str = Query(...)):
    """
    Called by the plugin on reconnect.  Returns any approval decisions that
    arrived while the plugin was offline and clears them from Firestore.
    """
    _require_device(device_token)
    db = get_db()
    col = db.collection("devices").document(device_token).collection("pending_approvals")
    docs = list(col.stream())
    items = []
    for doc in docs:
        items.append(doc.to_dict())
        doc.reference.delete()   # consume once delivered
    logger.info("[pending_approvals] device=%s delivered=%d", device_token[:8], len(items))
    return {"items": items}


@router.post("/approval", summary="Flutter approves/denies a QUESTION")
async def tunnel_approval(req: ApprovalRequest):
    """
    When the plugin emits a QUESTION signal, Flutter receives it via the
    monitor SSE stream and presents an approve/deny sheet.  The user's
    decision is POSTed here; we forward it back to the plugin's SSE queue
    so Hermes can continue (or abort) the task.
    """
    _require_device(req.device_token)

    # Build an A2A approval task and push it to the plugin queue
    approval_payload = {
        "type": "approval_response",
        "run_id": req.run_id,
        "approved": req.approved,
        "message": req.message,
        "timestamp": time.time(),
    }

    from services import edge_client  # noqa: PLC0415

    q = _plugin_queues.get(req.device_token)
    if q:
        await q.put(json.dumps({"event": "approval", "data": approval_payload}))
        logger.info(
            f"[approval] device={req.device_token[:8]}... run={req.run_id} approved={req.approved}"
        )
    elif await edge_client.deliver(req.device_token, {"type": "approval", "data": approval_payload}):
        logger.info(f"[approval] delivered via edge: run={req.run_id} approved={req.approved}")
    else:
        # Plugin offline — persist in Firestore so it picks up on reconnect
        db = get_db()
        db.collection("devices").document(req.device_token) \
          .collection("pending_approvals").add(approval_payload)
        logger.warning(
            f"[approval] Plugin offline — stored in Firestore: run={req.run_id}"
        )

    # Also forward to any Flutter monitor subscribers (so the UI updates)
    run_map = _flutter_queues.get(req.device_token, {})
    flutter_q = run_map.get(req.run_id)
    if flutter_q:
        approval_event = {
            "signal": "APPROVAL_SENT",
            "run_id": req.run_id,
            "approved": req.approved,
        }
        await flutter_q.put(
            json.dumps({"event": "approval_sent", "data": approval_event})
        )

    return {"ok": True, "queued": q is not None}


@router.post("/dispatch", summary="Inject an A2A task to a connected plugin")
async def tunnel_dispatch(req: DispatchRequest):
    """
    Used by Herald Cloud (and tests) to push a task to a plugin.
    If online the task is enqueued on its SSE stream immediately.
    If offline it is stored in Firestore with status=queued.
    """
    _require_device(req.device_token)
    await dispatch_task(req.device_token, req.task)
    return {"ok": True, "task_id": req.task.task_id}
