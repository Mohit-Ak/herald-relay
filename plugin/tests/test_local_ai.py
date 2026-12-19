import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from herald_relay import is_local_door, local_ai


@pytest.mark.asyncio
async def test_ai_link_is_profile_scoped_one_use_and_csrf(monkeypatch, tmp_path):
    root = tmp_path / 'hermes'
    named = root / 'profiles' / 'ada'
    named.mkdir(parents=True)
    async def owns(_url, prefix, headers):
        return headers.get('Authorization') == ('Bearer named' if prefix else 'Bearer root')
    monkeypatch.setattr(local_ai, '_caller_owns', owns)
    path = '/p/ada/_herald/ai/connect'
    kw = dict(hermes_url='http://localhost:8642', hermes_home=root,
              hermes_python=['/bin/python3'], relay_url='https://relay.test', device_token='device')
    assert is_local_door(path)
    assert (await local_ai.handle('POST', path, {'Authorization': 'Bearer root'}, {'provider': 'openai'}, **kw))[0] == 401
    code, answer = await local_ai.handle('POST', path, {'Authorization': 'Bearer named'}, {'provider': 'openai'}, **kw)
    assert code == 200
    link = urlsplit(answer['url'])
    assert link.path == '/hermes/d/device/p/ada/_herald/ai/page'
    assert len(link.fragment) >= 32
    assert 'named' not in answer['url']
    page = '/p/ada/_herald/ai/page'
    assert local_ai.public_page('GET', page)
    assert not local_ai.public_page('GET', '/p/ada/v1/models')
    assert not local_ai.public_page('POST', '/p/ada/_herald/ai/connect')
    assert (await local_ai.handle('GET', page, {}, None, **kw))[1]['__herald_page'].startswith('<!doctype html>')
    redeem = await local_ai.handle('POST', page + '/redeem', {}, {'ticket': link.fragment}, **kw)
    assert redeem[0] == 200
    cookie = redeem[1]['__herald_cookie'].split(';', 1)[0]
    csrf = redeem[1]['csrf']
    assert 'HttpOnly' in redeem[1]['__herald_cookie']
    assert 'SameSite=Strict' in redeem[1]['__herald_cookie']
    assert 'Path=/hermes/d/device/p/ada/_herald/ai/page' in redeem[1]['__herald_cookie']
    assert (await local_ai.handle('POST', page + '/redeem', {}, {'ticket': link.fragment}, **kw))[0] == 410
    status, fresh = await local_ai.handle('POST', path, {'Authorization': 'Bearer named'}, {'provider': 'anthropic'}, **kw)
    assert status == 200
    nonce = urlsplit(fresh['url']).fragment
    with local_ai._lock:
        until, where, provider, device = local_ai._tickets[nonce]
        local_ai._tickets[nonce] = (0, where, provider, device)
    assert (await local_ai.handle('POST', page + '/redeem', {}, {'ticket': nonce}, **kw))[0] == 410
    assert (await local_ai.handle('POST', page + '/start', {'Cookie': cookie}, {'provider': 'openai'}, **kw))[0] == 403
    assert (await local_ai.handle('POST', page + '/start', {'Cookie': cookie, 'X-Herald-AI-CSRF': csrf}, {'provider': 'anthropic'}, **kw))[0] == 403
    assert (await local_ai.handle('GET', '/_herald/ai/page/state', {'Cookie': cookie}, None, **kw))[0] == 410
    with local_ai._lock:
        for item in local_ai._sessions.values():
            item['until'] = 0
    assert (await local_ai.handle('GET', page + '/state', {'Cookie': cookie}, None, **kw))[0] == 410


def test_profile_cli_environment_does_not_inherit_bridge_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'parent-secret')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'parent-secret')
    monkeypatch.setenv('CLAUDE_CODE_OAUTH_TOKEN', 'parent-secret')
    monkeypatch.setenv('HERMES_DATA_DIR_SUFFIX', '/wrong-profile')
    env = local_ai._env(tmp_path / 'ada')
    assert env['HERMES_HOME'] == str(tmp_path / 'ada')
    assert not {'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN',
                'HERMES_DATA_DIR_SUFFIX'} & env.keys()


def test_claude_installer_is_explicit_bounded_and_local(tmp_path, monkeypatch):
    from types import SimpleNamespace
    home = tmp_path / 'ada'
    home.mkdir()
    fake = tmp_path / 'claude'
    calls = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def geturl(self): return 'https://downloads.claude.ai/claude-code-releases/bootstrap.sh'
        def read(self, n):
            assert n == 1024 * 1024 + 1
            return b'#!/bin/sh\n' + b'# safe fake\n' * 20
    class Opener:
        def open(self, req, timeout):
            assert req.full_url == 'https://claude.ai/install.sh' and timeout == 20
            assert req.get_header('User-agent') == 'curl/8.0'
            return Response()
    monkeypatch.setattr(local_ai.urllib.request, 'build_opener', lambda *_: Opener())
    monkeypatch.setattr(local_ai.shutil, 'which', lambda name, path=None: str(fake) if fake.exists() else None)
    def run(argv, **kw):
        calls.append(argv)
        assert argv[0] == 'bash' and Path(argv[1]).is_file()
        fake.write_text('fake executable')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(local_ai.subprocess, 'run', run)
    session = {'home': str(home), 'state': 'idle'}
    assert local_ai._ensure_claude_code(session, {'PATH': str(tmp_path)}) == str(fake)
    assert session['state'] == 'working' and len(calls) == 1
    assert not list(home.glob('.herald-claude-install-*'))


def test_only_provider_auth_failures_mark_expired(tmp_path):
    home = tmp_path / 'named'
    home.mkdir()
    assert not local_ai.mark_auth_failure(home, '429 quota exhausted')
    assert not local_ai.mark_auth_failure(home, '403 usage limit reached')
    assert not local_ai.mark_auth_failure(home, 'terminal tool HTTP 403')
    root = tmp_path / 'hermes'
    (root / 'profiles' / 'ada').mkdir(parents=True)
    event = {'type': 'run.failed', 'data': {'error': 'OpenAI provider 401 Unauthorized: invalid_grant'}}
    assert local_ai.observe_run_event('/p/ada/v1/runs/abc/events', event, root)
    assert local_ai._failure_time(root / 'profiles' / 'ada') is not None
    assert local_ai._failure_time(root) is None
    local_ai._remember_connected(root / 'profiles' / 'ada', 'openai')
    assert local_ai._last_connected(root / 'profiles' / 'ada') == 'openai'
    assert local_ai._last_connected(root) is None
    assert not local_ai.observe_run_event('/p/ada/v1/runs/abc/events',
        {'type': 'run.completed', 'data': {'error': 'OpenAI provider 401'}}, root)
