import asyncio
import random
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from herald_relay import edge_tunnel, reconnect, relay_client


@pytest.mark.asyncio
async def test_legacy_backs_off_eof_error_and_rollover_until_live(monkeypatch):
    now = [1000.0]
    ceilings = []
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(random, "uniform", lambda low, high: ceilings.append(high) or 0)
    relay = relay_client.HeraldRelayClient("https://relay.invalid", "token", "http://local.invalid")
    attempts = 0

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": heartbeat\n\n"
            if attempts in (3, 4):
                now[0] += 30
            if attempts == 4:
                yield b": heartbeat\n\n"

    async def connect():
        nonlocal attempts
        attempts += 1
        if attempts == 6:
            await relay.stop()
            return
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Body())
        )) as client:
            async for _ in relay._event_stream(client):
                pytest.fail("heartbeat must not dispatch a task")
        if attempts in (2, 4):
            raise relay_client.StreamStranded("new instance")
        if attempts == 3:
            raise httpx.ReadTimeout("no second heartbeat")

    monkeypatch.setattr(relay, "_connect_and_stream", connect)
    await relay.run_forever()
    assert ceilings == [1, 2, 4, 1, 2]


@pytest.mark.asyncio
async def test_edge_backs_off_short_handshakes_and_resets_after_stable_open(monkeypatch):
    now = [1000.0]
    ceilings = []
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(random, "uniform", lambda low, high: ceilings.append(high) or 0)
    tunnel = edge_tunnel.EdgeTunnel("https://edge.invalid", "token", "http://local.invalid")
    attempts = 0

    class Socket:
        async def __aiter__(self):
            if attempts == 3:
                now[0] += 30
            if attempts == 2:
                raise OSError("short open broke")
            if attempts == 5:
                await tunnel.stop()
            return
            yield  # make this an async iterator with an empty body

    class Http:
        @asynccontextmanager
        async def ws_connect(self, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            yield Socket()
            if attempts == 1:
                now[0] += 30  # closing the socket does not count as time open

    @asynccontextmanager
    async def session():
        yield Http()

    monkeypatch.setattr(edge_tunnel.aiohttp, "ClientSession", session)
    await tunnel.run_forever()
    assert ceilings == [2, 4, 2, 4]
    assert not tunnel.connected.is_set()


@pytest.mark.asyncio
async def test_instance_probe_still_requires_two_mismatches_and_tolerates_old_relay(monkeypatch):
    relay = relay_client.HeraldRelayClient("https://relay.invalid", "token", "http://local.invalid")
    relay._stream_instance = "old"
    relay._running = True
    monkeypatch.setattr(relay_client, "_ROLLOVER_PROBE_S", 0)
    responses = [(404, {}), (200, {"instance": "new"}), (200, {"instance": "old"}),
                 (200, {"instance": "new"}), (200, {"instance": "new"})]
    seen = []

    def respond(request):
        seen.append(request.url.path)
        status, payload = responses.pop(0)
        return httpx.Response(status, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(relay_client.StreamStranded):
            await asyncio.wait_for(relay._rollover_watchdog(client), timeout=1)
    assert seen == ["/tunnel/status"] * 5
    assert not responses


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["legacy", "edge"])
async def test_stop_interrupts_tunnel_backoff(kind, monkeypatch):
    retrying = asyncio.Event()
    attempts = 0

    def draw(low, high):
        assert low == 0
        retrying.set()
        return high

    async def fail(*args):
        nonlocal attempts
        attempts += 1
        raise OSError("dial failed")

    monkeypatch.setattr(random, "uniform", draw)
    if kind == "legacy":
        tunnel = relay_client.HeraldRelayClient("https://relay.invalid", "token", "http://local.invalid")
        monkeypatch.setattr(tunnel, "_connect_and_stream", fail)
    else:
        tunnel = edge_tunnel.EdgeTunnel("https://edge.invalid", "token", "http://local.invalid")
        monkeypatch.setattr(tunnel, "_session", fail)
    running = asyncio.create_task(tunnel.run_forever())
    await asyncio.wait_for(retrying.wait(), timeout=0.5)
    await tunnel.stop()
    await asyncio.wait_for(running, timeout=0.5)
    assert attempts == 1


@pytest.mark.parametrize("first,cap", [(1.0, 30.0), (2.0, 60.0)])
def test_retry_delay_remains_capped_with_independent_draws(first, cap, monkeypatch):
    monkeypatch.setattr(random, "uniform", random.Random(4822).uniform)
    draws = [reconnect.retry_delay(1000, first=first, cap=cap) for _ in range(20)]
    assert len(set(draws)) == len(draws)
    assert all(0 <= delay <= cap for delay in draws)
