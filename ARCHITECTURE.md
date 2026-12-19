# Architecture

Herald lets a phone talk to a Hermes agent that runs on a computer behind a home router. The computer cannot accept connections, so it makes them. This document describes the parts in this repository and how a request travels between them.

## Parts

| Part | Folder | Runs on | Job |
|---|---|---|---|
| Herald Bridge | `plugin/` | the user's computer, next to Hermes | Dials the relay, answers relayed requests against local Hermes |
| Herald Relay | `backend/` | a server (FastAPI, port 8082) | Holds one tunnel per computer, proxies requests, sends push |
| Edge relay | `edge/` | Cloudflare Workers | Experimental second transport: one hibernating WebSocket per computer |
| Release tooling | `scripts/` | the releaser's machine | Builds the Bridge wheel and signs the release manifest |

The Herald app and the Herald backend are callers of the relay. They are not in this repository.

```
                         ┌───────────────────────────── Herald Relay (backend/) ─────────────────────────────┐
 Herald app              │                                                                                   │
 Herald backend ─HTTPS──▶│ /hermes/d/<device_token>/<path>   proxy (routers/hermes_proxy.py)                 │
                         │        │                                                                          │
                         │        ▼                                                                          │
                         │ tunnel registry (routers/tunnel.py): device_token → queue                         │
                         │        │   ▲                                                                      │
                         └────────┼───┼──────────────────────────────────────────────────────────────────────┘
               GET /tunnel/events │   │ POST /tunnel/http_response, /tunnel/http_stream, /tunnel/update
                 (SSE, outbound)  ▼   │ (outbound)
                         ┌────────────────────── Herald Bridge (plugin/) ──────────────────────┐
                         │ HeraldRelayClient (relay_client.py)                                 │
                         │   path under /_herald/ ?  ── yes ─▶ a door (local_*.py)             │
                         │                           ── no ──▶ local Hermes, 127.0.0.1:8642    │
                         └─────────────────────────────────────────────────────────────────────┘
```

## The tunnel

The Bridge runs as its own process, `herald-tunnel run`, kept alive by a systemd user unit (or by a Hermes scheduled job on machines without systemd). It does not depend on a Hermes chat session.

`HeraldRelayClient` in `plugin/herald_relay/relay_client.py` holds the tunnel:

1. `POST /tunnel/connect` registers the machine and reports the Bridge and Hermes versions.
2. `GET /tunnel/events` is a long server-sent event stream. The relay writes messages into it: `forward_request`, `task`, `approval`, `bridge_update`, `hermes_update`.
3. The Bridge answers with ordinary POSTs: `/tunnel/http_response` for one whole response, `/tunnel/http_stream` for one chunk of a streamed response, `/tunnel/update` for a classified run event.

Both directions are requests that the computer starts, so the tunnel works through NAT and most firewalls.

The relay keeps the tunnel registry in memory. Three mechanisms keep a tunnel on a live relay instance:

- The relay stamps each stream with its instance id. The Bridge asks `GET /tunnel/status` every ten seconds and reconnects when a fresh request reaches a different instance.
- The relay recycles each stream after `HERALD_TUNNEL_MAX_STREAM_S` (300 seconds), but never while a request is in flight.
- On `SIGTERM` the relay ends every stream at once, and each Bridge reconnects.

The Bridge reconnects with exponential backoff from 1 to 30 seconds. A stream that stays silent for 60 seconds counts as dead (the relay sends a heartbeat every 25 seconds).

### Other transports

- **WebSocket** (`/relay/connect`, `routers/relay.py`, `services/relay_manager.py`): the first transport. No current Bridge uses it. The proxy still falls back to it.
- **Edge** (`edge/src/index.js`, `plugin/herald_relay/edge_tunnel.py`, `services/edge_client.py`): each computer holds one WebSocket to a Cloudflare Durable Object, which hibernates while idle. When `HERALD_EDGE_URL` is set, the relay passes a request to the edge if the machine has no tunnel on the relay itself. `herald-tunnel run` does not use the edge. Only the standalone runner `plugin/herald_tunnel.py` does, when `herald.edge_url` is set. Treat it as experimental.

## Relay routes

| Route | Caller | Purpose |
|---|---|---|
| `POST /push/register` | app, `herald-tunnel setup` | Create or refresh a device record. Returns the device token |
| `POST /push/send` | tools | Send one notification to a device |
| `POST /tunnel/connect` | Bridge | Register on start |
| `GET /tunnel/events` | Bridge | The tunnel stream |
| `GET /tunnel/status` | Bridge | Which instance a fresh request reaches |
| `POST /tunnel/http_response`, `/tunnel/http_stream` | Bridge | Answer a forwarded request |
| `POST /tunnel/update` | Bridge | One classified run event |
| `POST /tunnel/dispatch` | cloud | Hand a task to a machine |
| `POST /tunnel/approval`, `GET /tunnel/pending_approvals` | app, Bridge | Approve or deny a question, and collect answers given while offline |
| `GET /monitor/{device_token}/{run_id}` | app | Live events of one run (SSE) |
| `ANY /hermes/d/{device_token}/{path}` | app, Herald backend | Proxy to the machine's Hermes |
| `ANY /hermes/{path}` | app | The same, with the token in a header or query parameter |
| `WS /tunnel/screen/{sid}`, `WS /hermes/d/{device_token}/_screen/{sid}` | Bridge, app | The two ends of one screen viewing |
| `GET /relay/plugin/manifest` | Bridge | The signed release manifest |
| `POST /relay/plugin/update-now`, `GET /relay/plugin/versions` | operator | Fleet tools. Need `X-Herald-Ops-Token` |
| `GET /billing/credits`, `POST /billing/key`, `POST /billing/credits/add` | app | Stored model API keys and credits |
| `GET /health` | anyone | Liveness and connected machine count |

`backend/main.py` mounts the routers. FastAPI serves the full schema at `/docs` on a running relay.

### A proxied request, step by step

1. The app sends `GET /hermes/d/<device_token>/v1/models` with `Authorization: Bearer <agent key>`.
2. `hermes_proxy.py` checks that the machine has a tunnel (503 `device_offline` if not) and that the request carries a key (401 `agent_key_required` if not).
3. `tunnel.forward_http` puts a `forward_request` message on the machine's queue and waits up to 30 seconds.
4. The Bridge reads the message from its stream. If the path is a door, the Bridge answers it. Otherwise it sends the request to local Hermes with the caller's own `Authorization` header.
5. The Bridge posts the result to `/tunnel/http_response`. The relay returns it to the app.

Run events use the streaming form: the Bridge posts each chunk to `/tunnel/http_stream` as Hermes produces it, so the app hears progress while a long run is still going.

## Doors: routes the Bridge answers

A door is a path under `/_herald/` (plus `/api/soul` and `/v1/skills`) that the Bridge answers on the computer. Local Hermes never sees the request. Doors exist for things Hermes has no API for.

| Module | Path | Purpose |
|---|---|---|
| `local_screen.py` | `/_herald/screen` | Watch or control the agent's screen |
| `local_files.py` | `/_herald/file` | Fetch a file the agent made |
| `local_inbox.py` | `/_herald/inbox` | Send a PDF from chat to the agent |
| `local_memory.py` | `/_herald/memory` | Show and edit saved memory |
| `local_passwords.py` | `/_herald/passwords` | Import a Chrome password export into the vault |
| `secure_entry.py` | `/_herald/secure-entry` | Type one password in the app, encrypted end to end |
| `local_bridge.py` | `/_herald/bridge` | Bridge version and "update now" |
| `local_profiles.py` | `/_herald/profiles` | Create a named Hermes profile |
| `local_agent_settings.py` | `/_herald/agent-settings` | Persona, skills, toolsets and MCP servers of a profile; GET lists each skill/toolset with description, group, source and last use; PATCH `{kind, names[], enabled}` switches many in one Hermes start |
| `local_model_default.py` | `/_herald/model-default` | A profile's default model |
| `local_context.py`, `local_session_branch.py` | `/_herald/sessions` | Context breakdown, and a branch of a conversation |
| `local_session_notes.py` | `/_herald/session-notes` | Add a scheduled job's result to a chat |
| `local_job_runs.py` | `/_herald/jobs` | Read a scheduled job's saved runs |
| `agent_info.py` | `/api/soul`, `/v1/skills` | Agent name and skills when Hermes cannot serve them |

Every door module has `matches(path)` and `handle(method, path, headers, body, ...)`. Two places list them: `is_local_door` in `plugin/herald_relay/__init__.py` and `HeraldRelayClient.screen_request`. Each module's docstring gives its exact paths and rules.

Work that must use Hermes' own code (the vault, memory, profiles) runs in a helper script (`*_helper.py`, `memory_edit.py`, `screen_pipe.py`) started with Hermes' interpreter and the profile's `HERMES_HOME`. The job goes in on stdin, never in arguments, and one JSON line comes back.

## Push

`plugin/herald_relay/event_classifier.py` sorts each Hermes run event into one of five signals:

| Signal | Meaning | What the relay does |
|---|---|---|
| `IGNORE` | Noise | Dropped by the Bridge |
| `ACCUMULATE` | Progress text | Forwarded to a live monitor |
| `MILESTONE` | A notable step | Forwarded; pushed only when the Bridge attached text to speak (`PushTriggerPolicy` decides) |
| `QUESTION` | The run is blocked on the user | High priority push |
| `DONE` | The run ended | Low priority push with a summary |

The Bridge posts each signal to `/tunnel/update`. The relay forwards it to any app watching `/monitor/...` and, for the signals above, sends a Firebase Cloud Messaging notification to the device's FCM token (`_send_fcm` in `routers/tunnel.py`). With `FCM_PROJECT_ID` unset the relay logs the push and sends nothing.

`/push/register` never replaces a stored FCM token with a missing or implausibly short one.

## Authentication

Three secrets exist, and they do different jobs.

**Device token.** `/push/register` creates it. It names a machine at the relay and appears in URLs. The tunnel routes accept it as proof that the caller is that machine. It does not grant access to the agent.

**Agent key.** This is Hermes' own `API_SERVER_KEY`. Each Hermes profile has one. The app holds the key of each agent it is paired with.

- The relay requires a key on every proxied request (`_keyed_headers` in `hermes_proxy.py`) but does not check its value. It forwards only `Authorization` (or `X-Hermes-Key`, rewritten to `Authorization`).
- Local Hermes checks the key for ordinary API paths.
- A door checks it first, by calling `<hermes>/[p/<profile>/]v1/models` with the caller's header (`_caller_owns` in `local_screen.py`). A door never substitutes the machine's own key.
- Creating a profile affects the whole machine, so that door accepts only the default profile's key.

**Operator token.** `HERALD_RELAY_OPS_TOKEN` guards the fleet routes. When it is unset those routes answer 404.

The relay ends TLS and sees request and response bodies. Secure entry is the exception (`secure_entry.py`): the app encrypts a password to a fresh X25519 key that lives only in the memory of a waiting process on the computer (HKDF-SHA256, AES-256-GCM). The request is signed by the Bridge with Ed25519 so the app can tell it came from the paired computer.

## Updates

### Bridge update channel

`plugin/herald_relay/bridge_update.py` keeps the Bridge current:

1. It fetches `GET /relay/plugin/manifest` on start, every six hours, and when the relay or the app asks.
2. The manifest is a [DSSE](https://github.com/secure-systems-lab/dsse) envelope. The Bridge verifies the Ed25519 signature against keys compiled into it (`TRUSTED_KEYS`), refuses an expired manifest, and refuses a version that is not newer than the one running.
3. A machine inside the release's `rollout_percent` slice downloads the wheel, checks its size and SHA-256, and installs it into a new venv under `~/.herald-relay-versions/<version>`. The new venv must pass `herald-tunnel selfcheck`.
4. When nothing has been in flight for 20 seconds, `~/.herald-relay` is switched to the new venv with one `rename(2)` and the process restarts.
5. The new version is on probation until it registers with the relay. If it crashes three times or cannot register, the switch is undone and the version is marked bad.

Only a venv that Herald owns is updated: `~/.herald-relay`, `~/.herald/venv` or `HERALD_BRIDGE_ROOT`. `migrate.py` moves a Bridge installed elsewhere into `~/.herald-relay` once. A source checkout installed with `pip install -e` is left alone.

### Signed releases

`scripts/release_plugin.py` runs on the releaser's machine. It builds the wheel, attaches it to a GitHub release (`plugin-v<version>`), signs the manifest and writes `backend/release/plugin-manifest.json`. The signing key is read from a secret manager into memory and never reaches the relay or this repository. The relay only serves the file.

A release starts at a small `rollout_percent` and is re-signed at 100 when the first machines are healthy. PyPI releases (`pypi-v<version>` tags) are built by `.github/workflows/pypi-publish.yml` with Trusted Publishing; no API token is stored.

### Hermes updates

From 0.9.0 the same manifest can name one tested Hermes release. `hermes_update.py` applies it only to a clean, official checkout that is strictly behind it, at an idle moment, and rolls back if health checks fail. [plugin/README.md](plugin/README.md) lists the rules.

## Hermes plugin entry point

The package also registers as a Hermes plugin (`plugin.py`, entry point group `hermes_agent.plugins`). `register(ctx)` binds `on_session_start` and `on_session_end`. This path starts the tunnel inside the Hermes gateway only when a new session begins, so the standalone `herald-tunnel run` process is the supported way to run the Bridge.

## Storage

The relay stores device records, queued tasks and pending approvals in Firestore. `services/firestore_client.py` also has an in-memory stand-in (`HERALD_INMEMORY_DB=1`) that tests and local development use.

The Bridge stores its settings in `~/.hermes/config.yaml` and its state under `~/.hermes/herald/`.

## Tests

| Suite | Command | Covers |
|---|---|---|
| Relay | `cd backend && python -m pytest -q` | Routes, tunnel rollover, push contract, release manifest |
| Bridge | `cd plugin && python -m pytest -q` | Doors, updater, migration, classifier, plugin registration |
| End to end | `python -m pytest -q tests` | A real relay process, a Bridge and a mock Hermes |
| Example | `python -m pytest -q examples` | The door in `docs/EXTENDING.md` |

The scripts in `edge/test/`, `backend/live_*.py` and `plugin/scripts/` are manual probes against live services. CI does not run them.
