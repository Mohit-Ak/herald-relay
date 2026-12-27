"""Edge tunnel: the device side of the Herald edge relay.

Holds ONE outbound WebSocket to the edge (a Cloudflare Durable Object per
device) and answers relayed HTTP requests against the local Hermes
api_server. Compared with the SSE tunnel (relay_client.py) it:

* costs the edge nothing while idle — the edge object hibernates and our
  keepalive ``ping`` is answered by the runtime without waking it;
* carries a request's response back on the same socket, chunk by chunk, so a
  streaming run is one frame per SSE line instead of one HTTPS POST per line;
* cancels the local read when the caller hangs up, while the Hermes run itself
  keeps going and can be resumed with ``Last-Event-ID``.

Wire protocol: see edge/src/index.js.
"""
from __future__ import annotations

import asyncio
import codecs
import json
import logging
import time

import aiohttp

from .reconnect import STABLE_OPEN_S, retry_delay, wait_to_retry

logger = logging.getLogger("herald.edge")

# Keepalive = WebSocket PROTOCOL ping frames (RFC 6455 §5.5.2), not text
# messages. Cloudflare does not bill incoming protocol pings and they never wake
# a hibernated Durable Object, so an idle device costs nothing. 50 s stays under
# Cloudflare's 100 s idle cutoff and typical NAT/carrier timeouts (2-5 min).
# aiohttp closes the socket if a pong is late, which triggers reconnect.
PING_INTERVAL_S = 50.0
BACKOFF_MAX_S = 60.0
# Largest `chunk` frame for an answer the tunnel builds itself.
LOCAL_ANSWER_PIECE = 256 * 1024
# Only these headers reach local Hermes (mirrors the edge's allowlist).
_FORWARD = ("authorization", "accept", "content-type", "last-event-id", "cookie", "x-herald-ai-csrf")


class EdgeTunnel:
    """One outbound WebSocket to the edge relay that answers relayed requests against local Hermes."""
    def __init__(self, edge_url: str, device_token: str, hermes_url: str,
                 hermes_key: str = "") -> None:
        self.edge_url = edge_url.rstrip("/")
        self.device_token = device_token
        self.hermes_url = hermes_url.rstrip("/")
        self.hermes_key = hermes_key
        self.on_event = None    # optional async callback(dict) for server pushes
        self.on_connect = None  # optional async callback() after each (re)connect
        # optional async callback(method, path, headers, body) -> (status, dict):
        # the app's "show me this computer's screen" calls, answered here.
        self.on_screen = None
        # Requests being answered right now; a Herald Bridge update waits
        # for zero before it restarts the tunnel (bridge_update.py).
        self.inflight = 0
        self._inflight: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()
        self.connected = asyncio.Event()
        self._session_stable = False

    # ------------------------------------------------------------------ public
    async def run_forever(self) -> None:
        """Connect and serve until ``stop()``; reconnect with jittered backoff."""
        attempt = 0
        async with aiohttp.ClientSession() as http:
            self._http = http
            while not self._stop.is_set():
                self._session_stable = False
                try:
                    await self._session(http)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("edge tunnel dropped: %s", exc)
                finally:
                    self.connected.clear()
                if self._stop.is_set():
                    break
                if self._session_stable:
                    attempt = 0
                delay = retry_delay(attempt, first=2.0, cap=BACKOFF_MAX_S)
                attempt += 1
                await wait_to_retry(self._stop, delay)

    async def stop(self) -> None:
        """Stop reconnecting and cancel requests in flight."""
        self._stop.set()
        for t in list(self._inflight.values()):
            t.cancel()

    # --------------------------------------------------------------- internals
    async def _session(self, http: aiohttp.ClientSession) -> None:
        url = self.edge_url.replace("https://", "wss://").replace("http://", "ws://")
        async with http.ws_connect(
            f"{url}/agent/connect",
            headers={"Authorization": f"Bearer {self.device_token}"},
            heartbeat=PING_INTERVAL_S,
            max_msg_size=0,
        ) as ws:
            logger.info("edge tunnel connected: %s", self.edge_url)
            opened_at = time.monotonic()
            self.connected.set()
            self._ws = ws
            if self.on_connect:
                asyncio.create_task(self.on_connect())
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self._dispatch(ws, msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
            finally:
                self._session_stable = time.monotonic() - opened_at >= STABLE_OPEN_S
                for t in list(self._inflight.values()):
                    t.cancel()
                self._inflight.clear()

    def _dispatch(self, ws, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        kind = msg.get("t")
        if kind == "req":
            rid = msg.get("id", "")
            task = asyncio.create_task(self._serve(ws, msg))
            self._inflight[rid] = task
            task.add_done_callback(lambda _t, r=rid: self._inflight.pop(r, None))
        elif kind == "cancel":
            task = self._inflight.get(msg.get("id", ""))
            if task:
                task.cancel()
        elif kind == "event" and self.on_event:
            asyncio.create_task(self.on_event(msg.get("data")))

    def _headers(self, forwarded: dict) -> dict:
        out = {k: v for k, v in (forwarded or {}).items() if k.lower() in _FORWARD and k.lower() not in ("cookie", "x-herald-ai-csrf")}
        # The caller's own key wins (per-profile keys on a multiplexed gateway);
        # fall back to this machine's key for callers that send none.
        if "authorization" not in {k.lower() for k in out} and self.hermes_key:
            out["Authorization"] = f"Bearer {self.hermes_key}"
        return out

    async def _serve(self, ws, msg: dict) -> None:
        self.inflight += 1
        try:
            await self._serve_one(ws, msg)
        finally:
            self.inflight -= 1

    async def _serve_one(self, ws, msg: dict) -> None:
        rid = msg.get("id", "")
        method = (msg.get("method") or "GET").upper()
        path = msg.get("path") or "/"
        body = msg.get("body")

        async def send(obj: dict) -> None:
            if not ws.closed:
                await ws.send_str(json.dumps(obj))

        try:
            from herald_relay import is_local_door  # noqa: PLC0415
            if self.on_screen and is_local_door(path):
                # The caller's own headers only: never this machine's key.
                from herald_relay import local_ai  # noqa: PLC0415
                own = {k: v for k, v in (msg.get("headers") or {}).items()
                       if k.lower() in _FORWARD and
                       (k.lower() not in ("cookie", "x-herald-ai-csrf") or local_ai.public_page(method, path))}
                status, answer = await self.on_screen(method, path, own, body)
                special = isinstance(answer, dict) and "__herald_page" in answer
                cookie = answer.pop("__herald_cookie", "") if isinstance(answer, dict) else ""
                response_headers = {"content-type": "text/html; charset=utf-8" if special else "application/json",
                                    "cache-control": "no-store", "referrer-policy": "no-referrer",
                                    "x-frame-options": "DENY", "x-content-type-options": "nosniff"}
                if special:
                    response_headers["content-security-policy"] = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
                if cookie:
                    response_headers["set-cookie"] = cookie
                await send({"t": "res", "id": rid, "status": status, "headers": response_headers})
                text = answer["__herald_page"] if special else json.dumps(answer)
                for i in range(0, len(text), LOCAL_ANSWER_PIECE) or [0]:
                    await send({"t": "chunk", "id": rid, "data": text[i:i + LOCAL_ANSWER_PIECE]})
                await send({"t": "end", "id": rid})
                return
            async with self._http.request(
                method,
                f"{self.hermes_url}{path}",
                data=body.encode() if isinstance(body, str) else None,
                headers=self._headers(msg.get("headers") or {}),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None),
            ) as resp:
                ctype = resp.headers.get("content-type", "")
                await send({"t": "res", "id": rid, "status": resp.status,
                            "headers": {"content-type": ctype} if ctype else {}})
                # Incremental decode: a network read can split a multi-byte
                # UTF-8 character; decoding pieces independently corrupts it.
                dec = codecs.getincrementaldecoder("utf-8")("replace")
                event_line = ""
                async for piece in resp.content.iter_any():
                    text = dec.decode(piece)
                    if path.endswith('/events') and len(event_line) < 16384:
                        event_line += text
                        lines = event_line.split('\n')
                        event_line = lines.pop()
                        for line in lines:
                            if line.startswith('data: ') and len(line) <= 8192:
                                try:
                                    from herald_relay import local_ai, tunnel_cli  # noqa: PLC0415
                                    event = json.loads(line[6:])
                                    if isinstance(event, dict):
                                        local_ai.observe_run_event(path, event, tunnel_cli.HERMES_HOME)
                                except (ValueError, AttributeError, TypeError):
                                    pass
                    if text:
                        await send({"t": "chunk", "id": rid, "data": text})
                tail = dec.decode(b"", final=True)
                if tail:
                    await send({"t": "chunk", "id": rid, "data": tail})
            await send({"t": "end", "id": rid})
        except asyncio.CancelledError:
            logger.info("edge: caller hung up on %s %s (run continues)", method, path)
            raise
        except Exception as exc:  # noqa: BLE001
            await send({"t": "err", "id": rid, "error": f"{type(exc).__name__}: {exc}"})
