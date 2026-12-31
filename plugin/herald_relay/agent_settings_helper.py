"""Profile-scoped Herald agent settings, executed with Hermes' Python."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

MARKER = '.herald-created-profile'
_AVATAR_EXTS = {'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp'}


def _mcp_enabled(entry: dict) -> bool:
    try:
        from tools.mcp_tool_common import mcp_server_enabled
        return bool(mcp_server_enabled(entry))
    except ImportError:  # older Hermes: absent/true = on, a legacy disabled: true = off
        on = entry.get('enabled', True)
        on = on not in (False, 'false', 'False', 'no', 'off', 0)
        return on and entry.get('disabled') not in (True, 'true', 'True', 'yes', 1)


def _write_mcp_enabled(entry: dict, on: bool) -> None:
    try:
        from tools.mcp_tool_common import write_mcp_server_enabled
        write_mcp_server_enabled(entry, on)
    except ImportError:
        entry['enabled'] = bool(on)
        entry.pop('disabled', None)


def _raw_config(for_write: bool = False) -> dict:
    """config.yaml as written (``${VAR}`` refs kept), never env-expanded.

    A Hermes without the raw reader may only be READ for names: writing back
    its expanded config would copy secrets out of .env into config.yaml.
    """
    try:
        from hermes_cli.config import read_user_config_raw
        cfg = read_user_config_raw()
    except ImportError:
        if for_write:
            raise
        from hermes_cli.config import load_config
        cfg = load_config()
    return cfg if isinstance(cfg, dict) else {}


def _mcp_servers(cfg: dict) -> list[dict]:
    servers = cfg.get('mcp_servers')
    if not isinstance(servers, dict):
        return []
    # Names and on/off only: URLs, commands and headers can hold credentials.
    return [{'name': str(name), 'label': str(name), 'enabled': _mcp_enabled(entry),
             'kind': 'remote' if entry.get('url') else 'local'}
            for name, entry in sorted(servers.items()) if isinstance(entry, dict)][:200]


# Toolsets that run commands or drive the machine: the phone marks them so a
# person sees what they are switching on.
_CAUTION_TOOLSETS = {'terminal', 'code_execution', 'computer_use'}
# Not required by Hermes (nothing is), but an agent without them can do very
# little, so the phone asks before turning one off.
_ESSENTIAL_TOOLSETS = {'skills', 'terminal', 'file'}
_DESCRIPTION_MAX = 300
_TOOLS_MAX = 60


def _one_line(text, limit: int = _DESCRIPTION_MAX) -> str:
    flat = ' '.join(str(text or '').split())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + '…'


def _skill_extras() -> tuple[dict, set, set, set]:
    """(usage, bundled, hub, external) from Hermes' own skill records; empty on a Hermes without them."""
    try:
        from tools.skill_usage import (_external_skill_names, _read_bundled_names,
                                       _read_hub_installed_names, load_usage)
        bundled, hub = set(_read_bundled_names()), set(_read_hub_installed_names())
        return load_usage(), bundled, hub, set(_external_skill_names()) - bundled - hub
    except Exception:
        return {}, set(), set(), set()


def _skill_rows(skills: list, disabled: set) -> list[dict]:
    """Each skill with what a person needs to pick it out of a hundred:
    what it does, its group, where it came from and when it was last used."""
    usage, bundled, hub, external = _skill_extras()
    known = bool(bundled or hub or external)
    rows = []
    for s in skills:
        name = s.get('name')
        if not isinstance(name, str):
            continue
        row = {'name': name, 'enabled': name not in disabled,
               'description': _one_line(s.get('description')),
               'category': str(s.get('category') or '')[:80] or None}
        if known:  # Hermes' own vocabulary: hub > bundled > external > agent
            row['source'] = ('installed' if name in hub else 'built-in' if name in bundled
                             else 'external' if name in external else 'user')
        record = usage.get(name) if isinstance(usage, dict) else None
        if isinstance(record, dict):
            stamps = sorted(str(v) for v in (record.get('last_used_at'), record.get('last_viewed_at')) if v)
            if stamps:
                row['last_used'] = stamps[-1][:40]
            try:
                row['uses'] = max(0, int(record.get('use_count') or 0) + int(record.get('view_count') or 0))
            except (TypeError, ValueError):
                pass
        rows.append(row)
    return rows[:1000]


def _toolset_rows(toolsets: list, enabled_tools: set) -> list[dict]:
    """Each toolset with its description, the tools inside it and its default."""
    try:
        from hermes_cli.tools_config import CONFIGURABLE_TOOLSETS, _DEFAULT_OFF_TOOLSETS
        builtin, default_off = {key for key, _, _ in CONFIGURABLE_TOOLSETS}, set(_DEFAULT_OFF_TOOLSETS)
    except ImportError:
        builtin, default_off = None, None
    try:
        from toolsets import resolve_toolset
    except ImportError:
        resolve_toolset = None
    rows = []
    for key, label, description in toolsets:
        row = {'name': key, 'label': label, 'enabled': key in enabled_tools,
               'description': _one_line(description)}
        if resolve_toolset is not None:
            try:
                row['tools'] = sorted({str(t) for t in resolve_toolset(key)})[:_TOOLS_MAX]
            except Exception:
                pass
        if builtin is not None:
            row['source'] = 'built-in' if key in builtin else 'plugin'
            row['default'] = key not in default_off
        if key in _CAUTION_TOOLSETS:
            row['caution'] = True
        if key in _ESSENTIAL_TOOLSETS:
            row['essential'] = True
        rows.append(row)
    return rows


def _avatar_file(home: Path):
    for ext in _AVATAR_EXTS:
        path = home / 'assets' / f'avatar.{ext}'
        if path.is_file() and not path.is_symlink():
            return path, ext
    return None, None


def _profile_meta():
    """Hermes' profile.yaml reader/writer, or None on a Hermes without it."""
    try:
        from hermes_cli.profiles import read_profile_meta, write_profile_meta
    except ImportError:
        return None
    return read_profile_meta, write_profile_meta


def _root() -> Path:
    from hermes_constants import get_default_hermes_root
    root = Path(os.environ['HERMES_HOME']).resolve()
    default = get_default_hermes_root().resolve()
    # A profile with its own gateway has its own Bridge. That Bridge's
    # "default" agent is the profile itself.
    if root != default and root.parent != default / 'profiles':
        raise ValueError('The Bridge must use a Hermes home or one of its profiles.')
    return root


def _home(root: Path, profile: str) -> Path:
    if profile == 'default':
        return root
    from hermes_cli.profiles import validate_profile_name
    validate_profile_name(profile)
    home = root / 'profiles' / profile
    if home.is_symlink() or not home.is_dir() or home.resolve().parent != root / 'profiles':
        raise ValueError('This profile does not exist.')
    return home


def _atomic(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError('The persona file cannot be a link.')
    fd, name = tempfile.mkstemp(prefix='.herald-agent-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _description(home: Path) -> dict:
    """``description`` only when this Hermes can also save it."""
    meta = _profile_meta()
    if meta is None:
        return {}
    text = ' '.join(str(meta[0](home).get('description') or '').split())
    return {'description': text[:200], 'description_supported': True}


def run(job: dict) -> dict:
    """Read or change one profile's settings (persona, description, picture, skills, toolsets, MCP servers) or delete it, with Hermes' own code."""
    root = _root()
    profile = job['profile']
    home = _home(root, profile)
    # Config APIs use HERMES_HOME as the profile context, not an arbitrary
    # config path supplied by the phone. Deletion instead uses the root.
    os.environ['HERMES_HOME'] = str(home)
    from hermes_cli.config import load_config
    from hermes_cli.skills_config import get_disabled_skills
    from hermes_cli.tools_config import (_get_effective_configurable_toolsets,
                                         _get_platform_tools, _save_platform_tools)
    from tools.skills_tool import find_all_skills
    cfg = load_config()
    op = job['op']
    soul_path = home / 'SOUL.md'
    if soul_path.is_symlink():
        raise ValueError('The persona file cannot be a link.')
    if op == 'get':
        soul = soul_path.read_text(encoding='utf-8') if soul_path.is_file() else ''
        if len(soul) > 65536:
            raise ValueError('The persona is too large to edit here.')
        disabled = get_disabled_skills(cfg)
        enabled_tools = _get_platform_tools(cfg, 'api_server')
        skills = find_all_skills(skip_disabled=True)
        toolsets = _get_effective_configurable_toolsets()
        return {
            'supported': True, 'profile': profile,
            'name': next((line[2:].strip() for line in soul.splitlines() if line.startswith('# ')),
                         home.name if home.parent.name == 'profiles' else profile),
            'soul': soul,
            'created_by_herald': (home / MARKER).is_file() if profile != 'default' else False,
            'can_delete': profile != 'default',
            # Additive: an older app reads name/label/enabled and ignores the rest.
            'skills': _skill_rows(skills, disabled),
            'toolsets': _toolset_rows(toolsets, enabled_tools),
            'features': ['details', 'bulk'],
            'mcp_servers': _mcp_servers(_raw_config()),
            'has_avatar': _avatar_file(home)[0] is not None,
            **_description(home),
        }
    if op == 'description':
        meta = _profile_meta()
        if meta is None:
            return {'error': 'unsupported'}
        # User-authored: Hermes' auto-describer must not overwrite it later.
        meta[1](home, description=job['description'], description_auto=False)
        return {'saved': True, 'description': meta[0](home).get('description', '')}
    if op == 'avatar_get':
        path, ext = _avatar_file(home)
        if path is None:
            return {'found': False}
        if path.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('The saved photo is too large.')
        import base64
        return {'found': True, 'mime': _AVATAR_EXTS[ext],
                'data': base64.b64encode(path.read_bytes()).decode()}
    if op == 'avatar_put':
        assets = home / 'assets'
        if assets.is_symlink():
            raise ValueError('The assets folder cannot be a link.')
        # One canonical file, as Hermes' own profiles.set_asset keeps it.
        for ext in _AVATAR_EXTS:
            old = assets / f'avatar.{ext}'
            if old.is_file() or old.is_symlink():
                old.unlink()
        if job.get('data') is None:
            return {'saved': True, 'has_avatar': False}
        import base64
        ext = {v: k for k, v in _AVATAR_EXTS.items()}[job['mime']]
        assets.mkdir(mode=0o700, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.herald-avatar-', dir=assets)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(base64.b64decode(job['data'], validate=True))
                out.flush()
                os.fsync(out.fileno())
            os.chmod(name, 0o600)
            os.replace(name, assets / f'avatar.{ext}')
        finally:
            Path(name).unlink(missing_ok=True)
        return {'saved': True, 'has_avatar': True}
    if op == 'persona':
        name, soul = job['name'], job['soul']
        # Keep the rest of the persona intact; the first heading is the visible name.
        lines = soul.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.startswith('# '):
                lines[i] = '# ' + name + '\n'
                break
        else:
            lines.insert(0, '# ' + name + '\n\n')
        _atomic(soul_path, ''.join(lines))
        return {'saved': True}
    if op in ('skill', 'toolset'):
        name, enabled = job['name'], job['enabled']
        if op == 'skill':
            names = {s['name'] for s in find_all_skills(skip_disabled=True)}
            if name not in names:
                raise ValueError('This skill is not installed.')
            from hermes_cli.skills_config import save_disabled_skills
            disabled = get_disabled_skills(cfg)
            (disabled.discard if enabled else disabled.add)(name)
            save_disabled_skills(cfg, disabled)
        else:
            names = {key for key, _, _ in _get_effective_configurable_toolsets()}
            if name not in names:
                raise ValueError('This toolset is not available.')
            tools = set(_get_platform_tools(cfg, 'api_server')) & names
            (tools.add if enabled else tools.discard)(name)
            _save_platform_tools(cfg, 'api_server', tools)
        return {'saved': True}
    if op == 'bulk':
        # Many switches in one Hermes start (one start costs about a second).
        # All or nothing: an unknown name changes nothing.
        kind, wanted, enabled = job['kind'], list(dict.fromkeys(job['names'])), job['enabled']
        if kind == 'skill':
            names = {s['name'] for s in find_all_skills(skip_disabled=True)}
            if not set(wanted) <= names:
                raise ValueError('One of these skills is not installed.')
            from hermes_cli.skills_config import save_disabled_skills
            disabled = get_disabled_skills(cfg)
            disabled = disabled - set(wanted) if enabled else disabled | set(wanted)
            save_disabled_skills(cfg, disabled)
        else:
            names = {key for key, _, _ in _get_effective_configurable_toolsets()}
            if not set(wanted) <= names:
                raise ValueError('One of these toolsets is not available.')
            tools = set(_get_platform_tools(cfg, 'api_server')) & names
            tools = tools | set(wanted) if enabled else tools - set(wanted)
            _save_platform_tools(cfg, 'api_server', tools)
        return {'saved': True, 'count': len(wanted)}
    if op == 'mcp':
        from hermes_cli.config import save_config
        raw = _raw_config(for_write=True)
        servers = raw.get('mcp_servers')
        if not isinstance(servers, dict) or not isinstance(servers.get(job['name']), dict):
            raise ValueError('This MCP server is not set up for this agent.')
        _write_mcp_enabled(servers[job['name']], job['enabled'])
        save_config(raw)
        if _mcp_enabled(_raw_config().get('mcp_servers', {}).get(job['name'], {})) != job['enabled']:
            return {'error': 'failed', 'message': 'Hermes did not keep this change (the setting may be locked).'}
        return {'saved': True}
    if op == 'delete':
        if profile == 'default':
            raise ValueError('The default profile cannot be deleted.')
        if not (home / MARKER).is_file() and not job.get('acknowledge_unmanaged'):
            return {'error': 'unmanaged', 'message': 'This agent was not created in Herald Bridge.'}
        os.environ['HERMES_HOME'] = str(root)
        from hermes_cli.profiles import delete_profile
        delete_profile(profile, yes=True)
        return {'deleted': True}
    raise ValueError('Unknown operation.')


if __name__ == '__main__':
    try:
        print(json.dumps(run(json.load(sys.stdin))))
    except (ValueError, KeyError) as exc:
        print(json.dumps({'error': 'invalid', 'message': str(exc)[:160]}))
    except ImportError:
        print(json.dumps({'error': 'unsupported'}))
    except Exception:
        print(json.dumps({'error': 'failed', 'message': 'Hermes could not save this agent setting.'}))
