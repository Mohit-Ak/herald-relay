"""Moving an agent off a computer: read only, keyed, resumable, no credentials."""
import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_move, move_out_helper as helper  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_screen import hermes  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(local_move, '_root', lambda: tmp_path / 'copies')
    local_move._jobs.clear()


def call(hermes, tmp_path, method, path='/_herald/move', key='default-key'):  # noqa: F811
    return local_move.handle(method, path, {'Authorization': f'Bearer {key}'} if key else {}, None,
                             hermes_url=hermes, hermes_home=tmp_path, hermes_python=[sys.executable])


def test_route():
    assert is_local_door('/_herald/move') and is_local_door('/p/work/_herald/move?id=x')
    assert not local_move.matches('/_herald/move/x') and not local_move.matches('/p/../_herald/move')


@pytest.mark.parametrize('path,key', [('/_herald/move', None), ('/_herald/move', 'work-key'),
                                      ('/p/work/_herald/move', 'default-key'), ('/_herald/move', 'wrong')])
async def test_only_that_agents_key(hermes, tmp_path, monkeypatch, path, key):  # noqa: F811
    async def forbidden(*a):
        pytest.fail('read an agent without its key')
    monkeypatch.setattr(local_move, '_invoke', forbidden)
    for method in ('GET', 'POST', 'DELETE'):
        assert (await call(hermes, tmp_path, method, path, key))[0] == 401


async def _packed(hermes, tmp_path, monkeypatch, data=b'z' * 5_000_000):  # noqa: F811
    async def fake(argv, home, job, timeout):
        Path(job['out']).write_bytes(data)
        return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'chats': True}
    monkeypatch.setattr(local_move, '_invoke', fake)
    status, d = await call(hermes, tmp_path, 'POST')
    assert status == 202
    await local_move._jobs[d['id']]['task']
    return d['id'], data


async def test_pieces_rebuild_the_copy_and_can_be_repeated(hermes, tmp_path, monkeypatch):  # noqa: F811
    job, data = await _packed(hermes, tmp_path, monkeypatch, os.urandom(5_000_000))
    _, info = await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}')
    assert info['state'] == 'ready' and info['size'] == len(data)
    got = b''
    while True:
        s, p = await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}&offset={len(got)}')
        again = await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}&offset={len(got)}')
        assert s == 200 and again == (s, p)
        got += base64.b64decode(p['b64'])
        if p['eof']:
            break
    assert hashlib.sha256(got).hexdigest() == info['sha256']
    assert (await call(hermes, tmp_path, 'DELETE', f'/_herald/move?id={job}'))[0] == 200
    assert list((tmp_path / 'copies').iterdir()) == []
    assert (await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}'))[0] == 404


async def test_another_agent_cannot_fetch_it(hermes, tmp_path, monkeypatch):  # noqa: F811
    job, _ = await _packed(hermes, tmp_path, monkeypatch)
    assert (await call(hermes, tmp_path, 'GET', f'/p/work/_herald/move?id={job}&offset=0', 'work-key'))[0] == 404
    for bad in ('-1', 'x', '99999999999'):
        assert (await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}&offset={bad}'))[0] == 422


async def test_pressing_move_twice_packs_once_and_failure_leaves_nothing(hermes, tmp_path, monkeypatch):  # noqa: F811
    gate = asyncio.Event()

    async def slow(argv, home, job, timeout):
        Path(job['out']).write_bytes(b'half')
        await gate.wait()
        return {'error': 'move_failed'}
    monkeypatch.setattr(local_move, '_invoke', slow)
    _, a = await call(hermes, tmp_path, 'POST')
    _, b = await call(hermes, tmp_path, 'POST')
    assert a['id'] == b['id'] and len(local_move._jobs) == 1
    assert (await call(hermes, tmp_path, 'GET', f"/_herald/move?id={a['id']}&offset=0"))[0] == 409
    gate.set()
    await local_move._jobs[a['id']]['task']
    _, info = await call(hermes, tmp_path, 'GET', f"/_herald/move?id={a['id']}")
    assert info == {'state': 'failed'} and list((tmp_path / 'copies').iterdir()) == []


async def test_forgotten_copies_are_removed(hermes, tmp_path, monkeypatch):  # noqa: F811
    job, _ = await _packed(hermes, tmp_path, monkeypatch)
    folder = tmp_path / 'copies' / job
    os.utime(folder, (1, 1))
    assert (await call(hermes, tmp_path, 'GET', f'/_herald/move?id={job}'))[0] == 404
    assert not folder.exists()


# ── what is reported ─────────────────────────────────────────────────────

@pytest.mark.parametrize('url,private', [
    ('http://localhost:11434/v1', True), ('http://192.168.2.9:8000', True), ('http://spark.local', True),
    ('http://gpu-box:8000/v1', True), ('127.0.0.1:1234', True), ('https://api.anthropic.com', False), ('', False)])
def test_private_addresses(url, private):
    assert helper.is_private_address(url) is private


def test_report_names_things_without_values(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(helper, '_config', lambda home: {
        'model': {'provider': 'custom', 'base_url': 'http://192.168.1.4:8000/v1', 'default': 'qwen'},
        'mcp_servers': {'printer': {'command': 'x'}, 'linear': {'url': 'https://mcp.linear.app'},
                        'old': {'command': 'x', 'enabled': False}}})
    (tmp_path / '.env').write_text('API_SERVER_KEY=VAL1\nTELEGRAM_BOT_TOKEN=VAL2\nTAVILY_API_KEY=VAL3\nEMPTY=\n#X=VAL4\n')
    (tmp_path / 'cron').mkdir()
    (tmp_path / 'cron/jobs.json').write_text(json.dumps({'jobs': [
        {'name': 'news', 'enabled': True}, {'name': 'backup', 'enabled': False, 'workdir': '/srv/data'}]}))
    with sqlite3.connect(tmp_path / 'state.db') as db:
        db.execute('create table sessions(id)')
        db.execute('create table schema_version(version)')
        db.execute('insert into sessions values (1)')
        db.execute('insert into schema_version values (31)')
    before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in tmp_path.rglob('*') if p.is_file()}
    r = helper.inspect('default')
    assert (r['jobs'], r['jobs_on'], r['chats'], r['schema']) == (2, 1, 1, 31)
    assert [(x['kind'], x['name']) for x in r['stays']] == [
        ('local_model', 'qwen'), ('local_tool', 'printer'), ('job', 'backup')]
    assert [(x['kind'], x['name']) for x in r['sign_in_again']] == [
        ('connection', 'linear'), ('channel', 'Telegram'), ('key', 'TAVILY_API_KEY')]
    assert 'VAL' not in json.dumps(r)
    assert before == {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in tmp_path.rglob('*') if p.is_file()}


@pytest.mark.parametrize('name', ['../x', 'nope', 'A', ''])
def test_unknown_agents_are_refused(tmp_path, monkeypatch, name):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    with pytest.raises(ValueError):
        helper.inspect(name)


def test_chats_are_copied_whole_while_being_written(tmp_path, monkeypatch):
    import tarfile
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'h'))
    (tmp_path / 'h').mkdir()
    live = sqlite3.connect(tmp_path / 'h/state.db')
    live.execute('pragma journal_mode=wal')
    live.execute('create table sessions(id)')
    live.executemany('insert into sessions values (?)', [(i,) for i in range(500)])
    live.commit()
    live.execute('insert into sessions values (999)')  # an open write, not yet saved

    def export(profile, out):
        src = tmp_path / 'default'
        (src / 'memories').mkdir(parents=True)
        (src / 'memories/MEMORY.md').write_text('likes tea')
        (src / 'config.yaml').write_text('api_key: INLINE-KEY')
        (src / 'link').symlink_to('/etc/passwd')
        with tarfile.open(out, 'w:gz') as tar:
            tar.add(src, 'default')
        return Path(out)
    pkg, mod = types.ModuleType('hermes_cli'), types.ModuleType('hermes_cli.profiles')
    mod.export_profile = export
    monkeypatch.setitem(sys.modules, 'hermes_cli', pkg)
    monkeypatch.setitem(sys.modules, 'hermes_cli.profiles', mod)
    (tmp_path / 'o').mkdir()
    r = helper.pack('default', str(tmp_path / 'o/agent.tar.gz'))
    live.close()
    assert r['chats'] and [p.name for p in (tmp_path / 'o').iterdir()] == ['agent.tar.gz']
    with tarfile.open(tmp_path / 'o/agent.tar.gz') as tar:
        assert tar.getnames() == ['agent/memories', 'agent/memories/MEMORY.md', helper.CHATS]
        (tmp_path / 'x.db').write_bytes(tar.extractfile(helper.CHATS).read())
    with sqlite3.connect(tmp_path / 'x.db') as db:
        assert db.execute('select count(*) from sessions').fetchone()[0] == 500
