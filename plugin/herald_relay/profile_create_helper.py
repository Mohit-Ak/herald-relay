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


def supported() -> bool:
    from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile  # noqa: F401
    from hermes_cli.config import load_config
    config = load_config()
    return bool(config.get('gateway', {}).get('multiplex_profiles', False))


def create(data: dict) -> dict:
    if not supported():
        raise ValueError('This Hermes does not serve named agents on one gateway.')
    from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile
    from hermes_cli.profiles import normalize_profile_name, validate_profile_name

    name = normalize_profile_name(data['name'])
    validate_profile_name(name)
    from hermes_constants import get_default_hermes_root
    root = Path(os.environ['HERMES_HOME']).resolve()
    # Hermes treats ANY subdirectory of ~/.hermes as the default root. Refuse
    # before provision: otherwise a caller running with a scratch/named home
    # creates a profile on the real host, then fails the post-create check.
    if get_default_hermes_root().resolve() != root:
        raise ValueError('Bridge must use the default Hermes home.')
    if root.name == name and root.parent.name == 'profiles':
        raise ValueError('Use the default profile to create an agent.')
    # No credential mirroring: the default .env may contain API_SERVER_KEY.
    # A copied key could temporarily serve the new profile as its parent.
    instructions = (data.get('instructions') or '').replace('<!-- herald:identity:start -->', '').replace(
        '<!-- herald:identity:end -->', '').strip()
    result = provision_profile(ProfileCreateRequest(
        name=name, description=instructions,
        soul=f"# {data['display_name'].strip()}\n\n{instructions}\n",
        mirror_credentials=False, alias=False))
    profile_dir = result.path.resolve()
    if profile_dir.parent != root / 'profiles' or profile_dir.is_symlink():
        raise RuntimeError('Profile was created outside the expected home.')
    from hermes_cli.profiles import _seed_model_config
    _seed_model_config(profile_dir)
    key = secrets.token_hex(32)
    env = profile_dir / '.env'
    # The profile's fresh .env contains only comments. Fail closed rather than
    # overwrite an unexpected secret (or follow a symlink) during a race.
    if env.is_symlink():
        raise RuntimeError('Profile credentials cannot be written safely.')
    old = env.read_text(encoding='utf-8')
    if any(line.lstrip().startswith('API_SERVER_KEY=') for line in old.splitlines()):
        raise RuntimeError('Profile credentials already exist.')
    source = root / '.env'
    if source.is_file():
        if source.stat().st_size > 1024 * 1024:
            raise RuntimeError('The default profile credentials are too large to copy safely.')
        # Hermes normally mirrors the default .env for provider/tool keys. Do
        # that WITHOUT ever publishing its API_SERVER_KEY into the new profile;
        # strip messaging channel tokens too, so the agents cannot collide.
        source_text = source.read_text(encoding='utf-8')
        old += '\n' + '\n'.join(line for line in source_text.splitlines()
            if not re.match(r'^\s*(?:export\s+)?API_SERVER_KEY\s*=', line, re.I))
    temp = profile_dir / ('.env.herald-' + secrets.token_hex(8))
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(old.rstrip() + '\n')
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
    return {'name': name, 'key': key, 'warnings': result.warnings}


if __name__ == '__main__':
    try:
        data = json.load(sys.stdin)
        if data.get('op') == 'probe':
            print(json.dumps({'supported': supported()}))
        else:
            print(json.dumps(create(data)))
    except (ValueError, FileExistsError, KeyError) as exc:
        print(json.dumps({'error': 'invalid_profile', 'message': str(exc)[:200]}))
    except Exception:
        print(json.dumps({'error': 'create_failed', 'message': 'Could not create the agent on this computer.'}))
