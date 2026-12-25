"""Hermes-side work for moving one agent to Herald Cloud. Run with Hermes' interpreter.

``inspect`` reads what the agent consists of; ``pack`` writes one archive. Both
only read the agent: nothing in its folder is created, changed or deleted.
Packing uses Hermes' own profile export, which leaves credential stores out and
redacts secrets in text files, plus a consistent copy of the chats database.
Names of settings are reported, never values.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

CHATS = 'agent/state.db'
# The cloud machine has its own. This one holds computer-only settings, and
# Hermes' export leaves an AI key written straight into it as it is.
_NOT_MOVED = {'config.yaml', '.env', 'auth.json'}
_LOCAL_PROVIDERS = {'ollama', 'lmstudio', 'lm-studio', 'llamacpp', 'llama-cpp', 'llama.cpp', 'vllm', 'mlx', 'local'}
_CHANNEL = re.compile(r'(TELEGRAM|DISCORD|SLACK|WHATSAPP|SIGNAL|MATRIX|EMAIL|TWILIO|TEAMS|LINE|FEISHU|WECHAT)_')
_ENV = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\S.*)?$')
_PARTS = ('SOUL.md', 'memories', 'skills', 'cron', 'scripts', 'plugins', 'sessions', 'knowledge')


def _home(profile: str) -> Path:
    root = Path(os.environ['HERMES_HOME']).resolve()
    if profile == 'default':
        return root
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,39}', profile):
        raise ValueError('unknown agent')
    folder = root / 'profiles' / profile
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('unknown agent')
    return folder


def _config(home: Path) -> dict:
    from hermes_cli.config import read_user_config_raw
    try:
        value = read_user_config_raw(home / 'config.yaml')
    except Exception:  # noqa: BLE001  an unreadable config is reported as empty
        value = {}
    return value if isinstance(value, dict) else {}


def _size(path: Path) -> int:
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for base, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__', '.venv', 'venv')]
        for name in files:
            try:
                st = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            total += st.st_size
    return total


def is_private_address(url: str) -> bool:
    """True when ``url`` only works on this computer or its home network."""
    host = (urlsplit(url if '://' in url else '//' + url).hostname or '').lower()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host == 'localhost' or '.' not in host or host.endswith(('.local', '.lan', '.internal', '.home.arpa'))
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _jobs(home: Path) -> list[dict]:
    try:
        data = json.loads((home / 'cron' / 'jobs.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    rows = data.get('jobs') if isinstance(data, dict) else data
    return [j for j in rows if isinstance(j, dict)] if isinstance(rows, list) else []


def _outside(path, home: Path) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    p = Path(path).expanduser()
    return p.is_absolute() and home not in (p, *p.parents)


def inspect(profile: str) -> dict:
    """What moves, what needs a new sign-in, and what can't move."""
    home = _home(profile)
    config = _config(home)
    model = config.get('model') if isinstance(config.get('model'), dict) else {}
    provider, base = str(model.get('provider') or ''), str(model.get('base_url') or '')
    stays, again = [], []
    if provider.lower() in _LOCAL_PROVIDERS or (base and is_private_address(base)):
        stays.append({'kind': 'local_model', 'name': str(model.get('default') or provider)[:80]})
    servers = config.get('mcp_servers')
    for name, server in (servers.items() if isinstance(servers, dict) else ()):
        server = server if isinstance(server, dict) else {}
        if server.get('enabled') is False:
            continue
        if server.get('command') or is_private_address(str(server.get('url') or '')):
            stays.append({'kind': 'local_tool', 'name': str(name)[:80]})
        else:
            again.append({'kind': 'connection', 'name': str(name)[:80]})
    jobs = _jobs(home)
    for j in jobs:
        if _outside(j.get('workdir'), home) or _outside(j.get('script'), home):
            stays.append({'kind': 'job', 'name': str(j.get('name') or j.get('id'))[:80]})
    names = []
    try:
        for line in (home / '.env').read_text(encoding='utf-8', errors='replace').splitlines():
            m = _ENV.match(line)
            if m and m[2] and m[1].upper() != 'API_SERVER_KEY' and not m[1].upper().startswith('API_SERVER_'):
                names.append(m[1])
    except OSError:
        pass
    channels = sorted({m[1].title() for n in names if (m := _CHANNEL.match(n.upper()))})
    again += [{'kind': 'channel', 'name': c} for c in channels]
    again += [{'kind': 'key', 'name': n} for n in sorted(set(names)) if not _CHANNEL.match(n.upper())][:60]
    sizes = {p: _size(home / p) for p in _PARTS if (home / p).exists()}
    chats = _size(home / 'state.db') + _size(home / 'state.db-wal')
    skills = sum(1 for _ in (home / 'skills').rglob('SKILL.md')) if (home / 'skills').is_dir() else 0
    return {'profile': profile, 'bytes': sum(sizes.values()) + chats, 'chat_bytes': chats, 'skills': skills,
            'jobs': len(jobs), 'jobs_on': sum(1 for j in jobs if j.get('enabled')),
            'chats': _chat_count(home), 'schema': _schema(home / 'state.db'),
            'stays': stays[:100], 'sign_in_again': again[:100]}


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)


def _chat_count(home: Path) -> int:
    try:
        with closing(_open_ro(home / 'state.db')) as db:
            return int(db.execute('select count(*) from sessions').fetchone()[0])
    except (sqlite3.Error, OSError, TypeError):
        return 0


def _schema(path: Path) -> int:
    """Hermes' chats format number; an older Hermes can't open a newer one."""
    try:
        with closing(_open_ro(path)) as db:
            return int(db.execute('select version from schema_version').fetchone()[0])
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return 0


def _copy_chats(source: Path, target: Path, seconds: float = 600) -> bool:
    if not source.is_file():
        return False
    stop = time.monotonic() + seconds

    def tick(*_):
        if time.monotonic() > stop:
            raise TimeoutError
    # closing(), not the connection's own `with`: that only commits, and the
    # newest rows would stay in a -wal file beside the copy.
    with closing(_open_ro(source)) as a, closing(sqlite3.connect(target)) as b:
        a.backup(b, pages=4096, progress=tick, sleep=0.05)
        b.execute('pragma journal_mode=delete')
        ok = b.execute('pragma quick_check').fetchone()[0] == 'ok'
    if not ok:
        raise RuntimeError('chats copy failed its check')
    return True


def pack(profile: str, out: str) -> dict:
    """One .tar.gz: Hermes' credential-free export, plus the chats. Links are left
    out: they point at this computer."""
    import tarfile
    from hermes_cli.profiles import export_profile
    home, target = _home(profile), Path(out)
    os.umask(0o077)
    exported = Path(export_profile(profile, str(target.with_name('export.tar.gz'))))
    chats = target.with_name('state.db')
    try:
        has_chats = _copy_chats(home / 'state.db', chats)
        with tarfile.open(target, 'w:gz', compresslevel=5) as tar:
            with tarfile.open(exported) as source:
                for member in source:
                    parts = Path(member.name).parts[1:]
                    if not parts or parts[0] in _NOT_MOVED or not (member.isfile() or member.isdir()):
                        continue
                    member.name = '/'.join(('agent', *parts))
                    tar.addfile(member, source.extractfile(member) if member.isfile() else None)
            if has_chats:
                tar.add(chats, CHATS)
    finally:
        exported.unlink(missing_ok=True)
        chats.unlink(missing_ok=True)
    digest = hashlib.sha256()
    with target.open('rb') as f:
        while block := f.read(1 << 20):
            digest.update(block)
    return {'size': target.stat().st_size, 'sha256': digest.hexdigest(), 'chats': has_chats}


if __name__ == '__main__':
    try:
        job = json.load(sys.stdin)
        result = inspect(job['profile']) if job['op'] == 'inspect' else pack(job['profile'], job['out'])
        print('\n' + json.dumps(result))
    except ValueError as exc:
        print('\n' + json.dumps({'error': 'unknown_agent', 'message': str(exc)[:200]}))
    except Exception as exc:  # noqa: BLE001  the type only: a message may carry a path
        print('\n' + json.dumps({'error': 'move_failed', 'message': type(exc).__name__}))
