# Contributing

Thank you for helping. This guide covers setup, tests, style and how a pull request gets merged.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md). Report security problems privately; see [SECURITY.md](SECURITY.md).

## Before you start

- For a bug, open an issue with the steps to reproduce it. A failing test is the best report.
- For a feature or a change to the wire protocol, open an issue first. The Herald app and installed Bridges depend on the relay's routes, so a change there needs a plan for old clients.
- Small fixes and documentation changes can go straight to a pull request.

Never put a device token, a pairing link, an API key or a private transcript in an issue, a pull request or a test.

## Development setup

You need Python 3.11 or newer and git. CI uses Python 3.12.

```bash
git clone https://github.com/Mohit-Ak/herald-relay.git
cd herald-relay
python3 -m venv .venv
. .venv/bin/activate
pip install -r backend/requirements.txt -e "plugin[dev]" ruff
```

`pip install -e plugin` gives you the `herald-tunnel` command from your checkout. A Bridge installed this way does not update or move itself.

If another Python environment leaks into your shell, the relay can fail to import with an error from `pydantic_core`. Run `unset PYTHONPATH` and try again.

## Tests

Run the same commands as CI before you push:

```bash
ruff check .
(cd backend && python -m pytest -q)
(cd plugin && python -m pytest -q)
python -m pytest -q tests examples
```

- `backend/tests/` uses a fake store. It needs no cloud credentials.
- `plugin/tests/` starts small local HTTP servers that stand in for Hermes.
- `tests/` starts a real relay process, a Bridge and a mock Hermes on ports 19876 and 19877. `tests/test_rollover_e2e.py` also runs an old relay version from git history, so it needs a full clone (not `--depth 1`).

Add a test for every fix and every feature. A test for a fix must fail without the fix.

The scripts in `edge/test/`, `backend/live_*.py` and `plugin/scripts/` talk to live services. They are manual probes. Do not add them to CI.

## Run a local relay against a local Hermes

This connects your checkout's Bridge to your checkout's relay and to the Hermes on your machine. It uses a throwaway config folder, so an existing Herald pairing in `~/.hermes/config.yaml` is not touched.

You need Hermes running with its API server on `127.0.0.1:8642` and `API_SERVER_KEY` in `~/.hermes/.env`.

Terminal 1, the relay:

```bash
cd backend
HERALD_INMEMORY_DB=1 uvicorn main:app --port 8082
```

Terminal 2, the Bridge:

```bash
export HERMES_HOME="$(mktemp -d)"
grep '^API_SERVER_KEY=' ~/.hermes/.env > "$HERMES_HOME/.env"
export HERALD_BRIDGE_AUTO_UPDATE=0 HERALD_HERMES_AUTO_UPDATE=0 HERALD_BRIDGE_MIGRATE=0
echo "$HERMES_HOME"        # you need this path in terminal 3
herald-tunnel setup --relay-url http://127.0.0.1:8082 --no-systemd
herald-tunnel run
```

Terminal 3, the checks. Set `HERMES_HOME` to the path that terminal 2 printed:

```bash
export HERMES_HOME=<path from terminal 2>
herald-tunnel status
```

All three lines must read `OK`. `status` also prints the base URL for this machine, `http://127.0.0.1:8082/hermes/d/<device_token>`. A request through it reaches your Hermes:

```bash
KEY=$(grep '^API_SERVER_KEY=' "$HERMES_HOME/.env" | cut -d= -f2-)
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:8082/hermes/d/<device_token>/v1/models
```

The same request without the header answers 401 `agent_key_required`.

The three `export HERALD_...=0` lines stop the Bridge from updating itself, updating Hermes, or moving into `~/.herald-relay` while you work. The in-memory store forgets every device when the relay stops, so run `setup --new-token` after a relay restart.

## Style

- Python 3.11 syntax. Follow the code around your change.
- `ruff check .` must pass. The rule set in `ruff.toml` is small on purpose: syntax errors and undefined names. Do not reformat files you are not changing. A wider rule set is welcome as its own pull request.
- Every module has a docstring that says what it is for. Every public function and class has one too. Say what it does and what it returns. Explain a surprising decision in a comment next to the code.
- Do not log secrets: no device tokens (the first eight characters are fine), no keys, no file paths from a user's machine, no message text.
- Keep error bodies stable. The app reads the `error` code, for example `device_offline` or `agent_key_required`.
- `plugin/herald_relay/cards_skill.py` is generated in the Herald repository. Do not edit it here.
- Never edit `backend/release/plugin-manifest.json` by hand. It is signed, and one changed byte makes every machine refuse the update.

## Compatibility rules

Installed Bridges and the published app update on their own schedules. A change must keep these working:

- An old Bridge against a new relay, and a new Bridge against an old relay. Add fields; do not rename or remove them.
- An old app against a new Bridge. A new door must answer an old app's requests as before.
- A new app against an old Bridge. Give the app a way to see that a feature is missing: an old Bridge passes an unknown path to Hermes, which answers 404.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/):

```
fix(tunnel): reconnect when the relay instance changes

A stream held by a draining instance kept sending heartbeats, so the
Bridge never noticed. Ask /tunnel/status which instance a new request
reaches and reconnect on a mismatch.
```

Types: `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `ci`, `chore`. Scopes in use: `relay`, `plugin`, `tunnel`, `push`, `screen`, `cards`, `edge`. Write the subject in the imperative, at most 72 characters. Use the body to say why.

## Pull requests

1. Fork the repository and branch from `main`: `feat/<short-name>`, `fix/<short-name>` or `docs/<short-name>`.
2. Make one change per pull request. Keep it small enough to review in one sitting.
3. Run the commands under [Tests](#tests).
4. Open the pull request against `main` and fill in the template.
5. CI runs lint, the three test suites and a secret scan. It needs no secrets, so it runs the same way for a fork.
6. A maintainer reviews it. Expect questions about old clients and about what gets logged.
7. Maintainers squash and merge.

Deploying the hosted relay and publishing to PyPI are done by maintainers. Those jobs never run for a pull request.

### Version numbers and releases

Do not change `version` in `plugin/pyproject.toml`, `__version__` in `plugin/herald_relay/__init__.py`, or the release manifest in a feature pull request. A maintainer does that in a release pull request and adds the entry to [CHANGELOG.md](CHANGELOG.md).

## Where things are

Read [ARCHITECTURE.md](ARCHITECTURE.md) first. To add a relay route, a Bridge door or a plugin hook, follow [docs/EXTENDING.md](docs/EXTENDING.md).

## License of contributions

This repository does not have a license file yet (see the README). Until it has one, maintainers may ask you to confirm how your contribution can be licensed before they merge it.
