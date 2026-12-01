"""Profile-scoped Herald agent settings, executed with Hermes' Python."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

MARKER = '.herald-created-profile'


def _root() -> Path:
    from hermes_constants import get_default_hermes_root
    root = Path(os.environ['HERMES_HOME']).resolve()
    if root != get_default_hermes_root().resolve():
        raise ValueError('The Bridge must use the default Hermes home.')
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


def run(job: dict) -> dict:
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
            'name': next((line[2:].strip() for line in soul.splitlines() if line.startswith('# ')), profile),
            'soul': soul,
            'created_by_herald': (home / MARKER).is_file() if profile != 'default' else False,
            'can_delete': profile != 'default',
            'skills': [{'name': s['name'], 'enabled': s['name'] not in disabled}
                       for s in skills if isinstance(s.get('name'), str)][:1000],
            'toolsets': [{'name': key, 'label': label, 'enabled': key in enabled_tools}
                         for key, label, _ in toolsets],
        }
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
