"""Create a named Hermes profile through the paired computer's Bridge.

Only the key for the DEFAULT profile grants this host-wide operation. A guest
paired to one named profile cannot create siblings or receive their keys.
GET is the capability probe; older Bridges pass it to Hermes and answer 404.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import re
import socket
from pathlib import Path
from urllib.parse import parse_qs

from .local_screen import _caller_owns, argv_of

_ROUTE = re.compile(r'^/_herald/profiles/?$')
_HELPER = Path(__file__).with_name('profile_create_helper.py')
_NAME = re.compile(r'[a-z][a-z0-9-]{0,39}')
_LOCK = asyncio.Lock()
_GENERIC = {'root', 'user', 'users', 'admin', 'administrator', 'home', 'localhost', 'ubuntu', 'debian',
            'hermes', 'agent', 'server', 'desktop', 'laptop', 'computer', 'macbook', 'raspberrypi'}


def private_words() -> list[str]:
    """This computer's username and name. Hermes writes them into every agent's
    prompt, so Herald's server removes them from what a public agent says."""
    host = socket.gethostname()
    found = {Path.home().name, host, host.split('.')[0]}
    try:
        found.add(getpass.getuser())
    except (OSError, KeyError):
        pass
    return sorted(w.lower() for w in found if len(w) >= 3 and w.lower() not in _GENERIC)


def matches(path: str) -> bool:
    """True when *path* (query string ignored) is one of this module's routes."""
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


_REQUIRED = {'name', 'display_name', 'instructions'}
_OPTIONAL = {'clone_from', 'share_keys', 'skip_bundled', 'description', 'public'}
_MAX_INSTRUCTIONS = 600
# A public agent has no memory, files or skills: this text is all it knows.
_MAX_PUBLIC_INSTRUCTIONS = 8000


def valid_body(body) -> bool:
    """True when *body* is a well-formed create-profile request with no unknown fields."""
    if not isinstance(body, dict) or not _REQUIRED <= set(body) <= _REQUIRED | _OPTIONAL:
        return False
    name, display, instructions = body.get('name'), body.get('display_name'), body.get('instructions')
    if (not isinstance(name, str) or not _NAME.fullmatch(name)
            or not isinstance(display, str) or not 1 <= len(display.strip()) <= 40
            or any(ord(ch) < 32 or ch in '<>' for ch in display)
            or not isinstance(instructions, str)
            or len(instructions) > (_MAX_PUBLIC_INSTRUCTIONS if body.get('public') is True
                                    else _MAX_INSTRUCTIONS)):
        return False
    if 'clone_from' in body:
        source = body['clone_from']
        if source is not None and (not isinstance(source, str) or not _NAME.fullmatch(source)
                                   or source == name):
            return False
    if 'skip_bundled' in body and (type(body['skip_bundled']) is not bool
                                   or (body['skip_bundled'] and body.get('clone_from') is not None)):
        return False
    if 'public' in body and (type(body['public']) is not bool
                             or (body['public'] and body.get('clone_from') is not None)):
        return False
    if 'description' in body and not valid_description(body['description']):
        return False
    return 'share_keys' not in body or type(body['share_keys']) is bool


def valid_description(text) -> bool:
    """One short line: Hermes' profile.yaml ``description``."""
    return (isinstance(text, str) and len(text) <= 200
            and not any(ord(ch) < 32 or ch in '<>' for ch in text))


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python) -> tuple[int, dict]:
    """Probe for, or create, a named Hermes profile.

    Returns ``(status, json_body)``. Only the default profile's API key is
    accepted, because creating a profile affects the whole machine.
    """
    if not matches(path):
        return 404, {'error': 'not_found'}
    if method not in ('GET', 'POST', 'PUT', 'DELETE'):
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
        if probe.get('supported') is not True:
            return 501, {'error': 'unsupported'}
        # Older helpers answer only {'supported': True}: no copy/share choices.
        answer = {'supported': True}
        if probe.get('clone') is True:
            answer['clone'] = True
            answer['profiles'] = [p for p in probe.get('profiles') or []
                                  if isinstance(p, str) and _NAME.fullmatch(p)][:100]
        if probe.get('share_keys') is True:
            answer['share_keys'] = True
        if probe.get('skip_bundled') is True:
            answer['skip_bundled'] = True
        if probe.get('description') is True:
            answer['description'] = True
        if probe.get('public') is True:
            answer['public'] = True
            answer['private'] = private_words()
        return 200, answer
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if method == 'DELETE':
        # In the address: the relay does not carry a DELETE's body.
        name = parse_qs((path.split('?', 1) + [''])[1]).get('name', [])
        body = {'name': name[0]} if len(name) == 1 else None
    if method in ('PUT', 'DELETE'):
        return await _change_public(method, body, argv, home)
    if not valid_body(body):
        return 422, {'error': 'invalid_profile', 'message': 'Check the name and instructions.'}
    # Old phones send only the three fields: same fresh profile, keys shared.
    async with _LOCK:
        result = await _invoke(argv, home, body)
    if result.get('error'):
        status = 422 if result['error'] == 'invalid_profile' else 502
        return status, {'error': result['error'], 'message': result.get('message', 'Try again.')}
    if (result.get('name') != body['name'] or
            not isinstance(result.get('key'), str) or len(result['key']) != 64):
        return 502, {'error': 'create_failed', 'message': 'Could not confirm the new agent.'}
    # No generated key or body in logs. Only the paired phone receives it.
    answer = {'profile': result['name'], 'key': result['key'],
              'warnings': result.get('warnings', [])}
    if 'clone_from' in body or 'share_keys' in body:
        answer['cloned_from'] = result.get('cloned_from')
        answer['shared_keys'] = result.get('shared_keys', True)
    if 'skip_bundled' in body:
        answer['skipped_bundled'] = result.get('skipped_bundled') is True
    if body.get('public') is True:
        if result.get('public') is not True:
            return 502, {'error': 'create_failed', 'message': 'Could not lock the public agent.'}
        answer['public'] = True
    return 200, answer


async def _change_public(method: str, body, argv: list[str], home: Path) -> tuple[int, dict]:
    """Edit or delete a public agent. The helper refuses every other profile."""
    if method == 'PUT':
        ok = valid_body(body) and body.get('public') is True and set(body) == _REQUIRED | {'public'}
    else:
        ok = (isinstance(body, dict) and set(body) == {'name'}
              and isinstance(body['name'], str) and _NAME.fullmatch(body['name']) is not None)
    if not ok:
        return 422, {'error': 'invalid_profile', 'message': 'Check the name and instructions.'}
    op, done = ('update_public', 'updated') if method == 'PUT' else ('delete_public', 'deleted')
    async with _LOCK:
        result = await _invoke(argv, home, {**body, 'op': op})
    if result.get(done) is not True:
        status = 404 if result.get('error') == 'invalid_profile' else 502
        return status, {'error': result.get('error') or 'failed',
                        'message': result.get('message', 'Try again.')}
    return 200, {'profile': body['name'], done: True}
