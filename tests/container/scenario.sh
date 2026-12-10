#!/usr/bin/env bash
# One scenario, run INSIDE a throwaway container as an unprivileged user.
#
#   scenario.sh <s1|s2|s3|s4-offpath|s4-pypi|s4-otheruser> <today|after> <relay url> [wheel]
#
#   today  the published package and the documented steps (heraldbridge.dev
#          installer, then the Bridge)
#   after  the wheel built from this checkout: `herald-tunnel setup` alone
#
# It prints a transcript and ends with one `RESULT {...}` line. It never runs
# outside a container: it creates keys, starts Hermes' gateway and registers a
# device with the relay it is given.
set -u
SCEN="$1"; MODE="$2"; RELAY="$3"; WHEEL="${4:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"
MOCK="${MOCK_LLM:-http://herald-zai-relay:9099/v1}"
export NO_COLOR=1
[ -f /.dockerenv ] || { echo "refusing to run outside a container"; exit 2; }
say() { printf '\n### %s\n' "$*"; }
T() { printf '$ %s\n' "$*"; "$@"; local rc=$?; printf '[exit %s]\n' "$rc"; return $rc; }
BRIDGE="$HOME/.herald-relay/bin"
snapshot() { (cd "$HOME" && find .hermes -maxdepth 2 \( -path .hermes/hermes-agent -o -path .hermes/tools -o -path .hermes/cache \) -prune -o -type f -newer /tmp/stamp -print 2>/dev/null | sort; ls -d .herald-relay .config/systemd/user/* 2>/dev/null); }
redact() { sed -E 's/(key=)[A-Za-z0-9_%-]{12,}/\1<redacted>/g; s#(hermes%2Fd%2F|hermes/d/)[A-Za-z0-9-]{8,}#\1<device>#g; s/(API_SERVER_KEY=).*/\1<redacted>/'; }

say "scenario $SCEN ($MODE) on $(. /etc/os-release; echo "$PRETTY_NAME"), user $(id -un), python $(python3 --version 2>&1)"
touch /tmp/stamp; sleep 1

# ── the machine's starting state ─────────────────────────────────────────────
case "$SCEN" in
  s1)  # Hermes installed and set up the usual way: a model, the API key, a running gateway.
    export PATH="$HOME/.local/bin:$PATH"
    for kv in "model.default mock-model" "model.provider custom" "model.base_url $MOCK" "model.api_key mock-key"; do
      # shellcheck disable=SC2086
      hermes config set $kv >/dev/null 2>&1
    done
    python3 - <<'EOF'
import os, secrets
p = os.path.expanduser("~/.hermes/.env")
open(p, "a").write("\nAPI_SERVER_KEY=" + secrets.token_hex(32) + "\n"); os.chmod(p, 0o600)
EOF
    mkdir -p ~/.hermes/logs; nohup hermes gateway run > ~/.hermes/logs/gateway.log 2>&1 &
    for _ in $(seq 60); do curl -fs -o /dev/null http://127.0.0.1:8642/health && break; sleep 2; done
    T hermes --version
    say "control: Hermes answers by itself"; T timeout 120 hermes chat -q 'Say hello.' -Q </dev/null ;;
  s2)  # Installed by the official installer, never configured. Nothing running.
    export PATH="$HOME/.local/bin:$PATH"
    T hermes --version
    say "Hermes by itself, before Herald"; T timeout 120 hermes chat -q 'Say hello.' -Q </dev/null
    T hermes gateway status ;;
  s3)  say "no Hermes: $(command -v hermes || echo 'hermes: not found'); $(ls -d ~/.hermes 2>&1)" ;;
  s4-offpath)  # Installed normally, but this shell (like `curl | bash`, cron or ssh) has no ~/.local/bin on PATH.
    export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    say "PATH has no ~/.local/bin: $(command -v hermes || echo 'hermes: not found on PATH')" ;;
  s4-pypi)  # `pipx install hermes-agent` / `uv tool install hermes-agent`: what PyPI serves.
    T pipx install hermes-agent
    say "launcher: $(ls ~/.local/bin/hermes 2>&1) -> $(readlink -f ~/.local/bin/hermes 2>/dev/null)"
    T "$HOME/.local/bin/hermes" --version ;;
  s4-otheruser)  # Hermes belongs to another account on this computer; this user has none.
    say "this user has no Hermes: $(command -v hermes || echo 'hermes: not found'); $(ls -d ~/.hermes 2>&1)"
    say "port 8642 on this computer: HTTP $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/health)" ;;
  *) echo "unknown scenario $SCEN"; exit 2 ;;
esac

LINK=""; SETUP_RC=""; DRY_CHANGED=""

if [ "$MODE" = today ]; then
  say "documented step 1: the installer from heraldbridge.dev (checksum checked)"
  curl -fsSL https://heraldbridge.dev/install.sh -o install.sh && curl -fsSL https://heraldbridge.dev/install.sh.sha256 -o install.sh.sha256 && T sha256sum -c install.sh.sha256
  HERALD_PROFILES=all bash install.sh --yes </dev/null 2>&1 | redact | grep -v '[▀▄█]' ; INSTALLER_RC=${PIPESTATUS[0]}; echo "[exit $INSTALLER_RC]"
  say "documented step 2: the Bridge from PyPI"
  T python3 -m venv ~/.herald-relay
  T "$BRIDGE/pip" install -q -U herald-bridge
  "$BRIDGE/pip" list 2>/dev/null | grep -iE 'herald|hermes'
  printf '$ herald-tunnel setup --relay-url %s\n' "$RELAY"
  "$BRIDGE/herald-tunnel" setup --relay-url "$RELAY" </dev/null 2>&1 | redact; SETUP_RC=${PIPESTATUS[0]}; echo "[exit $SETUP_RC]"
  if [ "$SCEN" = s2 ] && [ "$SETUP_RC" = 0 ]; then
    say "nothing in the documented steps starts Hermes' gateway on a fresh install; started by hand here"
    export PATH="$HOME/.local/bin:$PATH"; mkdir -p ~/.hermes/logs; nohup hermes gateway run > ~/.hermes/logs/gateway.log 2>&1 &
    for _ in $(seq 60); do curl -fs -o /dev/null http://127.0.0.1:8642/health && break; sleep 2; done
  fi
  if [ "$SETUP_RC" = 0 ]; then
    sleep 8
    say "documented step 3: the installer again, for a link that uses the relay"
    OUT="$(HERALD_PROFILES=all bash install.sh --yes </dev/null 2>&1)"; echo "$OUT" | redact | grep -v '[▀▄█]'
    LINK="$(echo "$OUT" | grep -oE 'herald://connect[^ ]+' | head -1)"
  fi
else
  say "the Bridge built from this checkout"
  T python3 -m venv ~/.herald-relay
  T "$BRIDGE/pip" install -q "$WHEEL"
  "$BRIDGE/pip" list 2>/dev/null | grep -iE 'herald|hermes|qrcode'
  say "dry run first: it must change nothing"
  mark() { (cd "$HOME" && for f in .hermes/.env .hermes/config.yaml .hermes/SOUL.md; do [ -f "$f" ] && sha256sum "$f"; done; ls -d .hermes/profiles/* .hermes/herald .hermes/scripts .config/systemd/user/* 2>/dev/null; pgrep -fc 'gateway run|herald-tunnel run'); }
  BEFORE="$(mark | sha256sum)"
  printf '$ herald-tunnel setup --dry-run --relay-url %s\n' "$RELAY"
  "$BRIDGE/herald-tunnel" setup --dry-run --relay-url "$RELAY" </dev/null 2>&1 | redact; echo "[exit ${PIPESTATUS[0]}]"
  [ "$BEFORE" = "$(mark | sha256sum)" ] && DRY_CHANGED=false || DRY_CHANGED=true
  echo "dry run changed .env, config.yaml, SOUL.md, profiles, units or started a process: $DRY_CHANGED; device registered: $([ -n "$(grep -s device_token ~/.hermes/config.yaml)" ] && echo yes || echo no)"
  say "no terminal and no --yes: it must ask for consent, not act"
  printf '$ herald-tunnel setup --relay-url %s </dev/null\n' "$RELAY"
  "$BRIDGE/herald-tunnel" setup --relay-url "$RELAY" </dev/null 2>&1 | redact | grep -v '[▀▄█]' | tail -6; echo "[exit ${PIPESTATUS[0]}]"
  say "the real run"
  printf '$ herald-tunnel setup --yes --relay-url %s\n' "$RELAY"
  OUT="$("$BRIDGE/herald-tunnel" setup --yes --relay-url "$RELAY" </dev/null 2>&1)"; SETUP_RC=$?
  echo "$OUT" | redact; echo "[exit $SETUP_RC]"
  LINK="$(echo "$OUT" | grep -oE 'herald://connect[^ ]+' | head -1)"
  echo "QR code shown: $(echo "$OUT" | grep -c '[▀▄█]') lines; link shown: $([ -n "$LINK" ] && echo yes || echo no)"
  say "again: it must keep the key and the device"
  KEYSUM="$(grep -s '^API_SERVER_KEY=' ~/.hermes/.env | sha256sum)"
  "$BRIDGE/herald-tunnel" setup --yes --relay-url "$RELAY" </dev/null 2>&1 | redact | grep -v '[▀▄█]' | head -12
  LINK2="$("$BRIDGE/herald-tunnel" pair --no-qr 2>/dev/null | grep -oE 'herald://connect[^ ]+' | head -1)"
  echo "key unchanged: $([ "$KEYSUM" = "$(grep -s '^API_SERVER_KEY=' ~/.hermes/.env | sha256sum)" ] && echo yes || echo no); same link: $([ -n "$LINK" ] && [ "$LINK" = "$LINK2" ] && echo yes || echo no)"
  say "doctor"; T "$BRIDGE/herald-tunnel" doctor
fi

say "status"; "$BRIDGE/herald-tunnel" status 2>&1 | redact; echo "[exit ${PIPESTATUS[0]}]"
say "files written (outside Hermes' own checkout)"; snapshot
[ -f ~/.hermes/.env ] && echo ".env mode: $(stat -c %a ~/.hermes/.env)"
[ -f ~/.hermes/herald/setup.log ] && { say "setup log"; cat ~/.hermes/herald/setup.log; }

PHONE='{}'
if [ -n "$LINK" ]; then
  say "the phone: pair, probe, create an agent, talk (keys never printed)"
  sleep 5
  PHONE="$(python3 "$HERE/phone.py" "$LINK" --create ada 2>&1 | tail -1)"
  echo "$PHONE" | python3 -m json.tool 2>/dev/null || echo "$PHONE"
  if [ "$SCEN" = s2 ] && [ "$MODE" = after ]; then
    say "the owner gives Hermes a model on the computer (here: a stand-in provider), then the phone taps Check again"
    export PATH="$HOME/.local/bin:$PATH"
    for kv in "model.default mock-model" "model.provider custom" "model.base_url $MOCK" "model.api_key mock-key"; do
      # shellcheck disable=SC2086
      hermes config set $kv >/dev/null 2>&1
    done
    sleep 3
    T "$BRIDGE/herald-tunnel" doctor
    AGAIN="$(python3 "$HERE/phone.py" "$LINK" --create bea 2>&1 | tail -1)"
    echo "$AGAIN" | python3 -m json.tool 2>/dev/null || echo "$AGAIN"
    PHONE="$(python3 -c 'import json,sys; a=json.loads(sys.argv[1]); a["after_model"]=json.loads(sys.argv[2]); print(json.dumps(a))' "$PHONE" "$AGAIN" 2>/dev/null || echo "$PHONE")"
  fi
fi
echo
echo "RESULT $(python3 -c 'import json,sys; print(json.dumps({"scenario": sys.argv[1], "mode": sys.argv[2], "setup_rc": sys.argv[3], "link": sys.argv[4] == "1", "dry_run_changed": sys.argv[5], "phone": json.loads(sys.argv[6])}))' "$SCEN" "$MODE" "$SETUP_RC" "$([ -n "$LINK" ] && echo 1 || echo 0)" "$DRY_CHANGED" "$PHONE" 2>/dev/null)"
# A printed RESULT isn't a passing scenario. Check actual proxy and create
# responses; a 200 chat containing Hermes' no-provider warning is not a pass.
if [ "$MODE" = after ]; then
  case "$SCEN" in
    s1|s2)
      test "$SETUP_RC" = 0 && test -n "$LINK" && test "$DRY_CHANGED" = false || exit 1
      python3 - "$SCEN" "$PHONE" <<'PY'
import json,sys
scenario, phone = sys.argv[1], json.loads(sys.argv[2])
assert phone['models'] == 200 and phone['models_wrong_key'] == 401
assert phone['capabilities']['status'] == 200
assert phone['capabilities']['next_step'] == 'create_agent'
assert phone['profiles_probe']['status'] == 200
assert phone['create']['status'] == 200 and phone['create']['key_len'] == 64
assert phone['new_agent_models'] == 200
assert phone['named_key_cannot_create_siblings'] == 401
if scenario == 's1':
    assert phone['new_agent_chat']['reply'] == 'MOCK-LLM-OK'
else:
    assert phone['new_agent_capabilities']['next_step'] == 'configure_model'
    assert phone['after_model']['new_agent_chat']['reply'] == 'MOCK-LLM-OK'
print('ASSERTIONS OK', scenario)
PY
      test "$?" -eq 0 || exit 1
      ;;
    s3) test "$SETUP_RC" = 3 && test -z "$LINK" && test "$DRY_CHANGED" = false ;;
    s4-pypi) test "$SETUP_RC" = 4 && test -z "$LINK" ;;
  esac
fi
