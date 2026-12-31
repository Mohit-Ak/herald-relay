# Changelog

Releases of Herald Bridge (the `plugin/` package). Each release has a signed GitHub release tagged `plugin-v<version>`; from 0.9.0 it is also on PyPI as `herald-bridge`, tagged `pypi-v<version>`.

The relay (`backend/`) is deployed from `main` and has no version numbers of its own. Changes to it are listed under the Bridge release they shipped next to.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow [Semantic Versioning](https://semver.org/). References such as `herald#505` are issues in the private Herald repository.

## Unreleased

### Added
- Contributor documentation: `ARCHITECTURE.md`, `CONTRIBUTING.md`, `docs/EXTENDING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, issue and pull request templates.
- A CI workflow that runs lint, tests and a secret scan on every pull request, forks included, with no secrets.
- A worked extension example with a test (`examples/hello_door`).
- Docstrings on every module and every public function and class in `backend/` and `plugin/`.

### Fixed
- Agent settings no longer fail when a Hermes profile runs its own gateway and its own Bridge.

### Removed
- `PLAN.md`, an early planning document that no longer matched the code.
- `website/firebase-debug.log`, a debug log committed by mistake.

## 0.9.10 (2026-12-01)

### Added
- Create an agent without bundled skills, and store an agent description in the Hermes profile (herald#704).
- Create an agent as a copy of another, with or without its shared keys; MCP server switches; agent photo (herald#672).
- Add the result of a scheduled job to a Herald chat (herald#665).
- Manage a local agent's persona, skills and toolsets from the app (herald#647).
- Context breakdown for a conversation, scoped to the profile's key (herald#623).
- Branch a conversation before a saved message (herald#637).
- Create a keyed Hermes profile from the app (herald#628).
- Read a scheduled job's saved runs (herald#638).

## 0.9.9 (2026-11-30)

### Added
- Cover images for PDF attachments and frames for video attachments, served only to the profile's key (#51).

## 0.9.8 (2026-11-26)

### Fixed
- Tunnels stay up when several of them share one venv that is being upgraded (#48).

## 0.9.7 (2026-11-26)

### Added
- PDFs sent from chat are saved in the paired agent's inbox (#45).

### Changed
- Problem reports point to official Herald support (#44).
- File downloads fit standard Android artifact sizes (#43).

## 0.9.6 (2026-11-25)

### Fixed
- Bundled Herald skills are refreshed when the Bridge upgrades (#40).

## 0.9.5 (2026-11-25)

### Changed
- Richer cards; the cards skill prefers a fitting template over generic link rows (#37, #38).

## 0.9.4 (2026-11-24)

### Added
- A paired profile on stock Hermes can save its default model (#35).
- Secure entry: type one password in the Herald app, encrypted end to end to this computer (herald#398, #21).
- Files the agent made can be fetched by the app (herald#399, herald#495, #22).
- A memory route for the app and the `herald-memory` skill (#17).

### Fixed
- The relay logs an alert when a connected machine's FCM token is dead or missing (herald#263, #7).

## 0.9.3 (2026-11-24)

### Changed
- Current guidance for email cards in the bundled cards skill (#33).

## 0.9.2 (2026-11-22)

### Changed
- The bundled cards skill gained its images section.
- Install instructions use PyPI (`pip install herald-bridge`).

## 0.9.1 (2026-11-22)

### Fixed
- The running version is reported correctly when both the `hermes-herald` and `herald-bridge` distributions are installed.

## 0.9.0 (2026-11-22)

### Added
- The Bridge keeps Hermes on a release that Herald has tested: signed pin, clean official checkouts only, idle-time install, health check and rollback.
- First release on PyPI as `herald-bridge`, published with Trusted Publishing. The updater accepts both distribution names.

## 0.8.1 (2026-11-22)

### Fixed
- Every install path updates itself: a Bridge installed outside `~/.herald-relay` moves itself there.

## 0.8.0 (2026-11-22)

### Added
- The Bridge updates itself from a manifest signed offline, with staged rollout, an idle-time switch and automatic rollback (herald#505).
- The tunnel serves `/api/soul` and `/v1/skills` when stock Hermes cannot (herald#490).
- The `herald-cards` skill for local agents (0.6.0).
- Import a Chrome password export from the Herald app (0.5.0, #14).
- Screen and saved-password skills for local agents (#12).
- `herald-tunnel` stays up on machines without systemd (#10).
- `herald-tunnel status` tests the tunnel through the address the phone uses (#9).

### Changed
- The relay is deployed as a Cloud Run sidecar instead of a single VM (#6).

### Fixed
- The relay refuses a proxied request that carries no agent key (#11).
- The tunnel follows a relay rollout instead of staying on the draining instance (#8).
- Screen helpers run under Hermes 0.23's runtime; one-tap screen setup (herald#504).
- A broken phone link during screen viewing is told apart from the user leaving (#13).

## 0.1.0 (2026-08-18)

First tagged version of the relay and the plugin.

### Added
- Relay server, Hermes plugin and the SSE tunnel between them.
- Ring the device when a run is blocked on a question.

### Fixed
- Background push: the event names matched what Hermes emits, the app-closed audio path speaks, and `DONE` and `MILESTONE` pushes reach the client (#2).
- A re-registration no longer erases a working FCM token.
