# Extending Herald Relay and Herald Bridge

There are three places to add behavior:

| You want to | Add | Where |
|---|---|---|
| Let the app do something on the user's computer | a door | `plugin/herald_relay/local_<name>.py` |
| Add a route to the relay service | a router | `backend/routers/<name>.py` |
| React to a Hermes session event inside the Hermes gateway | a plugin hook | `plugin/herald_relay/plugin.py` |

Read [ARCHITECTURE.md](../ARCHITECTURE.md) first. Most features are doors.

## Add a door

A door is a path under `/_herald/` that the Bridge answers on the user's computer. The relay needs no change: it already forwards every path under `/hermes/d/<device_token>/` to the Bridge.

[examples/hello_door/local_hello.py](../examples/hello_door/local_hello.py) is a complete door in 45 lines, and [test_local_hello.py](../examples/hello_door/test_local_hello.py) is its test. Run it:

```bash
python -m pytest -q examples
```

The example answers `GET [/p/<profile>]/_herald/hello` with `{"hello": "<profile>"}`:

```python
_ROUTE = re.compile(
    r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/hello/?$")


def matches(path: str) -> bool:
    return _ROUTE.match((path or "").split("?", 1)[0]) is not None


async def handle(method, path, headers, body, *, hermes_url):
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
```

### The rules every door follows

1. **Two functions.** `matches(path) -> bool` and `async handle(method, path, headers, body, **context) -> (status, json_body)`.
2. **Check the key before anything else.** `_caller_owns` presents the caller's own `Authorization` header to local Hermes for the profile named in the path. Do not read a file, start a process or look at the body before it returns true. Never use the machine's own key on the caller's behalf.
3. **Scope to the profile.** The optional `/p/<profile>` prefix selects a Hermes profile. Work only inside that profile's home folder.
4. **Return JSON with a stable `error` code.** The app reads the code, not the message.
5. **Log no content.** Status and sizes are fine. Paths, message text and keys are not.
6. **Use Hermes' own code for Hermes' own data.** To touch the vault, memory or sessions, run a helper script with Hermes' interpreter and pass the job on stdin. `local_memory.py` with `memory_edit.py` is a short pair to copy.

### Wire it into the Bridge

The example is deliberately not wired in. To ship a real door:

1. Put the module in `plugin/herald_relay/local_<name>.py`.
2. Add it to `is_local_door` in `plugin/herald_relay/__init__.py`. This is the one list both transports use to decide that the Bridge answers a path.
3. Add a branch for it in `HeraldRelayClient.screen_request` in `plugin/herald_relay/relay_client.py`, and pass the context it needs (`hermes_url`, `hermes_home`, `hermes_python`).
4. Add the module name to the list in `cmd_selfcheck` in `plugin/herald_relay/tunnel_cli.py`. A staged update must import it before it replaces the running version.
5. Add `plugin/tests/test_local_<name>.py`. Assert `is_local_door(path)`, the answer for the owner, 401 for a missing key and for another profile's key, and 405 for a wrong method.

An older Bridge does not know your path and passes it to Hermes, which answers 404. Make the app treat 404 as "this computer's Bridge is too old".

## Add a relay route

Add a router and mount it. This one reports how many machines are connected:

```python
# backend/routers/fleet.py
"""Fleet size, for a status page."""
from fastapi import APIRouter

from routers import tunnel

router = APIRouter(prefix="/fleet", tags=["fleet"])


@router.get("/size")
async def fleet_size():
    """Number of machines that hold a tunnel on this instance."""
    return {"connected": tunnel.plugin_connected_count()}
```

```python
# backend/main.py
from routers import fleet  # noqa: E402
app.include_router(fleet.router)
```

Mount it before `hermes_proxy.router` if its path starts with `/hermes/`, because the proxy has a catch-all route.

Test it with the in-process client the other relay tests use:

```python
# backend/tests/test_fleet.py
import pytest
from httpx import ASGITransport, AsyncClient

from main import app


@pytest.mark.asyncio
async def test_fleet_size_counts_tunnels():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/fleet/size")
    assert r.status_code == 200
    assert r.json() == {"connected": 0}
```

Things to decide for a relay route:

- **Who may call it.** A route that acts for one machine takes the device token. A route that reaches the agent must require the agent key (`_keyed_headers` in `hermes_proxy.py`). An operator route must call `_require_ops` as `plugin_release.py` does.
- **State.** The tunnel registry is in memory and belongs to one instance. Anything that must survive a restart goes through `get_db()`.
- **Old clients.** Add fields; do not rename or remove them.

To reach a machine from a route, use `tunnel.forward_http(device_token, method, path, body, headers)`. It raises `ConnectionError` when the machine has no tunnel here.

## Add a plugin hook

`plugin/herald_relay/plugin.py` is the Hermes plugin entry point. Hermes imports the module named by the `hermes_agent.plugins` entry point and calls `register(ctx)`:

```python
def _on_session_end(**_kwargs) -> None:
    """Runs when a Hermes session ends."""
    logger.info("herald-relay: session ended")


def register(ctx) -> None:
    ...
    ctx.register_hook("on_session_end", _on_session_end)
```

Three rules, each learned from a bug:

- **A hook is a plain `def`.** Hermes calls hooks without `await`. An `async def` hook returns a coroutine that nobody runs, and nothing is logged. To do async work, schedule it with `_spawn()`.
- **`register()` does not start anything.** It can run before an event loop exists. Start long-lived work from a hook.
- **Use a hook name Hermes knows.** Hermes ignores an unknown name with only a warning. `plugin/tests/test_plugin_registration.py` checks the names and checks that every hook is synchronous. Extend it when you add a hook.

`on_session_start` fires only when a new conversation begins, not on every message. Anything that must always run belongs in `herald-tunnel run` (`cmd_run` in `tunnel_cli.py`), which does not depend on a session.

## Add a `herald-tunnel` subcommand

Subcommands are registered in `main()` in `plugin/herald_relay/tunnel_cli.py`. Write a `cmd_<name>(args) -> int` function, add a parser with `sub.add_parser(...)`, and set `func=cmd_<name>`. `secure_entry_cli.py` shows a subcommand that lives in its own module.
