"""Read-only AI status with the exact Hermes interpreter and selected profile home.

Never print an auth object: Hermes' own status includes an API token. Only these
explicitly chosen, non-secret fields cross the tunnel.
"""
import json
import shutil
import subprocess
import time


def status() -> dict:
    try:
        from hermes_cli.config import load_config
        cfg = load_config()
        model = cfg.get('model') or {}
        model = model.get('provider') if isinstance(model, dict) else ''
    except Exception:
        model = ''
    slug = str(model or '').lower()
    provider = ('openai' if 'codex' in slug else
                'anthropic' if 'claude' in slug or slug == 'anthropic' else
                'gemini' if slug == 'gemini' else 'other')
    state, label, expiry = 'missing', None, None
    if provider == 'openai':
        try:
            from hermes_cli.auth import get_codex_auth_status
            from agent.credential_pool import load_pool
            # get_codex_auth_status is read-only. Its returned dict holds an
            # api_key; NEVER print or serialize the dict itself.
            s = get_codex_auth_status()
            state = 'connected' if s.get('logged_in') else 'missing'
            label = 'Your ChatGPT plan' if state == 'connected' else None
            pool = load_pool('openai-codex')
            entry = pool.peek() if pool else None
            if entry is not None:
                raw_expiry = getattr(entry, 'expires_at_ms', None)
                if isinstance(raw_expiry, (int, float)) and raw_expiry > 0:
                    expiry = int(raw_expiry / 1000)
                else:
                    raw_expiry = getattr(entry, 'expires_at', None)
                    if isinstance(raw_expiry, str) and raw_expiry:
                        from datetime import datetime
                        expiry = int(datetime.fromisoformat(raw_expiry.replace('Z', '+00:00')).timestamp())
                if expiry is not None and expiry <= time.time() and not getattr(entry, 'refresh_token', None):
                    state = 'expired'
            if state == 'missing' and entry is not None:
                state = 'expired'
        except Exception:
            state = 'error'
    elif provider == 'gemini':
        try:
            from agent.secret_scope import load_env_file
            from hermes_cli.config import get_env_path
            env = load_env_file(get_env_path())
            if env.get('GOOGLE_API_KEY') or env.get('GEMINI_API_KEY'):
                state, label = 'connected', 'Gemini API key'
        except Exception:
            state = 'error'
    elif provider == 'anthropic' and 'claude' in slug:
        binary = shutil.which('claude')
        if binary:
            try:
                p = subprocess.run([binary, 'auth', 'status'], capture_output=True,
                                   text=True, timeout=8)
                s = json.loads(p.stdout)
                state = 'connected' if s.get('loggedIn') else 'missing'
                sub = str(s.get('subscriptionType') or '').lower()
                label = f'Claude {sub.title()}' if state == 'connected' and sub in ('pro', 'max') else 'Your Claude plan' if state == 'connected' else None
            except Exception:
                state = 'error'
    else:
        try:
            from hermes_cli.auth import resolve_provider, AuthError
            state = 'connected' if resolve_provider('auto') else 'missing'
            label = 'Your AI' if state == 'connected' else None
        except Exception:
            state = 'missing'
    return {'supported': True, 'state': state, 'provider': provider,
            'plan_label': label, 'expires_at': expiry}


if __name__ == '__main__':
    try:
        print(json.dumps(status()))
    except Exception:
        print(json.dumps({'supported': True, 'state': 'error', 'provider': 'other',
                          'plan_label': None, 'expires_at': None}))
