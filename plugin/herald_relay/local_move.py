"""Copy one agent off this computer, for "Move to Herald Cloud".

    GET    [/p/<profile>]/_herald/move            what would move (read only)
    POST   [/p/<profile>]/_herald/move            start packing a copy
    GET    [/p/<profile>]/_herald/move?id=<id>    packing | ready {size, sha256} | failed
    GET    [/p/<profile>]/_herald/move?id=<id>&offset=<n>   one piece, base64
    DELETE [/p/<profile>]/_herald/move?id=<id>    delete the copy

The caller must hold THAT agent's own key. The agent is only read: it keeps
running, and nothing in its folder changes. The copy has no credentials in it
(move_out_helper.py), is readable only by this user, and is removed after a day
even if nobody asks. Pieces can be fetched again, so a dropped connection
continues where it stopped.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from urllib.parse import parse_qs

from .local_screen import _caller_owns, argv_of

logger = logging.getLogger('herald.move')
_ROUTE = re.compile(r'^(?:/p/(?P<profile>[a-z][a-z0-9-]{0,39}))?/_herald/move/?$')
_HELPER = Path(__file__).with_name('move_out_helper.py')
_ID = re.compile(r'[a-f0-9]{32}')
PIECE = 2 * 1024 * 1024
KEEP_S = 24 * 3600
PACK_TIMEOUT_S = 30 * 60
_jobs: dict[str, dict] = {}


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is this module's route."""
    return _ROUTE.fullmatch((path or '').split('?', 1)[0]) is not None


async def _invoke(argv: list[str], home: Path, job: dict, timeout: float) -> dict:
    env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    env['HERMES_HOME'] = str(home)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, cwd=str(home))
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(job).encode()), timeout)
        result = json.loads(out.decode().strip().splitlines()[-1])
        return result if isinstance(result, dict) else {'error': 'move_failed'}
    except (OSError, ValueError, IndexError, asyncio.TimeoutError):
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return {'error': 'move_failed'}


def _root() -> Path:
    return Path(os.path.expanduser('~/.herald/move-out'))


def _sweep(now: float | None = None) -> None:
    """Drop copies nobody collected, including ones from before a restart."""
    now = time.time() if now is None else now
    try:
        folders = list(_root().iterdir())
    except OSError:
        return
    for folder in folders:
        try:
            if now - folder.stat().st_mtime > KEEP_S:
                shutil.rmtree(folder, ignore_errors=True)
                _jobs.pop(folder.name, None)
        except OSError:
            continue


async def _pack(job_id: str, argv: list[str], home: Path, profile: str) -> None:
    job = _jobs[job_id]
    result = await _invoke(argv, home, {'op': 'pack', 'profile': profile, 'out': str(job['file'])}, PACK_TIMEOUT_S)
    if result.get('error') or not job['file'].is_file():
        shutil.rmtree(job['file'].parent, ignore_errors=True)
        job.update(state='failed')
        logger.warning('packing an agent failed: %s', result.get('message') or 'no result')
        return
    job.update(state='ready', size=result['size'], sha256=result['sha256'], chats=bool(result.get('chats')))


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str, hermes_home: Path,
                 hermes_python) -> tuple[int, dict]:
    """Answer one request; see the module docstring. Returns ``(status, body)``."""
    found = _ROUTE.fullmatch((path or '').split('?', 1)[0])
    if found is None:
        return 404, {'error': 'not_found'}
    if method not in ('GET', 'POST', 'DELETE'):
        return 405, {'error': 'method_not_allowed'}
    named = found['profile']
    if not await _caller_owns(hermes_url.rstrip('/'), f'/p/{named}' if named else '', headers):
        return 401, {'error': 'agent_key_required'}
    argv = argv_of(hermes_python)
    if not argv:
        return 501, {'error': 'unsupported'}
    home = Path(hermes_home).resolve()
    profile = named or (home.name if home.parent.name == 'profiles' else 'default')
    if home.parent.name == 'profiles':
        home = home.parent.parent
    query = parse_qs((path.split('?', 1) + [''])[1])
    job_id = (query.get('id') or [''])[0]
    _sweep()
    if method == 'POST':
        return _start(argv, home, profile)
    if not job_id:
        if method != 'GET':
            return 422, {'error': 'id_needed'}
        report = await _invoke(argv, home, {'op': 'inspect', 'profile': profile}, 90)
        return (502, {'error': 'move_failed'}) if report.get('error') else (200, report)
    job = _jobs.get(job_id) if _ID.fullmatch(job_id) else None
    if job is None or job['profile'] != profile:
        return 404, {'error': 'copy_gone'}
    if method == 'DELETE':
        if job['state'] == 'packing':
            return 409, {'error': 'packing'}
        shutil.rmtree(job['file'].parent, ignore_errors=True)
        _jobs.pop(job_id, None)
        return 200, {'deleted': True}
    if 'offset' not in query:
        return 200, {k: job[k] for k in ('state', 'size', 'sha256', 'chats') if k in job}
    return await _piece(job, query['offset'][0])


def _start(argv: list[str], home: Path, profile: str) -> tuple[int, dict]:
    # Pressing Move twice must not pack the same agent twice.
    for known, job in _jobs.items():
        if job['profile'] == profile and job['state'] == 'packing':
            return 202, {'id': known, 'state': 'packing'}
    job_id = secrets.token_hex(16)
    folder = _root() / job_id
    folder.mkdir(parents=True, mode=0o700)
    os.chmod(_root(), 0o700)
    _jobs[job_id] = {'state': 'packing', 'profile': profile, 'file': folder / 'agent.tar.gz'}
    task = asyncio.get_running_loop().create_task(_pack(job_id, argv, home, profile))
    _jobs[job_id]['task'] = task
    return 202, {'id': job_id, 'state': 'packing'}


async def _piece(job: dict, raw: str) -> tuple[int, dict]:
    if job['state'] != 'ready':
        return 409, {'error': job['state']}
    if not re.fullmatch(r'\d{1,15}', raw) or int(raw) > job['size']:
        return 422, {'error': 'bad_offset'}
    offset = int(raw)

    def read() -> bytes:
        with job['file'].open('rb') as f:
            f.seek(offset)
            return f.read(PIECE)
    try:
        data = await asyncio.to_thread(read)
    except OSError:
        return 404, {'error': 'copy_gone'}
    return 200, {'offset': offset, 'b64': base64.b64encode(data).decode(), 'eof': offset + len(data) >= job['size']}
