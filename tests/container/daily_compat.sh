#!/usr/bin/env bash
# Manual/daily compatibility gate: newest stable Hermes, clean container.
# Usage: bash tests/container/daily_compat.sh BASE_IMAGE LOCAL_RELAY WHEEL OUT_DIR
# BASE_IMAGE must be a disposable Ubuntu/Debian image with git, curl, Python3
# and a non-root qa user, e.g. the image built by tests/container/Dockerfile.base.
# LOCAL_RELAY must be a test relay on the same Docker network, never production.
# No volumes, host networking, privileged mode, host homes or host services.
# Exercises local AI status and link minting after setup; full fake-provider
# browser exchange is a separate container test (fake_ai_phone.py).
set -euo pipefail
if [ "$#" -ne 4 ]; then
  echo 'usage: daily_compat.sh BASE_IMAGE LOCAL_RELAY WHEEL OUT_DIR' >&2
  exit 2
fi
BASE="$1"; RELAY="$2"; WHEEL="$3"; OUT="$4"
NETWORK="${HERALD_COMPAT_NETWORK:-herald-zai-net}"
PREFIX="${HERALD_COMPAT_PREFIX:-herald-zai-}"
case "$PREFIX" in herald-zai-*|herald-zai2-*) ;; *) echo 'invalid container prefix' >&2; exit 2;; esac
case "$RELAY" in http://${PREFIX}relay:*) ;; *)
  echo 'refusing a non-local test relay' >&2; exit 2;; esac
[ -f "$WHEEL" ] || { echo 'wheel missing' >&2; exit 2; }
command -v docker >/dev/null
mkdir -p "$OUT"
C="${PREFIX}compat-$$"
cleanup() { docker rm -f "$C" >/dev/null 2>&1 || true; }
trap cleanup EXIT
# Only the test container's package state changes; the host is never mounted.
docker run -d --name "$C" --hostname "$C" --network "$NETWORK" "$BASE" >/dev/null
docker exec -u root "$C" sh -lc 'apt-get update -qq && apt-get install -y -qq libatomic1 >/dev/null'
docker exec "$C" mkdir -p /home/qa/t /home/qa/logs
docker cp "$(dirname "$0")/scenario.sh" "$C:/home/qa/t/scenario.sh"
docker cp "$(dirname "$0")/phone.py" "$C:/home/qa/t/phone.py"
docker cp "$(dirname "$0")/mock_llm.py" "$C:/home/qa/t/mock_llm.py"
docker cp "$WHEEL" "$C:/home/qa/t/$(basename "$WHEEL")"
# The official installer resolves the newest published stable release itself.
# Record the bytes that actually ran; no official installer checksum is published.
if ! docker exec "$C" sh -lc 'curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh -o /home/qa/official-install.sh && sha256sum /home/qa/official-install.sh > /home/qa/installer.sha256 && bash /home/qa/official-install.sh --non-interactive --skip-browser --skip-computer-use > /home/qa/logs/install.log 2>&1'; then
  docker exec "$C" cat /home/qa/logs/install.log > "$OUT/install.log" || true
  echo 'upstream install failed (saved install.log)' >&2
  exit 1
fi
docker exec "$C" cat /home/qa/logs/install.log > "$OUT/install.log"
docker exec "$C" cat /home/qa/installer.sha256 > "$OUT/installer.sha256"
docker exec "$C" sh -lc 'export PATH="$HOME/.local/bin:$PATH"; hermes --version' > "$OUT/hermes-version.txt"
docker exec "$C" sh -lc 'curl -fsSL -H "Accept: application/vnd.github+json" https://api.github.com/repos/NousResearch/hermes-agent/releases/latest | python3 -c "import json,sys; print(json.load(sys.stdin)[\"tag_name\"])"' > "$OUT/latest-stable.txt"
python3 - "$OUT/hermes-version.txt" "$OUT/latest-stable.txt" <<'PY'
import re,sys
installed=open(sys.argv[1]).read()
latest=open(sys.argv[2]).read().strip()
assert re.fullmatch(r'v\d+\.\d+\.\d+', latest), latest
assert re.search(r'Hermes Agent '+re.escape(latest)+r'\b', installed), (installed[:160], latest)
print('latest stable verified:', latest)
PY
# In the absence of a real account, the run uses the isolated mock model.
if docker exec -e TEST_RELAY="$RELAY" -e TEST_WHEEL="$(basename "$WHEEL")" "$C" sh -lc 'cd /home/qa; bash t/scenario.sh s2 after "$TEST_RELAY" "/home/qa/t/$TEST_WHEEL" > logs/scenario.log 2>&1'; then
  scenario_rc=0
else
  scenario_rc=$?
fi
docker exec "$C" cat /home/qa/logs/scenario.log > "$OUT/scenario.log"
[ "$scenario_rc" -eq 0 ] || { echo "scenario failed ($scenario_rc); saved scenario.log" >&2; exit "$scenario_rc"; }
python3 - "$OUT/scenario.log" <<'PY'
import json,sys
lines=open(sys.argv[1]).read().splitlines()
result=json.loads(next(x[7:] for x in reversed(lines) if x.startswith('RESULT ')))
p=result['phone']
assert result['setup_rc']=='0' and result['link'] and result['dry_run_changed']=='false'
assert p['models']==200 and p['models_wrong_key']==401
assert p['capabilities']['next_step']=='create_agent'
assert p['profiles_probe']['status']==200 and p['create']['status']==200
assert p['named_key_cannot_create_siblings']==401
assert p['agent_settings']==200
assert p['after_model']['new_agent_chat']['reply']=='MOCK-LLM-OK'
assert p['ai_status']['status']==200 and p['ai_status']['state'] in ('missing','connected')
assert p['ai_connect']['status']==200 and p['ai_connect']['has_link']
assert p['ai_connect']['expires_in']<=600
print('COMPATIBILITY PASS')
PY
