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


async def test_probe_advertises_skip_bundled_and_description(hermes, tmp_path, monkeypatch):  # noqa: F811
    async def fake(argv, home, data):
        return {'supported': True, 'share_keys': True, 'skip_bundled': True, 'description': True}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    assert await call(hermes, tmp_path, 'GET') == (200, {
        'supported': True, 'share_keys': True, 'skip_bundled': True, 'description': True})


async def test_skip_bundled_and_description_reach_hermes(hermes, tmp_path, monkeypatch):  # noqa: F811
    jobs = []
    async def fake(argv, home, data):
        jobs.append(data)
        return {'name': data['name'], 'key': 'c' * 64, 'skipped_bundled': True}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    body = {'name': 'ava', 'display_name': 'Ava', 'instructions': '',
            'skip_bundled': True, 'description': 'Pays the bills'}
    assert await call(hermes, tmp_path, 'POST', body=body) == (200, {
        'profile': 'ava', 'key': 'c' * 64, 'warnings': [], 'skipped_bundled': True})
    assert jobs == [body]


@pytest.mark.parametrize('extra', [{'skip_bundled': 'yes'}, {'skip_bundled': 1},
                                   {'skip_bundled': True, 'clone_from': 'work'},
                                   {'description': 'two\nlines'}, {'description': 'x' * 201},
                                   {'description': '<b>'}, {'description': 5}])
async def test_bad_skip_or_description_never_create(hermes, tmp_path, monkeypatch, extra):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('invalid request spawned Hermes')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    body = {'name': 'ava', 'display_name': 'Ava', 'instructions': '', **extra}
    status, data = await call(hermes, tmp_path, 'POST', body=body)
    assert status == 422 and data['error'] == 'invalid_profile'


def _fake_provision(monkeypatch, fields):
    """A stand-in hermes_cli.profile_provision with the given request fields."""
    import dataclasses
    import types
    cls = dataclasses.make_dataclass('ProfileCreateRequest', [(f, object, dataclasses.field(default=None))
                                                             for f in fields])
    mod = types.ModuleType('hermes_cli.profile_provision')
    mod.ProfileCreateRequest = cls
    mod.provision_profile = lambda request: pytest.fail('created despite refusal')
    pkg = types.ModuleType('hermes_cli')
    pkg.profile_provision = mod
    monkeypatch.setitem(sys.modules, 'hermes_cli', pkg)
    monkeypatch.setitem(sys.modules, 'hermes_cli.profile_provision', mod)


def test_skip_bundled_is_feature_detected_from_hermes(monkeypatch):
    from herald_relay import profile_create_helper as helper
    _fake_provision(monkeypatch, ['name', 'description', 'no_skills'])
    assert helper.can_skip_bundled() is True
    _fake_provision(monkeypatch, ['name', 'description'])
    assert helper.can_skip_bundled() is False


def test_skip_bundled_refused_with_copy_or_old_hermes(monkeypatch):
    from herald_relay import profile_create_helper as helper
    monkeypatch.setattr(helper, 'supported', lambda: True)
    _fake_provision(monkeypatch, ['name', 'no_skills'])
    import types
    profiles = types.ModuleType('hermes_cli.profiles')
    profiles.normalize_profile_name = lambda n: n
    profiles.validate_profile_name = lambda n: None
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles', profiles)
    with pytest.raises(ValueError, match='copied agent'):
        helper.create({'name': 'ava', 'display_name': 'Ava', 'instructions': '',
                       'clone_from': 'work', 'skip_bundled': True})
    monkeypatch.setattr(helper, 'can_skip_bundled', lambda: False)
    with pytest.raises(ValueError, match='without bundled skills'):
        helper.create({'name': 'ava', 'display_name': 'Ava', 'instructions': '', 'skip_bundled': True})


# ── public agents ────────────────────────────────────────────────────────

PUBLIC = {'name': 'ava-pub', 'display_name': 'Ava', 'instructions': 'x' * 5000, 'public': True}


async def test_public_create_edit_delete_reach_hermes(hermes, tmp_path, monkeypatch):  # noqa: F811
    jobs = []

    async def fake(argv, home, data):
        jobs.append(data.get('op', 'create'))
        return {'name': data['name'], 'key': 'd' * 64, 'public': True, 'updated': True, 'deleted': True}
    monkeypatch.setattr(local_profiles, '_invoke', fake)
    status, data = await call(hermes, tmp_path, 'POST', body=PUBLIC)
    assert status == 200 and data['public'] is True
    assert await call(hermes, tmp_path, 'PUT', body=PUBLIC) == (200, {'profile': 'ava-pub', 'updated': True})
    assert await call(hermes, tmp_path, 'DELETE', path='/_herald/profiles?name=ava-pub') == (
        200, {'profile': 'ava-pub', 'deleted': True})
    assert jobs == ['create', 'update_public', 'delete_public']


async def test_unlocked_profile_is_never_reported_as_public(hermes, tmp_path, monkeypatch):  # noqa: F811
    async def older(argv, home, data):
        return {'name': data['name'], 'key': 'd' * 64}
    monkeypatch.setattr(local_profiles, '_invoke', older)
    status, data = await call(hermes, tmp_path, 'POST', body=PUBLIC)
    assert status == 502 and 'key' not in data


@pytest.mark.parametrize('method,body', [
    ('POST', {**PUBLIC, 'clone_from': 'work'}), ('POST', {**PUBLIC, 'public': 'yes'}),
    ('POST', {**PUBLIC, 'instructions': 'x' * 8001}), ('POST', {**PUBLIC, 'public': False}),
    ('PUT', {k: v for k, v in PUBLIC.items() if k != 'public'}), ('PUT', {**PUBLIC, 'share_keys': True}),
    ('DELETE', {'name': 'ava-pub'}), ('DELETE', '?name=../work'), ('DELETE', '?name=a&name=b'), ('DELETE', '')])
async def test_bad_public_request_never_reaches_hermes(hermes, tmp_path, monkeypatch, method, body):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('invalid request spawned Hermes')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    query = body if isinstance(body, str) else ''
    status, _ = await call(hermes, tmp_path, method, path='/_herald/profiles' + query, body=body)
    assert status == 422


@pytest.mark.parametrize('key', [None, 'work-key', 'wrong'])
async def test_only_the_main_key_edits_or_deletes(hermes, tmp_path, monkeypatch, key):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('Hermes subprocess invoked before authentication')
    monkeypatch.setattr(local_profiles, '_invoke', forbidden)
    for method, path in (('PUT', '/_herald/profiles'), ('DELETE', '/_herald/profiles?name=ava-pub')):
        assert (await call(hermes, tmp_path, method, key, path=path, body=PUBLIC))[0] == 401


def test_lock_config_removes_every_way_to_act_or_remember():
    from herald_relay import profile_create_helper as helper
    before = {'model': {'default': 'm'}, 'platform_toolsets': {'telegram': ['terminal']},
              'plugins': {'enabled': ['a'], 'x': 1}, 'auxiliary': {'vision': {'a': 1}}}
    locked = helper.lock_config(before, '/empty')
    assert helper.is_locked(locked) and not helper.is_locked(before)
    assert locked['model'] == {'default': 'm'} and locked['auxiliary']['vision'] == {'a': 1}
    assert all(v == [] for v in locked['platform_toolsets'].values())
    for section, key, value in (('platform_toolsets', 'api_server', ['web']),
                                ('platform_toolsets', 'telegram', ['web']),
                                ('memory', 'memory_enabled', True), ('plugins', 'enabled', ['a'])):
        assert not helper.is_locked({**locked, section: {**locked[section], key: value}})
    assert not helper.is_locked({**locked, 'mcp_servers': {'gmail': {}}})
    with pytest.raises(RuntimeError):
        helper.lock_config({'mcp_servers': {'gmail': {}}}, '/empty')


def test_private_words_name_this_computer_and_skip_generic_ones(monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(local_profiles.socket, 'gethostname', lambda: 'Eh-Latitude.lan')
    monkeypatch.setattr(local_profiles.getpass, 'getuser', lambda: 'Mohit')
    monkeypatch.setattr(local_profiles.Path, 'home', classmethod(lambda cls: Path('/home/mohit')))
    assert local_profiles.private_words() == ['eh-latitude', 'eh-latitude.lan', 'mohit']
    monkeypatch.setattr(local_profiles.socket, 'gethostname', lambda: 'pi')
    monkeypatch.setattr(local_profiles.getpass, 'getuser', lambda: 'root')
    monkeypatch.setattr(local_profiles.Path, 'home', classmethod(lambda cls: Path('/root')))
    assert local_profiles.private_words() == []
