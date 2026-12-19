#!/usr/bin/env python3
"""Only inside herald-zai2 disposable containers: fake OpenAI approval.

It does not contact a provider; its synthetic JWT is not a real credential.
All other Hermes commands delegate to the official installed launcher.
"""
import base64
import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
real = str(pathlib.Path.home() / '.local/bin/hermes.real')
if args[:3] == ['plugins', 'install', 'claude-subscription-directsdk']:
    sys.exit(0)  # fake provider: do not download or enable a real plugin
if args[:3] != ['auth', 'add', 'openai-codex']:
    os.execv(real, [real, *args])

home = pathlib.Path(os.environ['HERMES_HOME'])
print('TEST-TEST', flush=True)
marker = home / '.fake-approved'
for _ in range(120):
    if marker.exists():
        marker.unlink()
        break
    time.sleep(.25)
else:
    sys.exit(1)

def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj, separators=(',', ':')).encode()).decode().rstrip('=')

expiry = time.time() + 3600
jwt = f'{b64({"alg":"none"})}.{b64({"exp":expiry,"https://api.openai.com/auth":{"chatgpt_account_id":"fake-only"}})}.fake'
path = home / 'auth.json'
try:
    state: dict = json.loads(path.read_text())
except (OSError, ValueError):
    state = {'version': 1}
state.setdefault('credential_pool', {})['openai-codex'] = [{
    'id': 'fake-only', 'provider': 'openai-codex', 'label': 'fake-only',
    'auth_type': 'oauth', 'source': 'manual:device_code', 'priority': 0,
    'access_token': jwt, 'refresh_token': 'fake-refresh-do-not-use',
    'expires_at_ms': int(expiry * 1000),
}]
path.write_text(json.dumps(state))
os.chmod(path, 0o600)
