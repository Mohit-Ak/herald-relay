"""Keyed per-profile persona, skill, toolset and deletion door."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
from pathlib import Path

from .local_screen import _caller_owns, argv_of

_ROUTE = re.compile(r'^(?:/p/(?P<profile>[a-z][a-z0-9-]{0,39}))?/_herald/agent-settings(?P<avatar>/avatar)?/?$')
# A phone sends a small square photo (256 px); Hermes itself caps assets at 2 MB.
_AVATAR_MAX = 512 * 1024
_AVATAR_MIME = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}
_HELPER = Path(__file__).with_name('agent_settings_helper.py')
_LOCK = asyncio.Lock()
_NAME = re.compile(r'[A-Za-z0-9_./:-]{1,100}')
# One request may flip a whole group, or everything a search found.
_BULK_MAX = 1000


def route(path: str):
    """The regex match for *path* (query string ignored), or ``None``."""
    return _ROUTE.fullmatch((path or '').split('?', 1)[0])


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
    return route(path) is not None


async def _invoke(argv: list[str], root: Path, job: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    env['HERMES_HOME'] = str(root)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=env, cwd=str(root))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(json.dumps(job).encode()), 120)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.wait()
            raise
        return json.loads(out.decode().strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, asyncio.TimeoutError):
        return {'error': 'failed', 'message': 'The agent did not confirm the change.'}


def _avatar_job(method: str, profile: str, body):
    """The agent's photo in Hermes' own ``assets/avatar.<ext>`` slot."""
    if method == 'GET':
        return {'op': 'avatar_get', 'profile': profile}
    if method == 'DELETE':
        return {'op': 'avatar_put', 'profile': profile, 'mime': None, 'data': None}
    if method != 'PUT':
        return 405, {'error': 'method_not_allowed'}
    if (not isinstance(body, dict) or set(body) != {'mime', 'data'}
            or body['mime'] not in _AVATAR_MIME or not isinstance(body['data'], str)
            or len(body['data']) > _AVATAR_MAX * 4 // 3 + 4):
        return 422, {'error': 'invalid', 'message': 'Use a PNG, JPEG or WebP photo under 512 KB.'}
    try:
        raw = base64.b64decode(body['data'], validate=True)
    except (ValueError, binascii.Error):
        return 422, {'error': 'invalid', 'message': 'The photo could not be read.'}
    magic = {'png': raw[:8] == b'\x89PNG\r\n\x1a\n', 'jpg': raw[:3] == b'\xff\xd8\xff',
             'webp': raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'}
    if not raw or len(raw) > _AVATAR_MAX or not magic[_AVATAR_MIME[body['mime']]]:
        return 422, {'error': 'invalid', 'message': 'Use a PNG, JPEG or WebP photo under 512 KB.'}
    return {'op': 'avatar_put', 'profile': profile, 'mime': body['mime'], 'data': body['data']}


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python) -> tuple[int, dict]:
    """Answer one app request for this door.

    Returns ``(status, json_body)``. The caller must present the API key of
    the profile named in the path; it is checked against local Hermes before
    anything else is read or done.
    """
    match = route(path)
    if match is None:
        return 404, {'error': 'not_found'}
    profile = match.group('profile') or 'default'
    prefix = f'/p/{profile}' if profile != 'default' else ''
    if not await _caller_owns(hermes_url.rstrip('/'), prefix, headers):
        return 401, {'error': 'agent_key_required'}
    argv = argv_of(hermes_python)
    if not argv:
        return 501, {'error': 'unsupported'}
    root = Path(hermes_home).resolve()
    home = root if profile == 'default' else root / 'profiles' / profile
    if (profile != 'default' and (home.is_symlink() or not home.is_dir()
                                  or home.resolve().parent != root / 'profiles')):
        return 404, {'error': 'not_found'}
    if isinstance(body, str):
        try:
            body = json.loads(body) if body else None
        except ValueError:
            body = None
    if match.group('avatar'):
        job = _avatar_job(method, profile, body)
        if isinstance(job, tuple):
            return job
    elif method == 'GET':
        job = {'op': 'get', 'profile': profile}
    elif method in ('PATCH', 'DELETE'):
        if not isinstance(body, dict):
            return 422, {'error': 'invalid'}
        if method == 'DELETE':
            if set(body) != {'confirm', 'acknowledge_unmanaged'} or body['confirm'] != profile or type(body['acknowledge_unmanaged']) is not bool:
                return 422, {'error': 'invalid', 'message': 'Type the profile name to delete it.'}
            job = {'op': 'delete', 'profile': profile,
                   'acknowledge_unmanaged': body['acknowledge_unmanaged']}
        elif (set(body) == {'name', 'soul'} and isinstance(body['name'], str)
              and 1 <= len(body['name'].strip()) <= 40
              and not any(ord(ch) < 32 or ch in '<>' for ch in body['name'])
              and isinstance(body['soul'], str) and len(body['soul'].encode()) <= 65536):
            job = {'op': 'persona', 'profile': profile,
                   'name': body['name'].strip(), 'soul': body['soul']}
        elif set(body) == {'description'}:
            from .local_profiles import valid_description
            if not valid_description(body['description']):
                return 422, {'error': 'invalid', 'message': 'Keep the description to one short line.'}
            job = {'op': 'description', 'profile': profile,
                   'description': ' '.join(body['description'].split())}
        elif (set(body) == {'kind', 'names', 'enabled'} and body['kind'] in ('skill', 'toolset')
              and isinstance(body['names'], list) and 1 <= len(body['names']) <= _BULK_MAX
              and all(isinstance(n, str) and _NAME.fullmatch(n) for n in body['names'])
              and type(body['enabled']) is bool):
            job = {'op': 'bulk', 'profile': profile, 'kind': body['kind'],
                   'names': body['names'], 'enabled': body['enabled']}
        elif (set(body) == {'kind', 'name', 'enabled'} and body['kind'] in ('skill', 'toolset', 'mcp')
              and isinstance(body['name'], str) and _NAME.fullmatch(body['name'])
              and type(body['enabled']) is bool):
            job = {'op': body['kind'], 'profile': profile,
                   'name': body['name'], 'enabled': body['enabled']}
        else:
            return 422, {'error': 'invalid', 'message': 'Check the agent setting.'}
    else:
        return 405, {'error': 'method_not_allowed'}
    if job['op'] in ('get', 'avatar_get'):
        result = await _invoke(argv, root, job)
    else:
        async with _LOCK:
            result = await _invoke(argv, root, job)
    if result.get('error'):
        return {'unsupported': 501, 'invalid': 422, 'unmanaged': 409}.get(result['error'], 502), result
    return 200, result
