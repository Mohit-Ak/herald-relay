"""Job archive is profile-scoped, authenticated and bounded."""
import sys
from pathlib import Path

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import is_local_door, local_job_runs  # noqa: E402
from herald_relay.relay_client import HeraldRelayClient  # noqa: E402


@pytest.fixture
async def hermes():
    async def models(request):
        profile = request.match_info.get('profile', '')
        key = 'work-key' if profile else 'default-key'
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


def archive(home, profile='', job='abc', name='2026-11-30_10-11-12.md', content='hello'):
    folder = home / ('profiles/work/' if profile else '') / 'cron/output' / job
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(f'# Cron Job: Test\n**Job ID:** {job}\n**Run Time:** now\n**Status:** completed\n\n{content}')
    return folder / name


async def call(hermes, home, path, key='default-key', method='GET'):
    return await local_job_runs.handle(method, path, {'Authorization': f'Bearer {key}'} if key else {}, None,
                                       hermes_url=hermes, hermes_home=home)


@pytest.mark.asyncio
async def test_list_and_read_job_scoped_output(hermes, tmp_path):
    file = archive(tmp_path, content='full answer')
    path = '/_herald/jobs/abc/runs'
    assert is_local_door(path)
    status, body = await call(hermes, tmp_path, path)
    assert status == 200
    assert body['runs'] == [{'id': file.name, 'started_at': '2026-11-30T10:11:12',
                             'status': 'completed', 'output_path': f'cron/output/abc/{file.name}'}]
    status, body = await call(hermes, tmp_path, f'{path}/{file.name}')
    assert status == 200 and 'full answer' in body['output'] and not body['truncated']
    assert (await call(hermes, tmp_path, '/_herald/jobs/new/runs')) == (200, {'runs': []})


@pytest.mark.asyncio
async def test_profile_key_and_path_isolation(hermes, tmp_path):
    archive(tmp_path, profile='work', content='private work answer')
    path = '/p/work/_herald/jobs/abc/runs'
    assert (await call(hermes, tmp_path, path))[0] == 401
    assert (await call(hermes, tmp_path, path, key=''))[0] == 401
    assert (await call(hermes, tmp_path, path, key='work-key'))[0] == 200
    assert (await call(hermes, tmp_path, '/_herald/jobs/abc/runs')) == (200, {'runs': []})
    for bad in ('/_herald/jobs/../runs', '/_herald/jobs/a%2Fb/runs', '/p/../_herald/jobs/abc/runs'):
        assert not is_local_door(bad)


@pytest.mark.asyncio
async def test_tunnel_dispatches_archive_route(hermes, tmp_path, monkeypatch):
    from herald_relay import tunnel_cli
    monkeypatch.setattr(tunnel_cli, 'HERMES_HOME', tmp_path)
    archive(tmp_path)
    client = HeraldRelayClient('https://relay.example', 'device', hermes)
    code, body = await client.screen_request('GET', '/_herald/jobs/abc/runs',
                                              {'Authorization': 'Bearer default-key'}, None)
    assert code == 200 and body['runs'][0]['status'] == 'completed'


@pytest.mark.asyncio
async def test_cap_symlinks_and_methods(hermes, tmp_path):
    file = archive(tmp_path, content='x' * (local_job_runs.MAX_OUTPUT + 100))
    path = f'/_herald/jobs/abc/runs/{file.name}'
    code, body = await call(hermes, tmp_path, path)
    assert code == 200 and body['truncated'] and len(body['output'].encode()) <= local_job_runs.MAX_OUTPUT
    assert (await call(hermes, tmp_path, path, method='POST'))[0] == 405
    outside = tmp_path / 'secret.md'
    outside.write_text('secret')
    file.unlink()
    file.symlink_to(outside)
    assert (await call(hermes, tmp_path, path))[0] == 404
    assert (await call(hermes, tmp_path, '/_herald/jobs/abc/runs')) == (200, {'runs': []})
    other = tmp_path / 'elsewhere'
    other.mkdir()
    (tmp_path / 'cron/output/linked').symlink_to(other, target_is_directory=True)
    assert (await call(hermes, tmp_path, '/_herald/jobs/linked/runs'))[0] == 404
