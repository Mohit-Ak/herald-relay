"""Point-in-time branch: source remains intact and only prefix is copied."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_session_branch  # noqa: E402
from herald_relay.relay_client import HeraldRelayClient  # noqa: E402


@pytest.fixture
async def hermes():
    async def models(request):
        key = 'named' if request.match_info.get('profile') else 'owner'
        return web.json_response({'data': []}, status=200 if request.headers.get('Authorization') == f'Bearer {key}' else 401)
    app = web.Application()
    app.router.add_get('/v1/models', models)
    app.router.add_get('/p/{profile}/v1/models', models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    yield f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    await runner.cleanup()


async def test_owner_and_profile_route(hermes, tmp_path, monkeypatch):
    from herald_relay import tunnel_cli
    (tmp_path / 'profiles/work').mkdir(parents=True)
    monkeypatch.setattr(tunnel_cli, 'HERMES_HOME', tmp_path)
    monkeypatch.setattr(tunnel_cli, '_hermes_command', lambda: [sys.executable])
    client = HeraldRelayClient('https://relay.example', 'device', hermes)
    path = '/p/work/_herald/sessions/api_abc/branch'
    assert is_local_door(path)
    assert not is_local_door('/_herald/sessions/tg_private/branch')
    assert (await client.screen_request('GET', path, {'Authorization': 'Bearer owner'}, None))[0] == 401
    import importlib.util
    if importlib.util.find_spec('persistence_assembly') is None:
        assert (await client.screen_request('GET', path, {'Authorization': 'Bearer named'}, None))[0] == 501
        return  # Plugin-only CI has no Hermes installed; the door degrades safely.
    assert (await client.screen_request('GET', path, {'Authorization': 'Bearer named'}, None))[0] == 404
    assert (await client.screen_request('POST', path, {'Authorization': 'Bearer named'}, {'before_message_id': True}))[0] == 422
    assert (await client.screen_request('DELETE', path, {'Authorization': 'Bearer named'}, None))[0] == 405
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession
    from persistence.conversation.messages import NewMessage, ReplaceMode
    with open_persistence(profile_scope(home=tmp_path / 'profiles/work')) as db:
        db.sessions.create(NewSession(session_id='api_abc', source='api_server'))
        db.messages.replace_transcript('api_abc', [NewMessage(role='user', content='hi'),
            NewMessage(role='assistant', content='hello')], ReplaceMode.DESTRUCTIVE)
        target_id = int(db.messages.read_transcript('api_abc')[0].id)
    assert (await client.screen_request('GET', path, {'Authorization': 'Bearer named'}, None)) == (200, {'supported': True})
    code, result = await client.screen_request('POST', path, {'Authorization': 'Bearer named'},
                                               {'before_message_id': target_id})
    assert code == 201, result
    with open_persistence(profile_scope(home=tmp_path / 'profiles/work')) as db:
        assert db.sessions.get(result['session_id']).parent_session_id == 'api_abc'
        assert not db.messages.read_transcript(result['session_id'])
        assert len(db.messages.read_transcript('api_abc')) == 2


def test_helper_copies_prefix_without_mutating_source(tmp_path):
    pytest.importorskip('persistence_assembly', reason='Hermes is not installed in plugin-only CI')
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession
    from persistence.conversation.messages import NewMessage, ReplaceMode
    home = tmp_path / 'profile'
    home.mkdir()
    with open_persistence(profile_scope(home=home)) as db:
        db.sessions.create(NewSession(session_id='api_source', source='api_server'))
        db.sessions.set_title('api_source', 'Original')
        db.messages.replace_transcript('api_source', [
            NewMessage(role='user', content='first'), NewMessage(role='assistant', content='reply'),
            NewMessage(role='user', content='second'), NewMessage(role='assistant', content='later'),
        ], ReplaceMode.DESTRUCTIVE)
        ids = [int(row.id) for row in db.messages.read_transcript('api_source')]
    env = dict(os.environ, HERMES_HOME=str(home))
    helper = Path(local_session_branch.__file__).with_name('session_branch_helper.py')
    cmd = [sys.executable, str(helper)]
    import json
    def run(target):
        return json.loads(subprocess.check_output(cmd, input=json.dumps({
            'session_id': 'api_source', 'before_message_id': target,
        }).encode(), env=env, cwd=home))
    assert run(ids[1])['error'] == 'invalid_target'
    empty = run(ids[0])
    assert empty['copied_messages'] == 0
    assert run(ids[2])['copied_messages'] == 2
    result = run(ids[2])
    with open_persistence(profile_scope(home=home)) as db:
        assert [r.content for r in db.messages.read_transcript('api_source')] == ['first', 'reply', 'second', 'later']
        assert db.sessions.get('api_source').ended_at is None
        assert [r.content for r in db.messages.read_transcript(result['session_id'])] == ['first', 'reply']
        from persistence.conversation.messages import TranscriptRead
        assert [r.content for r in db.messages.read_transcript(
            result['session_id'], TranscriptRead(include_lineage=True))] == ['first', 'reply']
        assert db.sessions.get(result['session_id']).parent_session_id == 'api_source'
        assert result['parent_title'] == 'Original'
