"""Settings are scoped to the key's profile; deletion is deliberately harder."""
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_agent_settings as settings  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_screen import hermes  # noqa: E402,F401


def call(hermes, tmp_path, method, profile='work', key='work-key', body=None, sub=''):
    prefix = '' if profile == 'default' else f'/p/{profile}'
    return settings.handle(method, prefix + '/_herald/agent-settings' + sub,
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


PNG = base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * 32).decode()


def test_avatar_route():
    assert is_local_door('/p/work/_herald/agent-settings/avatar')
    assert is_local_door('/_herald/agent-settings/avatar')
    assert not is_local_door('/p/work/_herald/agent-settings/avatar/../x')


async def test_mcp_switch_reaches_hermes(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    seen = []
    async def fake(argv, root, job):
        seen.append(job)
        return {'saved': True}
    monkeypatch.setattr(settings, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'PATCH', body={'kind': 'mcp', 'name': 'github', 'enabled': False}))[0] == 200
    assert seen == [{'op': 'mcp', 'profile': 'work', 'name': 'github', 'enabled': False}]
    assert (await call(hermes, tmp_path, 'PATCH', body={'kind': 'mcp', 'name': 'a b', 'enabled': True}))[0] == 422
    assert (await call(hermes, tmp_path, 'PATCH', body={'kind': 'mcp', 'name': 'x', 'enabled': 'yes'}))[0] == 422


async def test_avatar_put_get_delete(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    seen = []
    async def fake(argv, root, job):
        seen.append(job)
        return {'found': False} if job['op'] == 'avatar_get' else {'saved': True}
    monkeypatch.setattr(settings, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'PUT', sub='/avatar', body={'mime': 'image/png', 'data': PNG}))[0] == 200
    assert (await call(hermes, tmp_path, 'GET', sub='/avatar')) == (200, {'found': False})
    assert (await call(hermes, tmp_path, 'DELETE', sub='/avatar'))[0] == 200
    assert [(j['op'], j.get('mime')) for j in seen] == [
        ('avatar_put', 'image/png'), ('avatar_get', None), ('avatar_put', None)]


@pytest.mark.parametrize('body', [None, {'mime': 'image/gif', 'data': PNG}, {'mime': 'image/png', 'data': 'not base64!'},
                                  {'mime': 'image/jpeg', 'data': PNG},  # PNG bytes labelled JPEG
                                  {'mime': 'image/png', 'data': PNG, 'x': 1},
                                  {'mime': 'image/png', 'data': 'A' * (700 * 1024)}])
async def test_bad_avatar_never_reaches_hermes(hermes, tmp_path, monkeypatch, body):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    async def forbidden(*a):
        pytest.fail('invalid photo spawned Hermes')
    monkeypatch.setattr(settings, '_invoke', forbidden)
    assert (await call(hermes, tmp_path, 'PUT', sub='/avatar', body=body))[0] == 422


@pytest.mark.parametrize('key', [None, 'default-key'])
async def test_other_key_cannot_touch_avatar(hermes, tmp_path, monkeypatch, key):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    async def forbidden(*a):
        pytest.fail('spawned Hermes before checking the profile key')
    monkeypatch.setattr(settings, '_invoke', forbidden)
    for method in ('GET', 'PUT', 'DELETE'):
        assert (await call(hermes, tmp_path, method, key=key, sub='/avatar',
                           body={'mime': 'image/png', 'data': PNG}))[0] == 401


async def test_description_patch_reaches_hermes_as_one_line(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    seen = []
    async def fake(argv, root, job):
        seen.append(job)
        return {'saved': True, 'description': job['description']}
    monkeypatch.setattr(settings, '_invoke', fake)
    status, data = await call(hermes, tmp_path, 'PATCH', body={'description': '  Pays   the bills '})
    assert status == 200 and data['description'] == 'Pays the bills'
    assert seen == [{'op': 'description', 'profile': 'work', 'description': 'Pays the bills'}]
    # Clearing is allowed; multi-line, long, markup and extra keys are not.
    assert (await call(hermes, tmp_path, 'PATCH', body={'description': ''}))[0] == 200
    for bad in [{'description': 'a\nb'}, {'description': 'x' * 201}, {'description': '<i>'},
                {'description': 3}, {'description': 'ok', 'name': 'Ava'}]:
        assert (await call(hermes, tmp_path, 'PATCH', body=bad))[0] == 422
    assert len(seen) == 2


async def test_description_unsupported_on_old_hermes_is_501(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    async def fake(argv, root, job):
        return {'error': 'unsupported'}
    monkeypatch.setattr(settings, '_invoke', fake)
    assert (await call(hermes, tmp_path, 'PATCH', body={'description': 'Hi'}))[0] == 501


def test_helper_reads_and_writes_hermes_profile_yaml(tmp_path, monkeypatch):
    """The helper uses Hermes' own profile.yaml reader/writer, user-authored."""
    import types
    from herald_relay import agent_settings_helper as helper
    store = {}
    profiles = types.ModuleType('hermes_cli.profiles')
    profiles.read_profile_meta = lambda home: dict(store.get(home, {}))
    def write(home, *, description=None, description_auto=None):
        store.setdefault(home, {}).update(description=description, description_auto=description_auto)
    profiles.write_profile_meta = write
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles', profiles)
    assert helper._description(tmp_path) == {'description': '', 'description_supported': True}
    write(tmp_path, description='Line one\nline two  ' + 'x' * 300)
    got = helper._description(tmp_path)
    assert got['description'].startswith('Line one line two x') and len(got['description']) == 200
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles', types.ModuleType('hermes_cli.profiles'))
    assert helper._description(tmp_path) == {}


async def test_bulk_switch_is_one_hermes_call(hermes, tmp_path, monkeypatch):
    (tmp_path / 'profiles' / 'work').mkdir(parents=True)
    seen = []
    async def fake(argv, root, job):
        seen.append(job)
        return {'saved': True, 'count': len(job['names'])}
    monkeypatch.setattr(settings, '_invoke', fake)
    status, data = await call(hermes, tmp_path, 'PATCH',
                              body={'kind': 'skill', 'names': ['email', 'github'], 'enabled': False})
    assert status == 200 and data['count'] == 2
    assert seen == [{'op': 'bulk', 'profile': 'work', 'kind': 'skill',
                     'names': ['email', 'github'], 'enabled': False}]
    # MCP servers hold credentials in raw config: one at a time only. Bad names and shapes never reach Hermes.
    for bad in [{'kind': 'mcp', 'names': ['github'], 'enabled': True},
                {'kind': 'skill', 'names': [], 'enabled': True},
                {'kind': 'skill', 'names': ['a b'], 'enabled': True},
                {'kind': 'skill', 'names': ['ok', 3], 'enabled': True},
                {'kind': 'skill', 'names': 'email', 'enabled': True},
                {'kind': 'toolset', 'names': ['web'], 'enabled': 'yes'},
                {'kind': 'skill', 'names': ['x'] * 1001, 'enabled': True},
                {'kind': 'skill', 'names': ['x'], 'name': 'x', 'enabled': True}]:
        assert (await call(hermes, tmp_path, 'PATCH', body=bad))[0] == 422
    assert len(seen) == 1


def _fake_hermes(monkeypatch, tmp_path, *, with_usage=True):
    """Just enough of Hermes for the helper's get/bulk paths."""
    import types
    from herald_relay import agent_settings_helper as helper
    state = {'disabled': {'old-skill'}, 'tools': {'web', 'terminal'}}
    def mod(name, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        monkeypatch.setitem(sys.modules, name, m)
        return m
    mod('hermes_constants', get_default_hermes_root=lambda: tmp_path)
    mod('hermes_cli')
    mod('hermes_cli.config', load_config=lambda: {}, read_user_config_raw=lambda: {})
    mod('hermes_cli.skills_config', get_disabled_skills=lambda cfg: set(state['disabled']),
        save_disabled_skills=lambda cfg, d: state.update(disabled=set(d)))
    toolsets = [('web', '🔍 Web Search', 'web_search, web_extract'), ('terminal', '💻 Terminal', 'terminal, process'),
                ('video', '🎬 Video', 'video_analyze'), ('spotify', '🔌 Spotify', 'Play music')]
    mod('hermes_cli.tools_config', _get_effective_configurable_toolsets=lambda: list(toolsets),
        _get_platform_tools=lambda cfg, platform: set(state['tools']),
        _save_platform_tools=lambda cfg, platform, tools: state.update(tools=set(tools)),
        CONFIGURABLE_TOOLSETS=toolsets[:3], _DEFAULT_OFF_TOOLSETS={'video', 'spotify'})
    mod('toolsets', resolve_toolset=lambda key: {'web': ['web_search', 'web_extract']}.get(key, [key]))
    mod('tools')
    mod('tools.skills_tool', find_all_skills=lambda skip_disabled=False: [
        {'name': 'github', 'description': 'Work with  GitHub\n' + 'x' * 400, 'category': 'software-development'},
        {'name': 'old-skill', 'description': None, 'category': None},
        {'name': 'mine', 'description': 'My own', 'category': 'productivity'}])
    if with_usage:
        mod('tools.skill_usage', _external_skill_names=lambda: set(), _read_bundled_names=lambda: {'github'},
            _read_hub_installed_names=lambda: {'old-skill'},
            load_usage=lambda: {'github': {'use_count': 3, 'view_count': 2,
                                           'last_used_at': '2026-12-01T10:00:00+00:00',
                                           'last_viewed_at': '2026-12-05T08:00:00+00:00'}})
    else:
        monkeypatch.setitem(sys.modules, 'tools.skill_usage', None)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    return helper, state


def test_get_carries_what_the_browser_needs(tmp_path, monkeypatch):
    helper, _ = _fake_hermes(monkeypatch, tmp_path)
    got = helper.run({'op': 'get', 'profile': 'default'})
    assert got['features'] == ['details', 'bulk']
    github, old, mine = got['skills']
    # Older apps still read exactly these two keys.
    assert (github['name'], github['enabled'], old['enabled']) == ('github', True, False)
    assert github['description'].startswith('Work with GitHub x') and len(github['description']) == 300
    assert (github['category'], github['source'], github['uses']) == ('software-development', 'built-in', 5)
    assert github['last_used'] == '2026-12-05T08:00:00+00:00'
    assert (old['source'], old['description'], old['category']) == ('installed', '', None)
    assert mine['source'] == 'user' and 'last_used' not in mine
    web, terminal, video, spotify = got['toolsets']
    assert (web['name'], web['label'], web['enabled']) == ('web', '🔍 Web Search', True)
    assert web['tools'] == ['web_extract', 'web_search'] and web['description'] == 'web_search, web_extract'
    assert (web['source'], web['default'], spotify['source'], video['default']) == ('built-in', True, 'plugin', False)
    assert terminal.get('caution') is True and terminal.get('essential') is True
    assert 'caution' not in web and 'essential' not in web


def test_get_on_a_hermes_without_usage_records_still_lists(tmp_path, monkeypatch):
    helper, _ = _fake_hermes(monkeypatch, tmp_path, with_usage=False)
    got = helper.run({'op': 'get', 'profile': 'default'})
    assert [s['name'] for s in got['skills']] == ['github', 'old-skill', 'mine']
    assert all('source' not in s and 'uses' not in s for s in got['skills'])


def test_bulk_is_all_or_nothing(tmp_path, monkeypatch):
    helper, state = _fake_hermes(monkeypatch, tmp_path)
    assert helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'skill',
                       'names': ['github', 'mine', 'github'], 'enabled': False}) == {'saved': True, 'count': 2}
    assert state['disabled'] == {'old-skill', 'github', 'mine'}
    helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'skill', 'names': ['old-skill', 'mine'], 'enabled': True})
    assert state['disabled'] == {'github'}
    with pytest.raises(ValueError):
        helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'skill', 'names': ['mine', 'nope'], 'enabled': False})
    assert state['disabled'] == {'github'}
    helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'toolset', 'names': ['video', 'spotify'], 'enabled': True})
    assert state['tools'] == {'web', 'terminal', 'video', 'spotify'}
    helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'toolset', 'names': ['web', 'video'], 'enabled': False})
    assert state['tools'] == {'terminal', 'spotify'}
    with pytest.raises(ValueError):
        helper.run({'op': 'bulk', 'profile': 'default', 'kind': 'toolset', 'names': ['nope'], 'enabled': True})


def test_a_profiles_own_bridge_serves_that_profile(tmp_path, monkeypatch):
    """A profile with its own gateway has its own Bridge: HERMES_HOME is the profile."""
    helper, _ = _fake_hermes(monkeypatch, tmp_path)
    home = tmp_path / 'profiles' / 'velvet'
    home.mkdir(parents=True)
    monkeypatch.setenv('HERMES_HOME', str(home))
    got = helper.run({'op': 'get', 'profile': 'default'})
    assert (got['profile'], got['name'], got['can_delete']) == ('default', 'velvet', False)
    with pytest.raises(ValueError):
        helper.run({'op': 'delete', 'profile': 'default', 'acknowledge_unmanaged': True})
    assert home.is_dir()
    # Any other directory is still refused.
    other = tmp_path / 'elsewhere'
    other.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(other))
    with pytest.raises(ValueError):
        helper.run({'op': 'get', 'profile': 'default'})
