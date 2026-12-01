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
