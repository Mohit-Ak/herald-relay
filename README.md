# Herald Relay and Herald Bridge

Talk to a [Hermes](https://github.com/NousResearch/hermes-agent) agent on your own computer from your phone, without opening a port.

This repository holds the open source half of [Herald](https://heraldbridge.dev):

- **Herald Bridge** (`plugin/`): a small program you install next to Hermes. It dials out to a relay and answers requests against your local Hermes. Published on PyPI as [`herald-bridge`](https://pypi.org/project/herald-bridge/).
- **Herald Relay** (`backend/`): the FastAPI service the Bridge dials. It passes requests from the phone to the Bridge and sends push notifications.
- **Edge relay** (`edge/`): an experimental Cloudflare Worker that does the same job with one hibernating WebSocket per computer.

The Herald mobile app and the Herald backend that runs voice calls are closed source. They reach your agent only through the relay in this repository. See [How this relates to the Herald app](#how-this-relates-to-the-herald-app).

```
Herald app ──HTTPS──▶ Herald Relay ◀──outbound tunnel── Herald Bridge ──loopback HTTP──▶ Hermes
 (phone)              backend/                             plugin/                  127.0.0.1:8642
                         │
                         └── push notification ──▶ phone
```

The computer running Hermes opens the tunnel outbound; Hermes' API listens on loopback only. No public inbound port is needed. [ARCHITECTURE.md](ARCHITECTURE.md) has the details.

## Use it with the Herald app

You need the Herald app and a Linux, macOS or WSL computer with a supported Hermes installation. Hermes can be installed but not configured yet; setup creates the pairing key and starts its gateway with your consent. If Hermes is missing, setup prints its official install instructions and leaves the computer unchanged. [Start from nothing](https://heraldbridge.dev/docs/start-from-nothing) explains both paths. The short version:

```bash
python3 -m venv ~/.herald-relay
~/.herald-relay/bin/pip install -U herald-bridge
~/.herald-relay/bin/herald-tunnel setup     # confirm changes; prints a pairing QR and link
~/.herald-relay/bin/herald-tunnel doctor    # next step: agent, AI provider or gateway
~/.herald-relay/bin/herald-tunnel status    # checks local Hermes, relay and tunnel
```

Install into `~/.herald-relay`. It is the only place where the Bridge can update itself. A Bridge installed anywhere else moves itself there on `setup` or on its next start.

`setup --dry-run` previews the changes without installing anything, registering or touching Hermes. `setup` keeps an existing device token and key, so you can run it again safely. Use `herald-tunnel pair` to show the QR again. The pairing link contains an agent key: never share it publicly. Pass `--new-token` only when you intend to replace the token. On machines with systemd, user units stop at logout unless lingering is on: `sudo loginctl enable-linger $USER`.

## Quickstart from source

This takes about five minutes. It needs Python 3.11 or newer and git. It does not need a Herald account, a cloud project or a running Hermes.

```bash
git clone https://github.com/Mohit-Ak/herald-relay.git
cd herald-relay
python3 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements.txt -e "plugin[dev]"
```

Run the tests:

```bash
(cd backend && python -m pytest -q)     # relay
(cd plugin && python -m pytest -q)      # Bridge
python -m pytest -q tests examples      # end to end, and the extension example
```

Start a relay on your machine. `HERALD_INMEMORY_DB=1` replaces Firestore with a store in memory, so no credentials are needed:

```bash
cd backend
HERALD_INMEMORY_DB=1 uvicorn main:app --port 8082
```

In a second terminal, check it and register a device:

```bash
curl http://127.0.0.1:8082/health
curl -X POST http://127.0.0.1:8082/push/register \
  -H 'Content-Type: application/json' -d '{"platform": "linux", "plan": "self_hosted"}'
```

The second command prints a `device_token`. To connect a real Hermes to this relay, follow [Run a local relay against a local Hermes](CONTRIBUTING.md#run-a-local-relay-against-a-local-hermes).

## Configuration

### Herald Bridge

`herald-tunnel setup` writes the `herald:` block of `~/.hermes/config.yaml`:

| Key | Default | Meaning |
|---|---|---|
| `relay_url` | `https://herald-api.eventhorizonlabs.xyz` | The relay this machine dials |
| `device_token` | registered by `setup` | The address of this machine at the relay. Keep it private |
| `auto_update` | `true` | `false` keeps the installed Bridge version |
| `hermes_auto_update` | `true` | `false` stops the Bridge from updating Hermes |

Environment variables:

| Variable | Meaning |
|---|---|
| `HERMES_HOME` | Hermes config folder. Default `~/.hermes` |
| `HERALD_RELAY_URL`, `HERALD_DEVICE_TOKEN` | Used when the `herald:` block is missing |
| `HERALD_LOCAL_HERMES_URL` | Local Hermes API. Default `http://127.0.0.1:8642` |
| `HERALD_BRIDGE_AUTO_UPDATE=0` | Turn Bridge updates off |
| `HERALD_HERMES_AUTO_UPDATE=0` | Turn Hermes updates off |
| `HERALD_BRIDGE_MIGRATE=0` | Do not move a Bridge installed elsewhere into `~/.herald-relay` |
| `HERALD_BRIDGE_ROOT` | Use another folder instead of `~/.herald-relay` |
| `HERALD_FILE_ROOTS` | Folders the app may fetch files from, instead of the home folder |
| `HERALD_FILE_MAX_MB` | Largest file the app may fetch. Default 200 |

The Bridge reads the local Hermes key from `API_SERVER_KEY` in `~/.hermes/.env`. [plugin/README.md](plugin/README.md) describes updates, file access and the other features.

### Herald Relay

Set these in the environment or in `backend/.env` (see [backend/.env.example](backend/.env.example)):

| Variable | Meaning |
|---|---|
| `HERALD_INMEMORY_DB=1` | Keep all records in memory. For development and tests |
| `GCP_PROJECT_ID` | Firestore project when the in-memory store is off. Uses Application Default Credentials |
| `FCM_PROJECT_ID` | Firebase project for push. Unset: pushes are logged, not sent |
| `HERALD_RELAY_URL` | Public URL of this relay. Unset: taken from the request |
| `HERALD_ENABLE_GEMINI_KEY` | `1` enables Gemini API key setup through Connect your AI. Default off; configure both Python and Edge relays if used. |
| `HERALD_ENABLE_GOOGLE_AI_PLAN` | Reserved, default off. No plan OAuth flow is wired; do not enable without Google's approval for Herald. |
| `HERALD_REQUIRE_AGENT_KEY` | `0` lets proxied requests through without an agent key. Default: required |
| `HERALD_RELAY_OPS_TOKEN` | Turns on the operator routes under `/relay/plugin/`. Unset: they answer 404 |
| `HERALD_PLUGIN_MANIFEST` | Path of the signed release manifest. Default `backend/release/plugin-manifest.json` |
| `MIN_PLUGIN_VERSION` | Overrides the manifest's oldest supported Bridge version |
| `HERALD_EDGE_URL`, `HERALD_EDGE_SERVICE_KEY` | Use the edge relay for machines with no tunnel here |
| `HERALD_TUNNEL_MAX_STREAM_S` | Recycle a tunnel stream after this many seconds. Default 300 |
| `ENCRYPTION_KEY` | Fernet key for the API keys that the billing routes store |

### Google AI for agents

The existing Connect your AI screen offers a Gemini Developer API key only when the relay allows the feature and the machine supports it. The key travels over the existing secure-entry protocol, never as a plaintext request to either server. This uses Bridge identity pinning (trust on first use), not a new key exchange. The machine checks the key directly with Google and makes a small generation request per supported model, which counts toward Google usage. It stores the key with Hermes, and uses the official Google plugin via Hermes' curated installer when the provider is not already installed. For cloud, the VM is the credential endpoint; the Herald API and relay have no key field. Cloud and local agents need a Bridge build containing this route. Do not use a Vertex Express-specific key with this Developer API route.

Google's [AI Ultra pilot terms](https://aistudio.google.com/docs/google-ai-plan-in-other-apps) list Nous Research's Hermes Agent, not Herald, and restrict use to listed apps. The [official plugin](https://github.com/NousResearch/hermes-official-plugins/tree/main/google) documents that its OAuth client ID is not for forks or redistributions. Herald must obtain its own approval and client registration via [Google's interest form](https://aistudio.google.com/docs/google-ai-ultra-coding-app-interest); installing the official plugin to use an API key does not enable a Herald plan sign-in. [Current Google model IDs](https://ai.google.dev/gemini-api/docs/models) are maintained by Google.

## Supported Hermes versions

Herald targets the newest stable Hermes release plus the previous two minor release lines. As of December 10, 2026, those are 1.0, 0.23 and 0.22; this Bridge's bundled minimum is 0.22.0. A public `/version` policy can raise that minimum after compatibility testing. Setup refuses older Hermes with an update command. Install Hermes separately, in Hermes' own runtime; `herald-bridge` does not depend on or replace it. Newer releases are feature-probed, but a successful setup on an untested release is not proof that every door works. The latest-stable installer is maintained by [Nous Research](https://hermes-agent.nousresearch.com/docs/getting-started/installation); Herald never runs it silently and cannot roll it back after a failed prerequisite installation.

`/_herald/capabilities` tells a paired phone whether this Hermes can create named profiles and whether it has a configured model. A named-profile key sees only that agent's status; only the default profile's key can create another profile. The phone uses the older connection flow when a Bridge predates this route. An OAuth sign-in page for local agents is **not included yet**; `hermes model` on that computer remains the fallback.

## Security model

- **Outbound only.** The Bridge opens connections to the relay. The computer needs no open port and no public address.
- **The device token is an address.** Anyone who holds it can reach the relay routes for that machine, so treat it as a secret. It is not enough to use the agent.
- **The agent key is the credential.** The relay refuses a proxied request that carries no agent key. It does not judge the key. Local Hermes does, and each Hermes profile has its own key.
- **Bridge routes check the key themselves.** Paths under `/_herald/` are answered by the Bridge. Each one first presents the caller's key to local Hermes for the profile named in the path.
- **The relay sees traffic.** TLS ends at the relay, so whoever runs the relay can read requests and responses that pass through it. The exception is secure entry: a password typed in the app is encrypted on the phone to a key that exists only on your computer.
- **Updates are signed offline.** The Bridge installs only a release named in a manifest signed with an Ed25519 key that the relay never holds. A relay that is taken over can withhold an update. It cannot make a machine install one.

[ARCHITECTURE.md](ARCHITECTURE.md#authentication) explains each point. To report a vulnerability, see [SECURITY.md](SECURITY.md).

## How this relates to the Herald app

| Part | Where | Source |
|---|---|---|
| Herald Bridge, Herald Relay, edge relay | this repository | open |
| Herald app (Android, iPhone) | [heraldbridge.dev](https://heraldbridge.dev) | closed |
| Herald backend (voice calls, accounts, Herald Cloud agents) | hosted by Herald | closed |

The Herald app uses the relay that Herald hosts. A relay you run yourself is useful for development and for clients you write. This repository does not include a way to point the published app at another relay.

Some commits and comments refer to `herald#123` or `Mohit-Ak/herald#123`. Those are issues in the private Herald repository. Ask in an issue here if you need the context.

## Repository layout

```
backend/     Herald Relay (FastAPI): tunnel, proxy, push, release manifest
plugin/      Herald Bridge (Python package herald_relay, command herald-tunnel)
edge/        Edge relay (Cloudflare Worker) and its live probes
tests/       End-to-end tests: relay + Bridge + a mock Hermes
examples/    A worked extension example with its test
scripts/     Release tooling (build, sign, publish the manifest)
packaging/   Placeholder package that holds the old PyPI name hermes-herald
infra/       Dockerfile for the relay, sample systemd unit
website/     An older documentation site. Current docs are at heraldbridge.dev
docs/        Guides for contributors
```

Older installs can show `hermes-herald` in Python package metadata. That is the old distribution name. The package on PyPI is `herald-bridge`.

## Contributing

Bug reports and pull requests are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md). To add a route or a plugin hook, read [docs/EXTENDING.md](docs/EXTENDING.md). Releases are listed in [CHANGELOG.md](CHANGELOG.md).

## Help

- App problems, voice calls and missed notifications: use **Menu → Report a problem** in the Herald app, or the [support page](https://heraldbridge.dev/docs/support).
- Bridge or relay bugs: open an [issue](https://github.com/Mohit-Ak/herald-relay/issues). Do not include pairing links, device tokens, keys or private transcripts.
- Security problems: see [SECURITY.md](SECURITY.md). Do not open a public issue.

## License

This repository has no top-level license file yet. Until the maintainer adds one, the default copyright rules apply; opening a source repository is not itself a grant to use, modify or redistribute it.
