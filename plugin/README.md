# herald-bridge (Herald Bridge)

Connect your local Hermes AI agent to Herald — voice-first conversations on mobile.

Full guide: <https://heraldbridge.dev/docs/setup>.

For missed callbacks and other app problems, use **Menu → Report a problem** in Herald Bridge or the [Herald support page](https://heraldbridge.dev/docs/support). For Bridge code or installation bugs, use the [official Bridge tracker](https://github.com/Mohit-Ak/herald-relay/issues), not a repository inferred from the legacy `hermes-herald` distribution name. Keep pairing links, keys, and private notification URLs out of public issues.

## Install (it keeps itself up to date)

Install into its own venv at `~/.herald-relay`, the only place Herald Bridge can
update itself. It is published on PyPI as **herald-bridge**:

```bash
python3 -m venv ~/.herald-relay
~/.herald-relay/bin/pip install -U herald-bridge
~/.herald-relay/bin/herald-tunnel setup     # registers this machine, installs the service
~/.herald-relay/bin/herald-tunnel status    # local Hermes → relay → this tunnel, end to end
```

`setup` writes the `herald:` block of `~/.hermes/config.yaml` for you:

```yaml
herald:
  relay_url: https://herald-api.eventhorizonlabs.xyz
  device_token: <registered by setup>
  # auto_update: false   # pin this version
```

(Older docs said `plugins.herald-relay` and `wss://relay.herald.app`. Nothing reads
that key, and that host never existed.)

**Installed somewhere else?** A bridge installed with `pip install` into Hermes' own
venv, with `pip --user`, or into any other venv moves itself into `~/.herald-relay`:
`herald-tunnel setup` does it before writing anything, and a running tunnel does it
in the background once nothing is in flight (`herald_relay/migrate.py`). It installs
the release named by the signed manifest, rewrites only the `ExecStart` line of the
systemd user unit (and the keepalive script and skills), and re-execs from there. The
device token and settings live in `~/.hermes/config.yaml`, so pairing is unchanged.
Not moved: developer checkouts (`pip install -e`), `HERALD_BRIDGE_MIGRATE=0`, automatic
updates turned off, or a tunnel for a non-default `HERMES_HOME`.

## How it works

The plugin dials OUT from your machine to Herald Cloud. No port forwarding needed.  
Hermes works normally; Herald notifies you on mobile when it needs you or finishes a task.

The edge WebSocket and legacy SSE tunnel randomize reconnect delays, capped at
60 and 30 seconds respectively. A short connection does not reset the delay.
Legacy SSE still probes for a relay instance change even when heartbeats are
arriving, and applies the same retry policy on rollover.

## Configuration

| Key (`herald:` in `~/.hermes/config.yaml`) | Default | Description |
|-----|---------|-------------|
| `relay_url` | `https://herald-api.eventhorizonlabs.xyz` | Herald relay this machine dials out to |
| `device_token` | registered by `setup` | Identifies this machine at the relay |
| `auto_update` | `true` | `false` pins this version |

## Environment variables

- `HERALD_RELAY_URL`, `HERALD_DEVICE_TOKEN` — fallbacks if the `herald:` block is missing
- `HERALD_LOCAL_HERMES_URL` — override local Hermes URL (default: `http://127.0.0.1:8642`)
- `HERALD_BRIDGE_AUTO_UPDATE=0` — turn automatic updates off (or `herald.auto_update: false`
  in `~/.hermes/config.yaml`). Also refuses "update now" from the app.
- `HERALD_BRIDGE_MIGRATE=0` — don't move a bridge installed elsewhere into `~/.herald-relay`.

## Automatic updates (0.8.0+)

`herald-tunnel run` keeps Herald Bridge up to date by itself (`herald_relay/bridge_update.py`):

1. On start, every 6 h (± 30 min jitter), when the relay hints a newer release on connect,
   and when the app or an operator asks ("update now"), it fetches
   `GET <relay>/relay/plugin/manifest`: a DSSE envelope signed offline with Ed25519
   (`scripts/release_plugin.py`; the public key is compiled into the plugin). Expired
   manifests and versions not newer than the running one are refused.
2. Machines in the release's `rollout_percent` slice (stable per machine) download the wheel
   (size-capped, sha256-checked) and install it into a NEW venv,
   `~/.herald-relay-versions/<version>`, which must pass `herald-tunnel selfcheck`.
3. When nothing has been in flight for 20 s (no run, no forwarded request, no approval), the
   stable path `~/.herald-relay` is flipped to the new venv with one `rename(2)` and the
   tunnel re-execs itself. systemd, the keepalive and skills keep using `~/.herald-relay`.
4. The new version is on probation until it registers with the relay. If it crash-loops
   (3 starts) or cannot register while the relay is reachable, `~/.herald-relay` is flipped
   back, the version is marked bad and the previous build restarts.

Only a venv Herald owns is updated: `~/.herald-relay`, `~/.herald/venv` (Herald Cloud), or
`HERALD_BRIDGE_ROOT`. A bridge installed anywhere else moves itself into `~/.herald-relay`
first (see "Installed somewhere else?" above). `herald-tunnel update` asks for an update now;
`herald-tunnel update --status` shows the last result. Machines on 0.7.x and older have no
updater: they need one manual `pip install -U` to reach 0.8.0 (0.8.1+ when installed outside
`~/.herald-relay`, so the move kicks in).

Releasing: `python scripts/release_plugin.py --rollout 10` (builds, attaches the wheel to
GitHub release `plugin-v<version>`, signs with Secret Manager `herald-relay-signing-key`,
writes `backend/release/plugin-manifest.json`), merge that file, then
`--resign --rollout 100` when the first slice is healthy. The relay counts machines per
version at `GET /relay/plugin/versions` (header `X-Herald-Ops-Token`).

## Herald Bridge keeps Hermes updated (0.9.0+)

Hermes has no automatic update. `herald-tunnel run` updates it, but only to the Hermes
release Herald tested, and only where that's safe (`herald_relay/hermes_update.py`):

- **Signed pin.** The same signed manifest may carry
  `"hermes": {"version", "tag", "git_sha", "rollout_percent"}`, set with
  `release_plugin.py --resign --hermes-tag vX.Y.Z --hermes-rollout 10`. No block means
  nothing happens. A new tag starts at 0 %.
- **Safe boxes only.** The box must be an official source checkout run by a `hermes-gateway*`
  systemd user unit, with a clean tree and **no local commits**. Carried patches are skipped and
  reported, never clobbered. Herald Cloud (image-managed), forks and opted-out boxes are skipped.
- **Never past the tested release, never backwards.** The upstream tag must be the signed commit
  and the box must be strictly behind it. If upstream already shipped a newer stable release,
  wait, because `hermes update` would go there.
- **Staged, then idle.** The release is compiled in a throwaway git worktree. It is applied only
  after the gateway has reported no active agent, API run or delegation (`/health/detailed`)
  for 2 minutes.
- **Hermes installs it.** `hermes update --yes --channel stable --no-gateway-restart` handles
  dependencies, config migrations and the downgrade guard. We check it landed on the signed
  commit.
- **Restart, health, rollback.** The `hermes-gateway*` units are restarted through the user's
  systemd. Checks: local `/health` must report the new version and `/v1/models` must answer with
  the key. Through the relay, `/health`, `/api/soul` and `/v1/skills` must answer. On any failure
  the checkout goes back to the previous commit, the gateway restarts and is re-checked, and the
  version is marked bad on that box. A failed rollback halts updates there (`rollback_failed`)
  until an operator looks.
- **Opt out:** `HERALD_HERMES_AUTO_UPDATE=0` or `herald.hermes_auto_update: false`.
- **Fleet view:** every connect reports `hermes_update` (current, target, state, why skipped).
  `GET /relay/plugin/versions` counts Hermes versions and skip reasons.
  `POST /relay/plugin/update-now {"device_token": …, "hermes": true}` checks one box now
  (skips the rollout slice, never the safety checks).

## Files the agent makes

When the agent writes `MEDIA:/absolute/path` in a reply, the Herald app shows the file: a
picture inline, anything else as an attachment to open, save or share. The app fetches it
from this tunnel (`herald_relay/local_files.py`), never from a public link:

| Request | Answer |
|---|---|
| `GET [/p/<profile>]/_herald/file?path=<abs>&info=1` | `{name, size, mime, kind, mtime, max_bytes, chunk_bytes}` |
| `GET …/_herald/file?path=<abs>&offset=<n>&length=<n>&mtime=<m>` | one piece (≤ 2 MiB) as `{…, offset, b64, eof}` |
| `GET …/_herald/file?path=<abs>&w=<px>` | a picture shrunk to `w` (≤ 1600), WebP, no EXIF/GPS: `{mime, b64, width, height}` |

- Only the holder of that profile's API key (checked against local Hermes).
- Only the home folder minus hidden folders, Hermes' own media folders (generated images,
  screenshots) and the user's own temp files. Credentials by name (`id_rsa`, `*.pem`,
  `credentials.json`, `.env*`, …) and anything that starts like a private key are refused
  everywhere. `HERALD_FILE_ROOTS` (os.pathsep list) replaces the home folder.
- By default, files over 200 MiB are not sent (`HERALD_FILE_MAX_MB`); the app says how big the file is.
- Logs carry status and byte counts, never a path.

## PDFs sent from chat

Bridge 0.9.7 accepts original PDFs from the paired Herald session and saves
them in the selected agent profile's `herald-inbox`. Uploads use the profile's
existing key, never a public link. Files are capped at 8 MiB, and the inbox
is bounded to 64 MiB and 512 files per profile. On later uploads, the Bridge
cleans incomplete uploads older than one hour and originals older than seven
days. Move a file out of the inbox if it needs to be kept longer.

## Memory import (Herald #409)

The app checks `/version` (`HERALD_MEMORY_IMPORT_ENABLED=1`, off by default),
then quietly probes `GET [/p/<profile>]/_herald/memory-import`. This profile-keyed
Bridge door works over both relay transports; a 404 means that the row stays
hidden. Bridge also checks the flag on that same HTTPS origin (cached up
to 30 seconds), and fails closed if the policy is unavailable. Custom relay
origins must serve the same public `/version` policy. Profile-key
authentication is still required independently of the flag.

The phone sends pasted text or bounded ZIP chunks straight to that Bridge
route via the paired relay. The relay forwards them; the Herald application
backend has no upload endpoint for them. Bytes are visible to the relay in
transit, not end-to-end encrypted independently of the tunnel. Bridge holds
raw bytes in RAM, never extracts an archive onto disk, drops them on completion,
rejection or cancel, and expires abandoned uploads after two minutes. The
original export selected on the phone is not deleted. A local assistant
scan reads fixed paths on the Bridge host; only filtered review facts leave
that host. No raw inputs go to Hermes or a model.

ZIP limits: 8 MiB compressed, 48 MiB expanded, 2,048 entries, 10 path
components; nested archives, symlinks and invalid paths are refused. ZIPs
with `conversations.json` (including numbered ChatGPT shards) or Gemini Apps
Takeout activity in HTML/JSON are recognized. ChatGPT and Claude conversation
imports only examine text messages written by the account holder. The import
recognizes a limited set of declarative English facts, not arbitrary prose.
Credential-shaped and instruction-shaped input is discarded. Local sources
include Claude Code, Codex, Cursor, Antigravity, OpenClaw, Grok Bot JSON
exports and OpenBot's on-disk memory projection; no settings, skills, MCP
servers or automations are migrated. OpenBot changes still only in its WAL
are not imported. The included Markdown adapter retains the upstream MIT
notice.

The review only saves explicitly selected rows. Hermes' atomic `USER.md`
batch checks current capacity; the app asks for fewer selections if over
budget. No existing memory is replaced and duplicates are skipped. The
agent sees the new profile facts when it starts a fresh session, not halfway
through an existing call.

## Architecture

```
Mobile App  ←→  Herald Cloud  ←(WebSocket)→  hermes-herald plugin  ←→  Local Hermes
```

1. Herald Cloud receives voice/text from your mobile app.
2. It forwards the HTTP request over the persistent WebSocket tunnel.
3. The plugin proxies it to your local Hermes API and streams the response back.
4. When Hermes fires an `approval_required` or completes a long task, the plugin
   sends a push trigger so Herald Cloud wakes your phone.

## Agent name and skills on stock Hermes

Herald reads the agent's name from `GET /api/soul` and its skills from
`GET /v1/skills`. Stock Hermes does not serve the first (404), and its
`/v1/skills` currently fails (500). The tunnel answers both paths itself, for
the default profile and `/p/<profile>/…`, whenever local Hermes can't: it asks
Hermes first and passes a working answer through untouched, otherwise it
checks the caller holds that profile's key and builds the same answer with
Hermes' own loaders (`agent_info_helper.py`, run with Hermes' interpreter),
falling back to reading `SOUL.md` and `skills/**/SKILL.md`. Nothing needs to
be patched into Hermes, so `hermes update` no longer breaks either.
