"""Settings are scoped to the key's profile; deletion is deliberately harder."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_agent_settings as settings  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_screen import hermes  # noqa: E402,F401


def call(hermes, tmp_path, method, profile='work', key='work-key', body=None):
    prefix = '' if profile == 'default' else f'/p/{profile}'
    return settings.handle(method, prefix + '/_herald/agent-settings',
        {'Authorization': f'Bearer {key}'} if key else {}, body,
        hermes_url=hermes, hermes_home=tmp_path, hermes_python=[sys.executable])


def test_routes():
    assert is_local_door('/p/work/_herald/agent-settings')
    assert is_local_door('/_herald/agent-settings')
    assert not is_local_door('/p/../_herald/agent-settings')
    assert not is_local_door('/p/work/other/agent-settings')


@pytest.mark.parametrize('key', [None, 'default-key', 'wrong'])
async def test_other_key_cannot_read_or_write(hermes, tmp_path, monkeypatch, key):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    async def forbidden(*args):
        pytest.fail('spawned Hermes before checking the profile key')
    monkeypatch.setattr(settings, '_invoke', forbidden)
    for method, body in [('GET', None), ('PATCH', {'name': 'Ava', 'soul': 'Hello'}),
                         ('DELETE', {'confirm': 'work', 'acknowledge_unmanaged': True})]:
        assert (await call(hermes, tmp_path, method, key=key, body=body))[0] == 401


async def test_updates_and_delete_confirmation(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    seen = []
    async def fake(argv, root, job):
        seen.append(job)
        return {'supported': True} if job['op'] == 'get' else {'saved': True}
    monkeypatch.setattr(settings, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'GET'))[0] == 200
    assert (await call(hermes, tmp_path, 'PATCH', body={'name': 'Ava', 'soul': '# Ava'}))[0] == 200
    assert (await call(hermes, tmp_path, 'PATCH', body={'kind': 'skill', 'name': 'email', 'enabled': False}))[0] == 200
    assert (await call(hermes, tmp_path, 'PATCH', body={'kind': 'toolset', 'name': 'web', 'enabled': True}))[0] == 200
    assert (await call(hermes, tmp_path, 'DELETE', body={'confirm': 'Ava', 'acknowledge_unmanaged': True}))[0] == 422
    assert (await call(hermes, tmp_path, 'DELETE', body={'confirm': 'work', 'acknowledge_unmanaged': False}))[0] == 200
    assert [x['op'] for x in seen] == ['get', 'persona', 'skill', 'toolset', 'delete']


async def test_default_cannot_delete_even_if_named_in_body(hermes, tmp_path, monkeypatch):
    async def fake(argv, root, job):
        return {'error': 'invalid'} if job['op'] == 'delete' else {'supported': True}
    monkeypatch.setattr(settings, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'GET', profile='default', key='default-key'))[0] == 200
    assert (await call(hermes, tmp_path, 'DELETE', profile='default', key='default-key',
                       body={'confirm': 'default', 'acknowledge_unmanaged': True}))[0] == 422
