"""Create a named Hermes profile through the paired computer's Bridge.

Only the key for the DEFAULT profile grants this host-wide operation. A guest
paired to one named profile cannot create siblings or receive their keys.
GET is the capability probe; older Bridges pass it to Hermes and answer 404.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

from .local_screen import _caller_owns, argv_of

_ROUTE = re.compile(r'^/_herald/profiles/?$')
_HELPER = Path(__file__).with_name('profile_create_helper.py')
_NAME = re.compile(r'[a-z][a-z0-9-]{0,39}')
_LOCK = asyncio.Lock()


def matches(path: str) -> bool:
    return _ROUTE.fullmatch((path or '').split('?', 1)[0]) is not None


async def _invoke(argv: list[str], home: Path, data: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    env['HERMES_HOME'] = str(home)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, str(_HELPER), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=env, cwd=str(home))
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(data).encode()), 90)
        result = json.loads(out.decode().strip().splitlines()[-1])
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError, IndexError, asyncio.TimeoutError):
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return {'error': 'create_failed', 'message': 'Could not create the agent on this computer.'}


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python) -> tuple[int, dict]:
    if not matches(path):
        return 404, {'error': 'not_found'}
    if method not in ('GET', 'POST'):
        return 405, {'error': 'method_not_allowed'}
    # An unprefixed, default-only route. The machine-wide create must not be
    # offered to holders of a secondary's key, even on the same physical host.
    if not await _caller_owns(hermes_url.rstrip('/'), '', headers):
        return 401, {'error': 'agent_key_required', 'message': 'The main agent key is required.'}
    argv = argv_of(hermes_python)
    if not argv:
        return 501, {'error': 'unsupported'}
    home = Path(hermes_home).resolve()
    if method == 'GET':
        probe = await _invoke(argv, home, {'op': 'probe'})
        return (200, {'supported': True}) if probe.get('supported') is True else (
            501, {'error': 'unsupported'})
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if (not isinstance(body, dict) or set(body) != {'name', 'display_name', 'instructions'}
            or not isinstance(body.get('name'), str)
            or not _NAME.fullmatch(body['name'])
            or not isinstance(body.get('display_name'), str)
            or not 1 <= len(body['display_name'].strip()) <= 40
            or any(ord(ch) < 32 or ch in '<>' for ch in body['display_name'])
            or not isinstance(body.get('instructions'), str)
            or len(body['instructions']) > 600):
        return 422, {'error': 'invalid_profile', 'message': 'Check the name and instructions.'}
    async with _LOCK:
        result = await _invoke(argv, home, body)
    if result.get('error'):
        status = 422 if result['error'] == 'invalid_profile' else 502
        return status, {'error': result['error'], 'message': result.get('message', 'Try again.')}
    if (result.get('name') != body['name'] or
            not isinstance(result.get('key'), str) or len(result['key']) != 64):
        return 502, {'error': 'create_failed', 'message': 'Could not confirm the new agent.'}
    # No generated key or body in logs. Only the paired phone receives it.
    return 200, {'profile': result['name'], 'key': result['key'],
                 'warnings': result.get('warnings', [])}
