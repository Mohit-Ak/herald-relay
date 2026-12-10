"""Disposable container proof: browser round trips through a LOCAL relay.

No real provider request. The fake CLI emits a fake device code and writes a
synthetic nonfunctional pool entry after local approval. Print states only.
"""
import json
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

root = pathlib.Path.home() / '.hermes'
named = root / 'profiles' / 'ada'
config = (root / 'config.yaml').read_text()
token = re.search(r'(?m)^\s*device_token:\s*["\']?([^\s"\']+)', config).group(1)
key = re.search(r'(?m)^API_SERVER_KEY=(\S+)', (named / '.env').read_text()).group(1)
base = f'http://herald-zai2-relay:8082/hermes/d/{token}/p/ada'


def request(method, path, data=None, auth=True, cookie='', csrf=''):
    url = path if path.startswith('http') else base + path
    body = json.dumps(data).encode() if data is not None else None
    r = urllib.request.Request(url, method=method, data=body)
    if auth:
        r.add_header('Authorization', 'Bearer ' + key)
    if body is not None:
        r.add_header('Content-Type', 'application/json')
    if cookie:
        r.add_header('Cookie', cookie)
    if csrf:
        r.add_header('X-Herald-AI-CSRF', csrf)
    try:
        with urllib.request.urlopen(r, timeout=40) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def status():
    code, _, data = request('GET', '/_herald/ai/status')
    assert code == 200, code
    return json.loads(data)


def login():
    code, _, result = request('POST', '/_herald/ai/connect', {'provider':'openai'})
    assert code == 200, code
    info = json.loads(result)
    link = urlsplit(info['url'])
    assert link.path.endswith('/p/ada/_herald/ai/page') and link.fragment and info['expires_in'] <= 600
    assert key not in info['url']
    code, h, page = request('GET', link.path.replace('/hermes/d/' + token + '/p/ada', ''), auth=False)
    assert code == 200 and h['Content-Type'].startswith('text/html') and b'Connect your AI' in page
    code, h, result = request('POST', '/_herald/ai/page/redeem', {'ticket':link.fragment}, auth=False)
    assert code == 200 and h.get('Set-Cookie')
    cookie = h['Set-Cookie'].split(';')[0]
    csrf = json.loads(result)['csrf']
    replay, _, _ = request('POST', '/_herald/ai/page/redeem', {'ticket':link.fragment}, auth=False)
    assert replay == 410
    wrong, _, _ = request('POST', '/_herald/ai/page/start', {'provider':'anthropic'}, auth=False, cookie=cookie, csrf=csrf)
    assert wrong == 403
    other, _, _ = request('GET', '/v1/models', auth=False, cookie=cookie)
    assert other == 401
    code, _, _ = request('POST', '/_herald/ai/page/start', {'provider':'openai'}, auth=False, cookie=cookie, csrf=csrf)
    assert code == 200, code
    for _ in range(70):
        time.sleep(.5)
        code, _, result = request('GET', '/_herald/ai/page/state', auth=False, cookie=cookie)
        if code != 200:
            raise AssertionError(('page state', code))
        state = json.loads(result)
        if state['state'] in ('waiting', 'error'):
            break
    assert state['state'] == 'waiting', state.get('message')
    assert state['code'] == 'TEST-TEST'
    (named / '.fake-approved').write_text('approved')
    for _ in range(70):
        time.sleep(.5)
        _, _, result = request('GET', '/_herald/ai/page/state', auth=False, cookie=cookie)
        state = json.loads(result)
        if state['state'] in ('done', 'error'):
            break
    assert state['state'] == 'done', state.get('message')
    assert status()['state'] == 'connected', status()['state']
    return {'link_single_use': replay == 410, 'csrf': wrong == 403,
            'not_agent_key': other == 401, 'page': code == 200,
            'connected': status()['state']}


def expire():
    path = named / 'auth.json'
    state = json.loads(path.read_text())
    entry = state['credential_pool']['openai-codex'][0]
    entry['expires_at_ms'] = 1
    entry.pop('refresh_token', None)
    # The synthetic JWT payload itself must also be expired; Hermes checks it.
    import base64
    header, payload, tail = entry['access_token'].split('.')
    data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    data['exp'] = 1
    middle = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')
    entry['access_token'] = f'{header}.{middle}.{tail}'
    path.write_text(json.dumps(state))
    assert status()['state'] == 'expired', status()['state']
    return status()['state']


assert status()['state'] == 'missing', status()['state']
first = login()
expired = expire()
# Restore a synthetic connected row; feed the same provider-auth error that a
# failed run's SSE classifier passes to mark_auth_failure. No real provider run.
from datetime import datetime
path = named / 'auth.json'
state = json.loads(path.read_text())
entry = state['credential_pool']['openai-codex'][0]
entry['expires_at_ms'] = int((time.time() + 3600) * 1000)
path.write_text(json.dumps(state))
# Reconnect first restores a valid synthetic JWT; then the classifier marker
# makes a previously connected status expired immediately.
second = login()
subprocess.run([str(pathlib.Path.home() / '.herald-relay/bin/python'), '-c',
    'from pathlib import Path; from herald_relay.local_ai import mark_auth_failure; '
    'assert mark_auth_failure(Path("/home/qa/.hermes/profiles/ada"), "OpenAI provider 401 Unauthorized invalid_grant")'],
    check=True, capture_output=True)
assert status()['state'] == 'expired', status()['state']
third = login()
print(json.dumps({'initial':'missing','first':first,'forced_expiry':expired,
                  'auth_failure':'expired','reconnect':third['connected']}))
