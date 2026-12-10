"""What this Hermes can do for a first-time Herald user. Run with Hermes' interpreter.

Answers, for the HERMES_HOME it is started in:

    has_model_credentials  Hermes' own provider resolver finds one for a turn
                           (None when this Hermes has no such resolver)
    model                  the default model's name, never a key or an endpoint
    multiplex              named profiles are served on the one gateway port
    can_create             this Hermes can provision a profile for the Bridge
    profiles               named profiles on this computer (never "default")
    default_used           the default profile has a conversation or a persona

Read only: it never writes, never starts anything and prints no secret.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


def has_model_credentials() -> bool | None:
    """Would Hermes find an inference provider for a turn right now?

    Asks Hermes' own resolver, the one a chat turn uses: it raises
    ``AuthError(no_provider_configured)`` exactly when Hermes would answer
    "not connected to any AI provider yet". (Hermes' first-run guard
    ``_has_any_provider_configured`` is not used: it says yes on a fresh
    install, whose config template carries ``provider: auto``.) True means a
    provider is chosen, not that its key is valid. None: this Hermes has no
    such resolver, or it failed for another reason.
    """
    try:
        from hermes_cli.auth import AuthError, resolve_provider
    except Exception:  # noqa: BLE001
        return None
    try:
        return bool(resolve_provider("auto"))
    except AuthError:
        return False
    except Exception:  # noqa: BLE001
        return None


def model_name() -> str:
    """The configured default model's name ('' when none). No keys, no URLs."""
    try:
        from hermes_cli.config import load_config
        model = load_config().get('model')
    except Exception:  # noqa: BLE001
        return ''
    if isinstance(model, dict):
        model = model.get('default') or model.get('name') or ''
        if isinstance(model, dict):
            model = model.get('model') or model.get('name') or ''
    return model.strip()[:120] if isinstance(model, str) else ''


def multiplex() -> bool:
    try:
        from hermes_cli.config import load_config
        return bool((load_config().get('gateway') or {}).get('multiplex_profiles', False))
    except Exception:  # noqa: BLE001
        return False


def can_provision() -> bool:
    try:
        from hermes_cli.profile_provision import ProfileCreateRequest, provision_profile  # noqa: F401
        return True
    except (ImportError, AttributeError):
        pass
    # Hermes 0.22 has staged create_profile but not profile_provision.
    try:
        import inspect
        from hermes_cli.profiles import create_profile
        return {'name', 'no_alias', 'no_skills', 'description', 'soul'} <= set(
            inspect.signature(create_profile).parameters)
    except (ImportError, AttributeError, ValueError):
        return False


def named_profiles(root: Path) -> list[str]:
    folder = root / 'profiles'
    try:
        return sorted(p.name for p in folder.iterdir()
                      if p.is_dir() and _NAME.fullmatch(p.name))[:100]
    except OSError:
        return []


def stock_soul(text: str) -> bool:
    """True when SOUL.md holds nothing its owner wrote."""
    norm = text.replace('\r\n', '\n').replace('\r', '\n').lstrip('\ufeff').strip()
    if not re.sub(r'<!--.*?-->', '', norm, flags=re.S).strip():
        return True
    try:
        from hermes_cli.default_soul import DEFAULT_SOUL_MD, is_legacy_template_soul
    except Exception:  # noqa: BLE001  a Hermes that seeds no default identity
        return False
    return norm == DEFAULT_SOUL_MD.strip() or bool(is_legacy_template_soul(text))


def default_used(root: Path) -> bool:
    """Has anyone talked to, or named, the default profile?

    A stock SOUL.md is whatever Hermes seeds by itself (its default identity,
    or an older comment-only scaffold); a persona the owner wrote, or a stored
    conversation, means this is already somebody's agent.
    """
    try:
        soul = (root / 'SOUL.md').read_text(encoding='utf-8', errors='replace')
    except OSError:
        soul = ''
    if not stock_soul(soul):
        return True
    # A readiness probe must not instantiate Hermes' SessionDB: recent
    # versions run migrations / create a database in its constructor, which
    # would make `setup --dry-run` write data. Open only an existing DB, ro.
    db_file = root / 'state.db'
    if db_file.is_file():
        try:
            import sqlite3
            from urllib.parse import quote
            with sqlite3.connect(f'file:{quote(db_file.as_posix(), safe="/")}?mode=ro&immutable=1',
                                 uri=True, timeout=2) as db:
                return bool(db.execute('SELECT 1 FROM sessions LIMIT 1').fetchone())
        except (OSError, sqlite3.Error):
            pass
    try:
        return any((root / 'sessions').iterdir())
    except OSError:
        return False


def state(job: dict) -> dict:
    root = Path(os.environ['HERMES_HOME'])
    named = bool(job.get('named'))
    out = {'has_model_credentials': has_model_credentials(), 'model': model_name()}
    if not named:
        out.update(multiplex=multiplex(), can_create=can_provision(),
                   profiles=named_profiles(root), default_used=default_used(root))
    return out


if __name__ == '__main__':
    try:
        print(json.dumps(state(json.load(sys.stdin))))
    except Exception:  # noqa: BLE001  never forward config exceptions (they can hold secrets)
        print(json.dumps({'error': 'state_failed'}))
