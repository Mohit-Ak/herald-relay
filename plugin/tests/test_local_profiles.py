"""Profile creation is a host-wide privilege, not a named agent privilege."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_profiles  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_screen import hermes  # noqa: E402,F401


def call(hermes, tmp_path, method, key='default-key', path='/_herald/profiles', body=None):  # noqa: F811
    return local_profiles.handle(method, path,
                                 {'Authorization': f'Bearer {key}'} if key else {},
                                 body, hermes_url=hermes, hermes_home=tmp_path,
                                 hermes_python=[sys.executable])


def test_route_only_default(monkeypatch):
    assert is_local_door('/_herald/profiles')
    assert not is_local_door('/p/work/_herald/profiles')
    assert not local_profiles.matches('/_herald/profiles/anything')
    assert not local_profiles.matches('/v1/profiles')


@pytest.mark.parametrize('key', [None, 'work-key', 'wrong'])
async def test_guest_cannot_probe_or_create(hermes, tmp_path, monkeypatch, key):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('Hermes subprocess invoked before authentication')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    for method in ('GET', 'POST'):
        status, data = await call(hermes, tmp_path, method, key, body={
            'name': 'ava', 'display_name': 'Ava', 'instructions': 'Books'})
        assert status == 401 and data['error'] == 'agent_key_required'


async def test_probe_and_create_use_hermes_without_leaking_key(hermes, tmp_path, monkeypatch):  # noqa: F811
    jobs = []
    async def fake(argv, home, data):
        jobs.append(data)
        if data.get('op') == 'probe':
            return {'supported': True}
        return {'name': data['name'], 'key': 'a' * 64}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    assert await call(hermes, tmp_path, 'GET') == (200, {'supported': True})
    assert await call(hermes, tmp_path, 'POST', body='{"name":"ava","display_name":"Ava","instructions":"Plan the week"}') == (
        200, {'profile': 'ava', 'key': 'a' * 64, 'warnings': []})
    assert jobs == [{'op': 'probe'}, {'name': 'ava', 'display_name': 'Ava', 'instructions': 'Plan the week'}]


@pytest.mark.parametrize('body', [None, {}, {'name': 'ava'},
    {'name': '../ava', 'display_name': 'Ava', 'instructions': ''},
    {'name': 'ava', 'display_name': 'Ava', 'instructions': '', 'key': 'x'},
    {'name': 'ava', 'display_name': 'Ava', 'instructions': 'x' * 601},
    {'name': 'ava', 'display_name': '<Ava>', 'instructions': ''},
    {'name': 'ava', 'display_name': 'Ava', 'instructions': 2}])
async def test_bad_request_never_creates(hermes, tmp_path, monkeypatch, body):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('invalid request spawned Hermes')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    status, data = await call(hermes, tmp_path, 'POST', body=body)
    assert status == 422 and data['error'] == 'invalid_profile'


async def test_unsupported_hides_control(hermes, tmp_path, monkeypatch):  # noqa: F811
    async def fake(*a):
        return {'supported': False}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'GET'))[0] == 501


async def test_probe_advertises_copy_and_keys_choices(hermes, tmp_path, monkeypatch):  # noqa: F811
    async def fake(argv, home, data):
        return {'supported': True, 'clone': True, 'share_keys': True,
                'profiles': ['default', 'work', '../x', 7]}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    assert await call(hermes, tmp_path, 'GET') == (200, {
        'supported': True, 'clone': True, 'profiles': ['default', 'work'], 'share_keys': True})


async def test_clone_and_no_shared_keys_reach_hermes(hermes, tmp_path, monkeypatch):  # noqa: F811
    jobs = []
    async def fake(argv, home, data):
        jobs.append(data)
        return {'name': data['name'], 'key': 'b' * 64, 'cloned_from': data.get('clone_from'),
                'shared_keys': data.get('share_keys', True)}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    body = {'name': 'ava', 'display_name': 'Ava', 'instructions': '', 'clone_from': 'work', 'share_keys': False}
    assert await call(hermes, tmp_path, 'POST', body=body) == (200, {
        'profile': 'ava', 'key': 'b' * 64, 'warnings': [], 'cloned_from': 'work', 'shared_keys': False})
    assert jobs == [body]


@pytest.mark.parametrize('extra', [{'clone_from': '../work'}, {'clone_from': 'ava'}, {'clone_from': 3},
                                   {'share_keys': 'no'}, {'share_keys': 0}, {'mirror_credentials': True}])
async def test_bad_copy_choices_never_create(hermes, tmp_path, monkeypatch, extra):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('invalid request spawned Hermes')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    body = {'name': 'ava', 'display_name': 'Ava', 'instructions': '', **extra}
    status, data = await call(hermes, tmp_path, 'POST', body=body)
    assert status == 422 and data['error'] == 'invalid_profile'


def test_env_never_carries_parent_api_key_and_no_share_keeps_no_keys():
    from herald_relay.profile_create_helper import env_lines
    base = '# Hermes profile env\nAPI_SERVER_KEY=copied\n'
    source = '# root\nexport API_SERVER_KEY=root\napi_server_key=lower\nOPENAI_API_KEY=sk-1\nFOO = bar\n'
    shared = env_lines(base, source, True)
    assert 'API_SERVER_KEY' not in shared.upper().replace('# HERMES', '')
    assert 'OPENAI_API_KEY=sk-1' in shared and 'FOO = bar' in shared
    assert shared.startswith('# Hermes profile env')
    alone = env_lines(base + 'ANTHROPIC_API_KEY=x\n', source, False)
    assert alone == '# Hermes profile env\n'
