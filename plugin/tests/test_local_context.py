"""Context door: owner/profile isolation, feature detection and real stored estimation."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from herald_relay import is_local_door, local_context, tunnel_cli
from herald_relay.relay_client import HeraldRelayClient
from .test_local_job_runs import hermes  # noqa: F401


@pytest.mark.asyncio
async def test_route_auth_profile_and_dispatch(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles/work').mkdir(parents=True)
    monkeypatch.setattr(tunnel_cli, 'HERMES_HOME', tmp_path)
    monkeypatch.setattr(tunnel_cli, '_hermes_command', lambda: [sys.executable])
    stub = AsyncMock(return_value={
        'context_used': 8100, 'context_max': 10000, 'context_estimated': True,
        'categories': [{'id': 'conversation', 'tokens': 3000, 'label': 'Conversation'}],
    })
    monkeypatch.setattr(local_context, '_run', stub)
    client = HeraldRelayClient('https://relay.example', 'device', hermes)
    path = '/p/work/_herald/sessions/api_123_abc/context'
    assert is_local_door(path)
    assert not is_local_door('/p/../_herald/sessions/api_123_abc/context')
    assert not is_local_door('/_herald/sessions/..%2Fsecret/context')
    assert (await client.screen_request('GET', path, {'Authorization': 'Bearer default-key'}, None))[0] == 401
    stub.assert_not_awaited()
    code, result = await client.screen_request('GET', path,
        {'Authorization': 'Bearer work-key'}, None)
    assert code == 200 and result['context_used'] == 8100
    stub.assert_awaited_once_with([sys.executable], tmp_path / 'profiles/work', 'api_123_abc')
    assert (await client.screen_request('POST', path, {'Authorization': 'Bearer work-key'}, None))[0] == 405


@pytest.mark.asyncio
async def test_old_hermes_and_missing_session_answer_404(hermes, tmp_path, monkeypatch):
    for error in ('unsupported', 'not_found'):
        monkeypatch.setattr(local_context, '_run', AsyncMock(return_value={'error': error}))
        result = await local_context.handle('GET', '/_herald/sessions/api_123_abc/context',
            {'Authorization': 'Bearer default-key'}, None, hermes_url=hermes,
            hermes_home=tmp_path, hermes_python=[sys.executable])
        assert result == (404, {'error': error})


def test_real_hermes_helper_stored_categories(tmp_path):
    """Exercise real Hermes SessionDB and estimator on an isolated scratch home.

    Needs a Hermes install importable by this interpreter; CI has none, so it
    skips there and runs on dev hosts where the plugin lives inside Hermes."""
    pytest.importorskip('hermes_state', reason='real Hermes not installed in this interpreter')
    hermes_python = Path(sys.executable)
    script = r'''
import json
from pathlib import Path
from hermes_state import SessionDB
from persistence_assembly import open_persistence, profile_scope
from persistence.conversation.sessions import NewSession
from persistence.conversation.messages import NewMessage
home = Path(__import__('os').environ['HERMES_HOME'])
with open_persistence(profile_scope(home=home), eager=True) as store:
    store.sessions.create(NewSession(session_id='api_123_abc', source='api_server',
        model='test-model', system_prompt='System rules <available_skills>skill-a</available_skills>',
        model_config={'provider': 'test', 'context_length': 10000}))
    store.messages.append('api_123_abc', NewMessage.from_live({'role': 'user', 'content': 'Hello agent'}))
'''
    env = {**os.environ, 'HERMES_HOME': str(tmp_path)}
    # Do not let this subprocess find the local source checkout by PYTHONPATH.
    env.pop('PYTHONPATH', None)
    setup = subprocess.run([str(hermes_python), '-c', script], env=env,
        cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert setup.returncode == 0, setup.stderr[-1000:]
    result = subprocess.run([str(hermes_python), str(local_context._HELPER)],
        input=json.dumps({'session_id': 'api_123_abc'}), env=env,
        cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-1000:]
    payload = json.loads(result.stdout.splitlines()[-1])
    assert payload.get('error') is None, payload
    assert payload['context_max'] == 10000
    assert payload['context_used'] == payload['estimated_total']
    assert payload['context_estimated'] is True
    assert {c['id'] for c in payload['categories']} >= {'system_prompt', 'skills', 'conversation'}
    assert all('content' not in c and 'Hello' not in json.dumps(c) for c in payload['categories'])
    # Other source/session ids cannot read anything even with the right profile key.
    other = subprocess.run([str(hermes_python), str(local_context._HELPER)],
        input=json.dumps({'session_id': 'api_nonexistent'}), env=env,
        cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert json.loads(other.stdout.splitlines()[-1]) == {'error': 'not_found'}
