"""The example door answers its owner and nobody else."""
import sys
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugin"))
import local_hello  # noqa: E402
from herald_relay import is_local_door  # noqa: E402


@pytest.fixture
async def hermes():
    """A stand-in for local Hermes: ``/v1/models`` answers 200 to the right key."""
    async def models(request):
        key = "work-key" if request.match_info.get("profile") else "default-key"
        ok = request.headers.get("Authorization") == f"Bearer {key}"
        return web.json_response({"data": []}, status=200 if ok else 401)

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_get("/p/{profile}/v1/models", models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    await runner.cleanup()


async def call(hermes, path, key="default-key", method="GET"):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return await local_hello.handle(method, path, headers, None, hermes_url=hermes)


def test_route():
    assert local_hello.matches("/_herald/hello")
    assert local_hello.matches("/p/work/_herald/hello?x=1")
    assert not local_hello.matches("/_herald/hello/more")
    assert not local_hello.matches("/v1/models")


@pytest.mark.asyncio
async def test_owner_is_answered(hermes):
    assert await call(hermes, "/_herald/hello") == (200, {"hello": "default"})
    assert await call(hermes, "/p/work/_herald/hello", key="work-key") == (200, {"hello": "work"})


@pytest.mark.asyncio
async def test_wrong_or_missing_key_is_refused(hermes):
    assert (await call(hermes, "/_herald/hello", key=None))[0] == 401
    assert (await call(hermes, "/_herald/hello", key="work-key"))[0] == 401
    assert (await call(hermes, "/p/work/_herald/hello"))[0] == 401


@pytest.mark.asyncio
async def test_only_get(hermes):
    assert (await call(hermes, "/_herald/hello", method="POST"))[0] == 405


def test_the_example_is_not_wired_into_the_bridge():
    """An example must not change what a released Bridge answers."""
    assert not is_local_door("/_herald/hello")
