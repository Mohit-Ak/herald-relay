"""Drive the Claude PTY sign-in with a synthetic CLI via the local relay."""
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

root = pathlib.Path.home() / '.hermes'
home = root / 'profiles' / 'ada'
token = re.search(r'(?m)^\s*device_token:\s*["\']?([^\s"\']+)', (root/'config.yaml').read_text()).group(1)
key = re.search(r'(?m)^API_SERVER_KEY=(\S+)', (home/'.env').read_text()).group(1)
base = f'http://herald-zai2-relay:8082/hermes/d/{token}/p/ada'

def request(method, path, data=None, auth=True, cookie='', csrf=''):
    req = urllib.request.Request(base + path, method=method,
        data=json.dumps(data).encode() if data is not None else None)
    if auth: req.add_header('Authorization','Bearer '+key)
    if data is not None: req.add_header('Content-Type','application/json')
    if cookie: req.add_header('Cookie',cookie)
    if csrf: req.add_header('X-Herald-AI-CSRF',csrf)
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code,e.headers,e.read()

status, _, body = request('POST','/_herald/ai/connect',{'provider':'anthropic'})
assert status == 200
link = urlsplit(json.loads(body)['url'])
status, _, body = request('GET','/_herald/ai/page',auth=False)
assert status == 200 and body.startswith(b'<!doctype html>')
status,headers,body = request('POST','/_herald/ai/page/redeem',{'ticket':link.fragment},auth=False)
assert status == 200
cookie = headers['Set-Cookie'].split(';')[0]
csrf = json.loads(body)['csrf']
status,_,_ = request('POST','/_herald/ai/page/start',{'provider':'anthropic'},auth=False,cookie=cookie,csrf=csrf)
assert status == 200
for _ in range(90):
    time.sleep(.4)
    status,_,body = request('GET','/_herald/ai/page/state',auth=False,cookie=cookie)
    state = json.loads(body)
    if state['state'] in ('need_code','error'): break
assert state['state'] == 'need_code', state['message']
assert state['url'].startswith('https://claude.ai/oauth/authorize?')
status,_,_ = request('POST','/_herald/ai/page/code',{'code':'FAKE-CLAUDE-CODE'},auth=False,cookie=cookie,csrf=csrf)
assert status == 200
for _ in range(90):
    time.sleep(.4)
    status,_,body = request('GET','/_herald/ai/page/state',auth=False,cookie=cookie)
    state = json.loads(body)
    if state['state'] in ('done','error'): break
assert state['state'] == 'done', state['message']
status,_,body = request('GET','/_herald/ai/status')
assert status == 200
answer = json.loads(body)
assert answer['state'] == 'connected' and answer['provider'] == 'anthropic'
assert answer['plan_label'] == 'Claude Max'
print(json.dumps({'provider':'anthropic','page':True,'code_exchange':'fake-local-cli',
                  'state':answer['state'],'label':answer['plan_label']}))
