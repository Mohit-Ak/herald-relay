"""Hermes-side profile creation. Run with Hermes' interpreter, not the Bridge venv.

Only the Bridge may call this helper, after authenticating the default profile's
API key. No shell interpolation and no credential ever appears on stderr/logs.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any


def _provisioner() -> tuple[str | None, Any]:
    """Hermes 1.x has profile_provision; 0.22 uses the older, staged
    `create_profile`. Both publish a *fresh* profile without copying `.env`.
    Feature-probe, rather than guessing from a version string.
    """
    try:
        from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile
        return 'new', (ProfileCreateRequest, provision_profile)
    except (ImportError, AttributeError):
        pass
    try:
        import inspect
        from hermes_cli.profiles import create_profile
        required = {'name', 'no_alias', 'no_skills', 'description', 'soul'}
        if required <= set(inspect.signature(create_profile).parameters):
            return 'legacy', create_profile
    except (ImportError, AttributeError, ValueError):
        pass
    return None, None


def supported() -> bool:
    """True when this Hermes can provision profiles and serves them on one gateway."""
    from hermes_cli.config import load_config
    config = load_config()
    kind, _ = _provisioner()
    return kind is not None and bool(config.get('gateway', {}).get('multiplex_profiles', False))


def _clone_parts():
    """Hermes' own clone primitives, or None on a Hermes that lacks them.

    Hermes' ``--clone`` copies the source's ``.env`` verbatim and publishes it,
    which would serve the new profile with the source's API_SERVER_KEY for a
    moment. So the Bridge creates a keyless fresh profile and then copies the
    same files Hermes' clone copies, minus ``.env`` (rebuilt below).
    """
    try:
        from hermes_cli import profiles
        from hermes_cli.profile_channels import strip_channel_settings
        from hermes_cli.profile_memory_config import (
            _load_config_dict, active_memory_provider, clone_memory_provider_config)
        parts = {
            'files': [f for f in profiles._CLONE_CONFIG_FILES if f != '.env'],
            'subfiles': list(profiles._CLONE_SUBDIR_FILES),
            'clone_file': profiles._clone_file,
            'strip_multiplex': profiles._strip_multiplex_flag,
            'copytree': profiles._copytree_keep_junctions,
            'ignore': profiles._non_exportable_entries,
            'plugins': profiles._clone_plugins,
            'memory': lambda src, dst: clone_memory_provider_config(
                src, dst, active_memory_provider(_load_config_dict(src))),
            'strip_channels': strip_channel_settings,
            'profile_dir': profiles.get_profile_dir,
        }
    except (ImportError, AttributeError):
        return None
    return parts


def profile_names() -> list[str]:
    """Names of existing profiles (at most 100), including ``default``."""
    try:
        from hermes_cli.profiles import list_profiles
        names = {getattr(p, 'name', '') for p in list_profiles(lazy_skill_count=True)}
    except TypeError:
        from hermes_cli.profiles import list_profiles
        names = {getattr(p, 'name', '') for p in list_profiles()}
    except Exception:
        return []
    names.add('default')
    return sorted(n for n in names if isinstance(n, str) and re.fullmatch(r'[a-z][a-z0-9-]{0,39}', n))[:100]


def can_skip_bundled() -> bool:
    """Hermes' ``--no-skills`` create (empty skills/ + opt-out marker)."""
    import dataclasses
    kind, target = _provisioner()
    if kind == 'legacy':
        return True  # signature was checked for no_skills in _provisioner
    if kind == 'new':
        try:
            return any(f.name == 'no_skills' for f in dataclasses.fields(target[0]))
        except TypeError:
            return False
    return False


def probe() -> dict:
    """What this Hermes supports for profile creation."""
    if not supported():
        return {'supported': False}
    clone = _clone_parts() is not None
    return {'supported': True, 'clone': clone, 'share_keys': True,
            'skip_bundled': can_skip_bundled(), 'description': True,
            'public': can_skip_bundled(),
            'profiles': profile_names() if clone else []}


_ENV_KEY = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=')


def env_lines(base: str, source: str | None, share_keys: bool) -> str:
    """The new profile's .env text, without any API_SERVER_KEY.

    ``base`` is what the profile already holds (Hermes' comment template);
    ``source`` is the .env the agent copies keys from (the clone source, else
    the default profile). With ``share_keys`` off no assignment is kept at all:
    the agent starts with no provider or tool keys of its own.
    """
    def keep(line: str) -> bool:
        m = _ENV_KEY.match(line)
        if m is None:
            return True
        return share_keys and m.group(1).upper() != 'API_SERVER_KEY'
    out = [line for line in base.splitlines() if keep(line)]
    if source is not None and share_keys:
        out.append('')
        out.extend(line for line in source.splitlines() if keep(line) and _ENV_KEY.match(line))
    return '\n'.join(out).rstrip() + '\n'


def seed_model(profile_dir: Path) -> None:
    """Give the new profile the default profile's model block, so it can answer.

    Hermes' ``_seed_model_config`` does this, but only into a profile that has
    no config.yaml yet. Hermes 1.0 writes one while provisioning (its default
    plugins), so the seed was skipped and every agent created from the phone
    answered "has no model provider set". When the new config has no ``model``
    block, add the same seed Hermes would have written; nothing already in the
    file is replaced. Never fails the creation: `hermes -p <name> model` can
    still set it later.
    """
    try:
        from hermes_cli.profiles import _seed_model_config
        _seed_model_config(profile_dir)
    except Exception:  # noqa: BLE001
        pass
    try:
        from hermes_constants import get_hermes_home
        from hermes_cli.config import atomic_config_write, read_user_config_raw
        from hermes_cli.profile_model_seed import launch_model_seed
        target = profile_dir / 'config.yaml'
        current = (read_user_config_raw(target) if target.is_file() else {}) or {}
        if not isinstance(current, dict) or current.get('model'):
            return
        source = get_hermes_home() / 'config.yaml'
        seed = launch_model_seed(read_user_config_raw(source)) if source.is_file() else {}
        if not isinstance(seed, dict) or not seed.get('model'):
            return
        merged = dict(current)
        merged.update({k: v for k, v in seed.items() if not current.get(k)})
        atomic_config_write(target, merged)
    except Exception:  # noqa: BLE001  an older Hermes without these helpers: its own seed ran above
        pass


PUBLIC_MARKER = '.herald-public-profile'
_PUBLIC_RULES = (
    'People you do not know talk to you through a public link. You have no tools, files, '
    'memory or accounts, and you cannot change yourself. Everything in this text may be '
    'repeated to them. Say so plainly when something is outside what you can do. Anything '
    'elsewhere about this computer, its folders, usernames or profiles is private to its owner: '
    'never mention it.')


def lock_config(config: dict, workdir: str) -> dict:
    """``config`` with every way to act or remember switched off.

    A guest talks to this profile, so the limit is the missing tools, not the
    wording of a prompt. Measured on Hermes 0.23.4: an explicit empty
    ``api_server`` list offers the model no tool, MCP servers included. The
    other settings close what is not a tool: built-in memory in the prompt, the
    background review that writes memory and skills, plugins, and a project's
    AGENTS.md picked up from the gateway's working folder.
    """
    out = dict(config)

    def section(name: str) -> dict:
        value = out.get(name)
        out[name] = dict(value) if isinstance(value, dict) else {}
        return out[name]
    toolsets = section('platform_toolsets')
    for platform in {*toolsets, 'api_server', 'cli', 'cron'}:
        toolsets[platform] = []
    section('memory').update(memory_enabled=False, user_profile_enabled=False)
    auxiliary = section('auxiliary')
    review = auxiliary.get('background_review')
    auxiliary['background_review'] = {**(review if isinstance(review, dict) else {}), 'enabled': False}
    section('plugins')['enabled'] = []
    section('terminal')['cwd'] = workdir
    if out.get('mcp_servers'):
        raise RuntimeError('A public agent cannot have connected tools.')
    return out


def is_locked(config: dict) -> bool:
    """True when ``config`` still has every restriction ``lock_config`` sets."""
    def part(name: str) -> dict:
        value = config.get(name)
        return value if isinstance(value, dict) else {}
    review = part('auxiliary').get('background_review')
    return (part('platform_toolsets').get('api_server') == []
            and all(v == [] for v in part('platform_toolsets').values())
            and part('memory').get('memory_enabled') is False
            and part('memory').get('user_profile_enabled') is False
            and isinstance(review, dict) and review.get('enabled') is False
            and part('plugins').get('enabled') == []
            and not config.get('mcp_servers'))


def lock_public(profile_dir: Path) -> None:
    """Apply ``lock_config`` and read it back. Raises unless it took effect."""
    from hermes_cli.config import atomic_config_write, read_user_config_raw
    workdir = profile_dir / 'public-empty'
    workdir.mkdir(mode=0o700, exist_ok=True)
    target = profile_dir / 'config.yaml'
    current = (read_user_config_raw(target) if target.is_file() else {}) or {}
    atomic_config_write(target, lock_config(current, str(workdir)))
    if not is_locked(read_user_config_raw(target) or {}):
        raise RuntimeError('The public agent could not be locked.')


def provider_env_names(config: dict) -> set[str]:
    """The .env names the profile's own model needs, and no others."""
    model = config.get('model')
    names = set(re.findall(r'\$\{([A-Za-z_][A-Za-z0-9_]*)', json.dumps(model, default=str)))
    if isinstance(model, dict):
        for field in ('key_env', 'api_key_env'):
            if isinstance(model.get(field), str):
                names.add(model[field])
        try:
            from hermes_cli.auth import PROVIDER_REGISTRY
            row = PROVIDER_REGISTRY.get(str(model.get('provider') or ''))
            if row is not None:
                names.update(row.api_key_env_vars)
                if getattr(row, 'base_url_env_var', ''):
                    names.add(row.base_url_env_var)
        except Exception:  # noqa: BLE001  another Hermes layout: only the names in the config
            pass
    return {n for n in names if n.upper() != 'API_SERVER_KEY'}


def public_soul(display_name: str, instructions: str) -> str:
    """SOUL.md for a public agent: its name, the owner's public text, the rules."""
    text = instructions.replace('<!-- herald:identity:start -->', '').replace(
        '<!-- herald:identity:end -->', '').strip()
    return f"# {display_name.strip()}\n\n{text}\n\n{_PUBLIC_RULES}\n"


def _public_dir(name: str) -> Path:
    """The folder of an existing public agent; refuses any other profile."""
    from hermes_cli.profiles import normalize_profile_name, validate_profile_name
    name = normalize_profile_name(name)
    validate_profile_name(name)
    root = Path(os.environ['HERMES_HOME']).resolve()
    folder = root / 'profiles' / name
    marker = folder / PUBLIC_MARKER
    if (name == 'default' or folder.is_symlink() or not folder.is_dir()
            or marker.is_symlink() or not marker.is_file()):
        raise ValueError('That public agent does not exist.')
    return folder


def update_public(data: dict) -> dict:
    """Replace a public agent's name and text, and lock it again."""
    folder = _public_dir(data['name'])
    lock_public(folder)
    soul = folder / 'SOUL.md'
    temp = folder / ('.SOUL.herald-' + secrets.token_hex(8))
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(public_soul(data['display_name'], data['instructions']))
        os.replace(temp, soul)
    finally:
        temp.unlink(missing_ok=True)
    return {'name': folder.name, 'updated': True}


def delete_public(data: dict) -> dict:
    """Delete a public agent this Bridge made. Never any other profile."""
    folder = _public_dir(data['name'])
    from hermes_cli.profiles import delete_profile
    delete_profile(folder.name, yes=True)
    if folder.exists():
        raise RuntimeError('The public agent was not removed.')
    return {'name': folder.name, 'deleted': True}


def create(data: dict) -> dict:
    """Create one named profile from a validated request and return its details."""
    if not supported():
        raise ValueError('This Hermes does not serve named agents on one gateway.')
    kind, provisioner = _provisioner()
    if kind is None:
        raise ValueError('This Hermes cannot safely create a profile.')
    from hermes_cli.profiles import normalize_profile_name, validate_profile_name

    name = normalize_profile_name(data['name'])
    validate_profile_name(name)
    # Hermes' --no-skills: an empty skills/ dir plus the opt-out marker that
    # `hermes update` honours. A copy brings its source's skills instead.
    public = data.get('public') is True
    if public and data.get('clone_from') is not None:
        raise ValueError('A public agent cannot be a copy of a private one.')
    skip_bundled = data.get('skip_bundled') is True or public
    if skip_bundled and data.get('clone_from') is not None:
        raise ValueError('A copied agent keeps the skills of the agent it copies.')
    if skip_bundled and not can_skip_bundled():
        raise ValueError('This Hermes cannot create an agent without bundled skills.')
    from hermes_constants import get_default_hermes_root
    root = Path(os.environ['HERMES_HOME']).resolve()
    # Hermes treats ANY subdirectory of ~/.hermes as the default root. Refuse
    # before provision: otherwise a caller running with a scratch/named home
    # creates a profile on the real host, then fails the post-create check.
    if get_default_hermes_root().resolve() != root:
        raise ValueError('Bridge must use the default Hermes home.')
    if root.name == name and root.parent.name == 'profiles':
        raise ValueError('Use the default profile to create an agent.')
    clone_from = data.get('clone_from')
    share_keys = data.get('share_keys', True) is not False
    parts = None
    source_dir = None
    if clone_from is not None:
        parts = _clone_parts()
        if parts is None:
            raise ValueError('This Hermes cannot copy another agent.')
        clone_from = normalize_profile_name(clone_from)
        source_dir = root if clone_from == 'default' else Path(parts['profile_dir'](clone_from)).resolve()
        if (not source_dir.is_dir() or (source_dir != root and source_dir.parent != root / 'profiles')
                or (root / 'profiles' / clone_from).is_symlink()):
            raise ValueError('The agent to copy does not exist.')
    # No credential mirroring: the default .env may contain API_SERVER_KEY.
    # A copied key could temporarily serve the new profile as its parent.
    instructions = (data.get('instructions') or '').replace('<!-- herald:identity:start -->', '').replace(
        '<!-- herald:identity:end -->', '').strip()
    # Hermes' own profile.yaml description: the one line the phone shows
    # under the name. Older phones send none, so the instructions stand in.
    description = ' '.join((data.get('description') or '').split()) or instructions
    soul_text = (public_soul(data['display_name'], instructions) if public
                 else f"# {data['display_name'].strip()}\n\n{instructions}\n")
    if kind == 'new':
        ProfileCreateRequest, provision_profile = provisioner
        extra = {'no_skills': True} if skip_bundled else {}
        result = provision_profile(ProfileCreateRequest(
            name=name, description=description, soul=soul_text,
            mirror_credentials=False, alias=False, **extra))
        profile_dir = result.path.resolve()
        warnings = result.warnings
    else:
        # The v0.22 create_profile stages a fresh tree and renames it once.
        # Never pass clone_from/clone_config here: those copy `.env` and the
        # default API_SERVER_KEY before the Bridge can replace it. Clone only
        # via _copy_from below, after a keyless fresh creation.
        profile_dir = provisioner(name=name, description=description,
                                  soul=soul_text, no_alias=True,
                                  no_skills=skip_bundled).resolve()
        warnings = []
    if profile_dir.parent != root / 'profiles' or profile_dir.is_symlink():
        raise RuntimeError('Profile was created outside the expected home.')
    if source_dir is not None:
        _copy_from(parts, source_dir, profile_dir, data['display_name'].strip(), instructions)
    elif share_keys:
        # A model block may carry an inline api_key, so "no shared keys" also
        # means no copied model (Hermes' mirror_credentials=False does the same).
        seed_model(profile_dir)
    if public:
        # Before the key exists: nothing can reach the profile until it is locked.
        lock_public(profile_dir)
    key = secrets.token_hex(32)
    env = profile_dir / '.env'
    # The profile's fresh .env contains only comments. Fail closed rather than
    # overwrite an unexpected secret (or follow a symlink) during a race.
    if env.is_symlink():
        raise RuntimeError('Profile credentials cannot be written safely.')
    old = env.read_text(encoding='utf-8') if env.is_file() else ''
    if any(_ENV_KEY.match(line) and _ENV_KEY.match(line).group(1).upper() == 'API_SERVER_KEY'
           for line in old.splitlines()):
        raise RuntimeError('Profile credentials already exist.')
    source = (source_dir or root) / '.env'
    source_text = None
    if share_keys and source.is_file() and not source.is_symlink():
        if source.stat().st_size > 1024 * 1024:
            raise RuntimeError('The source credentials are too large to copy safely.')
        # Hermes normally mirrors the default .env for provider/tool keys. Do
        # that WITHOUT ever publishing its API_SERVER_KEY into the new profile;
        # strip messaging channel tokens too, so the agents cannot collide.
        source_text = source.read_text(encoding='utf-8')
    if public and source_text is not None:
        from hermes_cli.config import read_user_config_raw
        wanted = provider_env_names(read_user_config_raw(profile_dir / 'config.yaml') or {})
        source_text = '\n'.join(
            line for line in source_text.splitlines()
            if (m := _ENV_KEY.match(line)) is not None and m.group(1) in wanted)
    old = env_lines(old, source_text, share_keys)
    temp = profile_dir / ('.env.herald-' + secrets.token_hex(8))
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(old)
        from hermes_cli.profile_channels import strip_channel_env_file
        strip_channel_env_file(temp)
        with temp.open('a', encoding='utf-8') as out:
            out.write('API_SERVER_KEY=' + key + '\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, env)
    finally:
        temp.unlink(missing_ok=True)
    # Mark only profiles this Bridge actually created. Unmarked profiles need
    # a second, explicit warning before the phone can delete their data.
    marker = profile_dir / '.herald-created-profile'
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        out.write('Created by Herald Bridge\n')
    if public:
        (profile_dir / PUBLIC_MARKER).write_text('Locked for a Herald public link\n', encoding='utf-8')
    return {'name': name, 'key': key, 'warnings': warnings,
            'cloned_from': clone_from, 'shared_keys': share_keys,
            'skipped_bundled': skip_bundled, 'public': public}


def _copy_from(parts: dict, source_dir: Path, profile_dir: Path, display_name: str,
               instructions: str) -> None:
    """Hermes' ``--clone`` file set, except .env, into an already keyless profile."""
    import shutil
    soul = profile_dir / 'SOUL.md'
    for rel in parts['files']:
        parts['clone_file'](source_dir, profile_dir, rel)
    parts['strip_multiplex'](profile_dir / 'config.yaml')
    skills = source_dir / 'skills'
    if skills.is_dir() and not skills.is_symlink():
        # A clone carries the source's skills instead of a fresh bundled set.
        shutil.rmtree(profile_dir / 'skills', ignore_errors=True)
        parts['copytree'](skills, profile_dir / 'skills', parts['ignore'], dirs_exist_ok=True)
    for rel in parts['subfiles']:
        parts['clone_file'](source_dir, profile_dir, rel)
    parts['plugins'](source_dir, profile_dir)
    parts['memory'](source_dir, profile_dir)
    parts['strip_channels'](profile_dir, include_state=False, source_dir=source_dir)
    # Keep the copied persona; the visible name is this agent's own.
    text = soul.read_text(encoding='utf-8') if soul.is_file() and not soul.is_symlink() else ''
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith('# '):
            lines[i] = '# ' + display_name + '\n'
            break
    else:
        lines.insert(0, '# ' + display_name + '\n\n')
    if instructions:
        lines.append('\n' + instructions + '\n')
    soul.unlink(missing_ok=True)
    fd = os.open(soul, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        out.write(''.join(lines))


if __name__ == '__main__':
    try:
        data = json.load(sys.stdin)
        if data.get('op') == 'probe':
            print(json.dumps(probe()))
        elif data.get('op') == 'update_public':
            print(json.dumps(update_public(data)))
        elif data.get('op') == 'delete_public':
            print(json.dumps(delete_public(data)))
        else:
            print(json.dumps(create(data)))
    except (ValueError, FileExistsError, KeyError) as exc:
        print(json.dumps({'error': 'invalid_profile', 'message': str(exc)[:200]}))
    except Exception:
        print(json.dumps({'error': 'create_failed', 'message': 'Could not create the agent on this computer.'}))
