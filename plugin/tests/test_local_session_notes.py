"""Job result into a Herald chat (Mohit-Ak/herald#665): owner-only, api_* only,
validated, and a real append in the authenticated profile's store."""
import importlib.util
import sys
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_session_notes  # noqa: E402
from herald_relay.relay_client import HeraldRelayClient  # noqa: E402

OWNER = {'Authorization': 'Bearer named'}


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


def test_route_shape():
    assert is_local_door('/_herald/session-notes')
    assert is_local_door('/p/work/_herald/session-notes/api_abc')
    assert not is_local_door('/_herald/session-notes/tg_private')
    assert not is_local_door('/_herald/session-notes/api_abc/../x')
    assert not local_session_notes.matches('/_herald/session-notes/api_' + 'a' * 121)


@pytest.mark.parametrize('body', [
    None, {}, {'content': ''}, {'content': '   '}, {'content': 'x' * 16001},
    {'content': 'ok', 'extra': 1}, {'content': 'ok', 'job_id': '../x'},
    {'content': 'ok', 'run_id': 5}, {'content': 'ok', 'title': 'x' * 201},
])
def test_invalid_notes_are_refused(body):
    assert local_session_notes._valid_note(body) is None


def test_valid_note_keeps_only_safe_metadata():
    assert local_session_notes._valid_note(
        {'content': 'Done', 'job_id': 'a1b2', 'run_id': '2026-12-01_09-00-00.md', 'title': 'Brief'}
    ) == {'content': 'Done', 'meta': {'job_id': 'a1b2', 'run_id': '2026-12-01_09-00-00.md', 'title': 'Brief'}}


async def test_owner_methods_and_append(hermes, tmp_path, monkeypatch):
    from herald_relay import tunnel_cli
    (tmp_path / 'profiles/work').mkdir(parents=True)
    monkeypatch.setattr(tunnel_cli, 'HERMES_HOME', tmp_path)
    monkeypatch.setattr(tunnel_cli, '_hermes_command', lambda: [sys.executable])
    client = HeraldRelayClient('https://relay.example', 'device', hermes)
    probe = '/p/work/_herald/session-notes'
    path = '/p/work/_herald/session-notes/api_abc'
    note = {'content': 'Morning brief: 2 urgent emails.', 'job_id': 'a1b2c3', 'run_id': '2026-12-01_09-00-00.md'}
    # Wrong profile key: refused before anything runs.
    assert (await client.screen_request('POST', path, {'Authorization': 'Bearer owner'}, note))[0] == 401
    assert (await client.screen_request('GET', path, OWNER, None))[0] == 405
    assert (await client.screen_request('POST', probe, OWNER, note))[0] == 405
    assert (await client.screen_request('POST', path, OWNER, {'content': ''}))[0] == 422
    assert (await client.screen_request('GET', '/p/missing/_herald/session-notes', {'Authorization': 'Bearer named'}, None))[0] == 404
    if importlib.util.find_spec('persistence_assembly') is None and importlib.util.find_spec('hermes_state') is None:
        assert (await client.screen_request('GET', probe, OWNER, None))[0] == 501
        return  # Plugin-only CI has no Hermes installed; the door degrades safely.
    assert (await client.screen_request('GET', probe, OWNER, None)) == (200, {'supported': True})
    # Unknown session: nothing is created.
    assert (await client.screen_request('POST', path, OWNER, note))[0] == 404
    if importlib.util.find_spec('persistence_assembly') is None:
        return
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession
    from persistence.conversation.messages import NewMessage, ReplaceMode
    with open_persistence(profile_scope(home=tmp_path / 'profiles/work')) as db:
        db.sessions.create(NewSession(session_id='api_abc', source='api_server'))
        db.sessions.create(NewSession(session_id='api_tg', source='telegram'))
        db.messages.replace_transcript('api_abc', [NewMessage(role='user', content='hi'),
            NewMessage(role='assistant', content='hello')], ReplaceMode.DESTRUCTIVE)
    # Another platform's session is not a Herald chat.
    assert (await client.screen_request('POST', '/p/work/_herald/session-notes/api_tg', OWNER, note))[0] == 404
    assert (await client.screen_request('POST', path, OWNER, note)) == (201, {'appended': True})
    with open_persistence(profile_scope(home=tmp_path / 'profiles/work')) as db:
        rows = db.messages.read_transcript('api_abc')
    assert [(r.role, r.content) for r in rows][-1] == ('assistant', note['content'])
    assert len(rows) == 3
