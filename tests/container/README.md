# Manual compatibility gate

`daily_compat.sh` is **checked in, not scheduled**. Run it with a disposable Ubuntu 24.04 or Debian 13 base image that has `git`, `curl`, Python 3 and an unprivileged `qa` user; a local test relay (`herald-zai-relay`) must already be on the same Docker network. It starts a fresh container without mounting host data, installs the current official **stable** Hermes, logs the installer SHA-256 and release version, installs a locally built Bridge wheel, then runs `scenario.sh s2 after` through the local relay. It probes the pairing door, creates a named profile, rejects its key for sibling creation, checks agent settings and AI status, and runs against an isolated mock model.

```sh
bash tests/container/daily_compat.sh \
  herald-zai-u24-git http://herald-zai-relay:8082 \
  /path/to/hermes_herald-<candidate>-py3-none-any.whl \
  /tmp/herald-zai-compat-output
```

Run the same command for `herald-zai-d13-git`. Inspect `scenario.log`, `install.log`, `installer.sha256`, `hermes-version.txt` and `latest-stable.txt` in the output directory. Logs may contain pairing metadata; keep them private. The script always removes **its own** container and never prunes anyone else's images or volumes. It refuses non-local relays. The final assertion now checks the authenticated local AI status and connect doors. The browser flow is tested separately with `fake_ai_phone.py` and `fake_claude_phone.py` in disposable containers: they replace only the provider CLI with synthetic codes, approve locally and assert connected → expired → reconnect without a real account. A real subscription sign-in still needs the owner's provider account and cannot be automated in CI.

For the oldest supported line, install its exact upstream tag in a clean disposable base container, not `pipx install hermes-agent` (the public PyPI package can be older), then run `scenario.sh s2 after` with the same wheel and relay. Never target a user's Hermes or the production relay.
