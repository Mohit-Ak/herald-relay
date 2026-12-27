"""Profile-scoped AI sign-in on the customer's machine.

The public browser route is narrowly scoped to this door. A one-use fragment
(ticket) is redeemed for a short-lived, HttpOnly, SameSite cookie; neither the
profile API key nor an OAuth grant appears in a navigable URL. Provider CLI
processes run on this host, never in Herald's backend. All answers are bounded.
"""
from __future__ import annotations

import asyncio
import json
import os
import pty
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .local_screen import _caller_owns, argv_of

_ROUTE = re.compile(r"^(?:/p/(?P<profile>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/ai/(?P<action>status|connect|page(?:/(?:redeem|state|start|code))?)/?$")
TTL = 600
_CODEX_CODE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b")
_CLAUDE_URL = re.compile(r"https://[^\s]+/oauth/authorize\?[^\s]+")
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][A-Z0-9]")
_lock = threading.RLock()
_tickets: dict[str, tuple[float, str, str, str]] = {}
_sessions: dict[str, dict] = {}
_failures: dict[str, float] = {}


def matches(path: str) -> bool:
    return bool(_ROUTE.fullmatch((path or "").split("?", 1)[0]))


def public_page(method: str, path: str) -> bool:
    """Only these paths may bypass the relay's normal agent-key requirement."""
    m = _ROUTE.fullmatch((path or "").split("?", 1)[0])
    return bool(m and m.group("action").startswith("page") and (
        method.upper() == "GET" and m.group("action") in {"page", "page/state"}
        or method.upper() == "POST" and m.group("action") in {"page/redeem", "page/start", "page/code"}))


def _err(status: int, code: str, message: str):
    return status, {"error": code, "message": message}


def _html(status: int, content: str, cookie: str = ""):
    return status, {"__herald_page": content, "__herald_cookie": cookie}


def _home(root: Path, profile: str | None):
    if not profile or profile == "default":
        return root
    home = root / "profiles" / profile
    return home if home.is_dir() and not home.is_symlink() else None


def _env(home: Path):
    # A Bridge service can inherit default-profile provider keys from its
    # launcher. Never pass those into a named profile's Hermes subprocess.
    safe = {'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'TERM', 'TMPDIR',
            'SSL_CERT_FILE', 'SSL_CERT_DIR', 'CURL_CA_BUNDLE',
            'REQUESTS_CA_BUNDLE', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY',
            'https_proxy', 'http_proxy', 'no_proxy'}
    env = {k: v for k, v in os.environ.items() if k in safe or k.startswith('LC_')}
    env['HERMES_HOME'] = str(home)
    env['PATH'] = f"{Path.home() / '.local/bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    return env


def _failure_file(home: Path) -> Path:
    return home / '.herald-ai-auth-error.json'


def _connected_file(home: Path) -> Path:
    return home / '.herald-ai-connected.json'


def _remember_connected(home: Path, provider: str) -> None:
    path = _connected_file(home)
    tmp = home / ('.herald-ai-connected-' + secrets.token_hex(8))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump({'provider': provider, 'at': int(time.time())}, stream)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _last_connected(home: Path) -> str | None:
    try:
        p = _connected_file(home)
        if p.is_symlink() or p.stat().st_size > 128:
            return None
        value = json.loads(p.read_text()).get('provider')
        return value if value in ('openai', 'anthropic') else None
    except (OSError, ValueError, TypeError):
        return None


def _failure_time(home: Path) -> float | None:
    try:
        p = _failure_file(home)
        if p.is_symlink() or p.stat().st_size > 128:
            return None
        value = json.loads(p.read_text()).get('at')
        return float(value) if isinstance(value, (int, float)) else None
    except (OSError, ValueError, TypeError):
        return None


async def _status(home: Path, hermes_python) -> dict:
    """Ask Hermes with its own interpreter, never load credentials in Bridge."""
    env = _env(home)
    argv = [*argv_of(hermes_python), str(Path(__file__).with_name('ai_state_helper.py'))]
    try:
        p = await asyncio.create_subprocess_exec(*argv, env=env,
                                                 stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        output, _ = await asyncio.wait_for(p.communicate(), timeout=18)
        result = json.loads(output)
        if p.returncode or result.get('state') not in ('connected', 'expired', 'missing', 'error'):
            raise ValueError('invalid Hermes state')
    except asyncio.TimeoutError:
        try:
            p.kill()
        except ProcessLookupError:
            pass
        await p.wait()
        result = {'supported': True, 'state': 'error', 'provider': 'other',
                  'plan_label': None, 'expires_at': None}
    except (OSError, ValueError):
        result = {'supported': True, 'state': 'error', 'provider': 'other',
                  'plan_label': None, 'expires_at': None}
    if result['state'] == 'missing' and result['provider'] == _last_connected(home):
        result['state'] = 'expired'
    with _lock:
        failure = _failures.get(str(home)) or _failure_time(home)
    if failure:
        root = home.parent.parent if home.parent.name == 'profiles' else home
        candidates = (home / 'auth.json', root / 'auth.json', home / '.env',
                      Path.home() / '.claude' / '.credentials.json')
        try:
            newest = max((p.stat().st_mtime for p in candidates if p.is_file()), default=0)
        except OSError:
            newest = 0
        if newest > failure + 1 and result['state'] == 'connected':
            with _lock:
                _failures.pop(str(home), None)
                _failure_file(home).unlink(missing_ok=True)
            failure = None
    if failure and result['state'] == 'connected':
        result['state'] = 'expired'
    result['last_auth_error_at'] = failure
    return result


def mark_auth_failure(home: Path, reason: str) -> bool:
    """Called only with a provider-auth failure, not quota/plan limits."""
    if not re.search(r"(?i)(?:\b(?:401|403|invalid_grant|expired.token|unauthorized)\b|authentication.failed|invalid.api.key|api_key_invalid|api key not valid)", reason[:1000]):
        return False
    if not re.search(r"(?i)(?:anthropic|claude|openai|chatgpt|codex|gemini|google|provider|model|api.key|invalid_grant|expired.token)", reason[:1000]):
        return False
    if re.search(r"(?i)(?:quota|rate.limit|usage.limit|credit|insufficient)", reason[:1000]):
        return False
    with _lock:
        at = time.time()
        _failures[str(home)] = at
        p = _failure_file(home)
        tmp = home / ('.herald-ai-auth-error.' + secrets.token_hex(8))
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump({'at': at}, stream)
            os.replace(tmp, p)
        except OSError:
            tmp.unlink(missing_ok=True)
    return True


def observe_run_event(path: str, event: dict, root: Path) -> bool:
    """Both tunnel transports call this on a Hermes terminal run event."""
    if event.get('type') not in ('run.failed', 'run_error', 'error'):
        return False
    data = event.get('data') or {}
    if not isinstance(data, dict):
        return False
    reason = str(data.get('message') or data.get('error') or '')
    match = re.match(r'^/p/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})/', path)
    home = Path(root) / 'profiles' / match.group(1) if match else Path(root)
    return mark_auth_failure(home, reason)


def _page() -> str:
    return '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Connect your AI · Herald Bridge</title>
<style>body{font:16px/1.5 system-ui;background:#101018;color:#f3f3fa;margin:auto;max-width:520px;padding:28px}button,input{font:inherit;padding:12px;border-radius:9px;margin:8px 0}button{background:#7440cc;color:white;border:0;min-height:48px;cursor:pointer}input{width:90%}a{color:#c9abff}.panel{border:1px solid #4a4260;border-radius:14px;padding:16px;margin:16px 0}.hidden{display:none}</style>
<h1>Connect your AI</h1><p>Your sign-in finishes on this computer. Herald Bridge relays this page but does not save provider credentials. For API keys, run <code>hermes model</code> on your computer.</p>
<p id="claude-note" class="hidden">Claude plan usage limits are shared with Claude Code. Hermes' Claude subscription plugin is experimental.</p>
<div id="flow" class="panel hidden"><p id="message">Starting…</p><a id="provider" target="_blank" rel="noopener noreferrer"></a><p id="device" class="hidden">Code: <strong id="device-code"></strong></p><div id="paste" class="hidden"><label for="code">Paste the code Claude shows you</label><input id="code" autocomplete="off"><button id="finish">Finish sign-in</button></div></div>
<p id="notice" role="status"></p>
<script>
const base=location.pathname.replace(/\\/$/,'');const ticket=location.hash.slice(1);history.replaceState(null,'',location.pathname);let csrf='';
async function call(part,body){const r=await fetch(base+'/'+part,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Herald-AI-CSRF':csrf},body:JSON.stringify(body)});return {ok:r.ok,data:await r.json()}}
async function start(provider){document.getElementById('flow').classList.remove('hidden');const r=await call('start',{provider});if(!r.ok)document.getElementById('notice').textContent=r.data.message||'Could not start sign-in';else poll()}
async function poll(){const r=await fetch(base+'/state',{credentials:'same-origin'});if(!r.ok){document.getElementById('notice').textContent='This sign-in expired. Return to Herald and try again.';return}const s=await r.json();document.getElementById('message').textContent=s.message||'';const a=document.getElementById('provider');if(s.url){a.textContent=s.provider==='anthropic'?'Open claude.ai':'Open OpenAI';a.href=s.url;a.classList.remove('hidden')}else a.classList.add('hidden');document.getElementById('device').classList.toggle('hidden',!s.code);document.getElementById('device-code').textContent=s.code||'';document.getElementById('paste').classList.toggle('hidden',s.state!=='need_code');if(s.state==='done'){document.getElementById('notice').textContent='Connected: you can close this page';return}if(s.state==='error'){document.getElementById('notice').textContent=s.message||'Sign-in failed';return}setTimeout(poll,1500)}
document.getElementById('finish').onclick=async()=>{const value=document.getElementById('code').value;document.getElementById('code').value='';const r=await call('code',{code:value});if(!r.ok)document.getElementById('notice').textContent=r.data.message||'That code was refused';else poll()};
(async()=>{if(!ticket){document.getElementById('notice').textContent='This sign-in link has been used. Return to Herald and ask for another.';return}const r=await call('redeem',{ticket});if(!r.ok){document.getElementById('notice').textContent=r.data.message||'This sign-in link expired';return}csrf=r.data.csrf;if(r.data.provider==='anthropic')document.getElementById('claude-note').classList.remove('hidden');start(r.data.provider)})();</script></html>'''


def _clean():
    now = time.monotonic()
    for key, item in list(_tickets.items()):
        if item[0] <= now:
            _tickets.pop(key, None)
    for key, item in list(_sessions.items()):
        if item["until"] <= now:
            proc = item.get("proc")
            if isinstance(proc, int):
                try:
                    os.kill(proc, 9)
                except ProcessLookupError:
                    pass
            elif proc and proc.poll() is None:
                proc.kill()
            _sessions.pop(key, None)


def _session(headers: dict, home: Path, device_token: str):
    cookie = next((v for k, v in headers.items() if k.lower() == "cookie"), "")
    match = re.search(r"(?:^|;\s*)herald_ai=([A-Za-z0-9_-]{32,})", cookie)
    if not match:
        return None
    with _lock:
        _clean()
        s = _sessions.get(match.group(1))
        return s if s and s["home"] == str(home) and s['device'] == device_token else None


def _ensure_claude_code(session: dict, env: dict) -> str:
    """On explicit Claude choice, install Anthropic's official native CLI.

    Unlike Cloud's image, a clean Hermes install need not have Node/npm.
    Download first, cap the bytes, execute only on this machine, and never
    forward installer output (which could contain an auth URL) to the relay.
    """
    binary = shutil.which('claude', path=env['PATH'])
    if binary:
        return binary
    with _lock:
        session.update(state='working', message='Installing Anthropic Claude Code on this computer…')
    url = 'https://claude.ai/install.sh'
    tmp = Path(session['home']) / ('.herald-claude-install-' + secrets.token_hex(8) + '.sh')
    try:
        class _InstallerRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                target = urlsplit(newurl)
                if target.scheme != 'https' or target.hostname not in ('claude.ai', 'downloads.claude.ai'):
                    raise RuntimeError('Claude installer moved to an unexpected address.')
                return super().redirect_request(req, fp, code, msg, headers, newurl)
        opener = urllib.request.build_opener(_InstallerRedirect())
        # Anthropic's CDN may reject urllib's default Python-urllib user-agent
        # even though its documented curl installer endpoint responds 200.
        req = urllib.request.Request(url, headers={'User-Agent': 'curl/8.0'})
        with opener.open(req, timeout=20) as response:
            final = urlsplit(response.geturl())
            if final.scheme != 'https' or final.hostname not in ('claude.ai', 'downloads.claude.ai'):
                raise RuntimeError('Claude installer moved to an unexpected address. Install Claude Code on this computer.')
            script = response.read(1024 * 1024 + 1)
            if len(script) > 1024 * 1024 or len(script) < 100:
                raise RuntimeError('Claude installer could not be verified. Install Claude Code on this computer.')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(script)
        result = subprocess.run(['bash', str(tmp)], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=180)
        binary = shutil.which('claude', path=env['PATH'])
        if result.returncode or not binary:
            raise RuntimeError('Could not install Claude Code. Install it on this computer, then try again.')
        return binary
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('Could not install Claude Code. Install it on this computer, then try again.') from None
    finally:
        tmp.unlink(missing_ok=True)


def _worker(session: dict, provider: str, hermes: list[str], hermes_python):
    """Run the same official CLIs as Cloud, without copying their grants."""
    home = Path(session["home"])
    env = _env(home)
    try:
        if provider == "openai":
            argv = [*hermes, "auth", "add", "openai-codex", "--type", "oauth", "--no-browser", "--label", "herald"]
            pattern = _CODEX_CODE
            proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            source = proc.stdout.fileno()
        else:
            binary = _ensure_claude_code(session, env)
            if time.monotonic() >= session['until']:
                raise RuntimeError('This sign-in expired. Return to Herald and try again.')
            argv = [binary, "auth", "login", "--claudeai"]
            pattern = _CLAUDE_URL
            env.pop("ANTHROPIC_API_KEY", None)
            env.update(BROWSER="/bin/false", TERM="dumb", DISPLAY="")
            proc, source = pty.fork()
            if proc == 0:
                try:
                    os.execvpe(binary, argv, env)
                finally:
                    os._exit(127)
        with _lock:
            session.update(proc=proc, fd=source if provider == 'anthropic' else None)
        # Cloud captures only the CLI's code / authorization URL. No raw
        # output is sent to the browser, the relay, or a log.
        output = ""
        end = time.monotonic() + 75
        match = None
        while time.monotonic() < end:
            import select
            ready, _, _ = select.select([source], [], [], 1)
            if ready:
                try:
                    chunk = os.read(source, 4096).decode(errors="replace")
                except OSError:
                    break
                if not chunk:
                    break
                output = _ANSI.sub('', (output + chunk)[-8192:])
                match = pattern.search(output)
                if match:
                    if provider == 'anthropic':
                        target = urlsplit(match.group(0))
                        if target.scheme != 'https' or target.hostname not in ('claude.ai', 'www.claude.ai') or target.username or target.password:
                            raise RuntimeError("Claude returned an unexpected sign-in URL. Try again on this computer.")
                    with _lock:
                        session.update(state="need_code" if provider == "anthropic" else "waiting",
                                       message="Approve with the provider, then return here." if provider == "anthropic" else "Enter this code on OpenAI's page and approve.",
                                       url=match.group(0) if provider == "anthropic" else "https://auth.openai.com/codex/device",
                                       code="" if provider == "anthropic" else match.group(0))
                    break
        if not match:
            raise RuntimeError("The provider didn't return a sign-in step. Try again.")
        if provider == 'openai':
            try:
                rc = proc.wait(timeout=max(1, session["until"] - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                raise RuntimeError("This sign-in expired. Return to Herald and try again.")
        else:
            rc = -1
            while time.monotonic() < session['until']:
                done, status = os.waitpid(proc, os.WNOHANG)
                if done:
                    rc = os.waitstatus_to_exitcode(status)
                    break
                time.sleep(0.5)
            if rc == -1:
                os.kill(proc, 9)
                raise RuntimeError("This sign-in expired. Return to Herald and try again.")
            os.close(source)
        if rc:
            raise RuntimeError("The provider didn't accept the sign-in. Try again.")
        # Hermes' own CLI writes its credential pool. Claude Code writes its
        # credential store; Hermes' official subscription plugin drives it.
        model = "openai-codex" if provider == "openai" else "claude-subscription-directsdk-experimental"
        if provider == "anthropic":
            check = subprocess.run([*hermes, "plugins", "install", "claude-subscription-directsdk", "--enable"],
                                   env=env, capture_output=True, timeout=120)
            if check.returncode:
                raise RuntimeError("Claude signed in, but Hermes couldn't enable its Claude plugin. Run hermes plugins install claude-subscription-directsdk --enable on this computer.")
        default_model = 'sonnet' if provider == 'anthropic' else 'gpt-5.5'
        try:
            check_model = subprocess.run(
                [*argv_of(hermes_python), str(Path(__file__).with_name('ai_default_model.py')),
                 model], env=env, capture_output=True, timeout=20, text=True)
            proposed = check_model.stdout.strip()
            if check_model.returncode == 0 and re.fullmatch(r'[A-Za-z0-9._/-]{1,100}', proposed):
                default_model = proposed
        except (OSError, subprocess.SubprocessError):
            pass
        for key, value in (("model.provider", model), ("model.default", default_model)):
            done = subprocess.run([*hermes, "config", "set", key, value], env=env, capture_output=True, timeout=30)
            if done.returncode:
                raise RuntimeError("Sign-in worked, but this agent's model could not be set. Run hermes model on this computer.")
        _remember_connected(home, provider)
        with _lock:
            _failures.pop(str(home), None)
            _failure_file(home).unlink(missing_ok=True)
            session.update(state="done", message="Connected: you can close this page", code="", url="")
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        with _lock:
            session.update(state="error", message=str(exc)[:180], code="", url="")


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path, hermes_python, relay_url: str, device_token: str):
    m = _ROUTE.fullmatch((path or "").split("?", 1)[0])
    if not m:
        return _err(404, "not_found", "Not found")
    profile, action = m.group("profile"), m.group("action")
    if action.startswith('page/') and isinstance(body, (str, bytes)):
        if len(body) > 4096:
            return _err(413, 'body_too_large', 'Sign-in request too large')
        try:
            body = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return _err(400, 'invalid_body', 'Invalid sign-in request')
    home = _home(Path(hermes_home), profile)
    if home is None:
        return _err(404, "not_found", "Agent not found")
    method = method.upper()
    if action == "status" or action == "connect":
        if method != ("GET" if action == "status" else "POST"):
            return _err(405, "method_not_allowed", "Wrong method")
        prefix = f"/p/{profile}" if profile else ""
        if not await _caller_owns(hermes_url.rstrip('/'), prefix, headers):
            return _err(401, "agent_key_required", "This agent didn't accept your key")
        if action == "status":
            # Do not run Hermes' credential resolver in the Bridge interpreter.
            return 200, await _status(home, hermes_python)
        if not isinstance(body, dict) or body.get("provider") not in ("anthropic", "openai"):
            return _err(422, "provider_required", "Choose Claude or ChatGPT")
        with _lock:
            _clean()
            if len(_tickets) >= 1000 or len(_sessions) >= 1000:
                return _err(429, "busy", "Too many sign-ins. Try again later")
            nonce = secrets.token_urlsafe(32)
            _tickets[nonce] = (time.monotonic() + TTL, str(home), body["provider"], device_token)
        # The ticket is a URL fragment: browsers NEVER send it to the relay's
        # access log or in a Referrer header. No key is put into this URL.
        root = relay_url.rstrip('/') + '/hermes/d/' + device_token
        return 200, {"url": f"{root}{prefix}/_herald/ai/page#{nonce}", "expires_in": TTL}
    if action == "page" and method == "GET":
        return _html(200, _page())
    if action == "page/redeem" and method == "POST":
        ticket = body.get("ticket") if isinstance(body, dict) else None
        if not isinstance(ticket, str) or len(ticket) > 128:
            return _err(410, "link_expired", "This sign-in link expired. Return to Herald for a new one.")
        with _lock:
            _clean()
            info = _tickets.pop(ticket, None)
            if info is None or info[0] <= time.monotonic() or info[1] != str(home) or info[3] != device_token:
                return _err(410, "link_expired", "This sign-in link expired or was already used.")
            sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
            _sessions[sid] = {"home": str(home), "device": device_token, "provider": info[2], "csrf": csrf,
                              "until": time.monotonic() + TTL, "state": "idle", "message": "",
                              "url": "", "code": "", "proc": None}
        cookie_path = f"/hermes/d/{device_token}{('/p/' + profile) if profile else ''}/_herald/ai/page"
        return 200, {"csrf": csrf, "provider": info[2], "__herald_cookie": f"herald_ai={sid}; HttpOnly; Secure; SameSite=Strict; Path={cookie_path}; Max-Age={TTL}"}
    session = _session(headers, home, device_token)
    if session is None:
        return _err(410, "session_expired", "This sign-in expired. Return to Herald for a new one.")
    if action == "page/state" and method == "GET":
        with _lock:
            return 200, {k: session[k] for k in ("provider", "state", "message", "url", "code")}
    if action in ("page/start", "page/code") and method == "POST":
        csrf = next((v for k, v in headers.items() if k.lower() == "x-herald-ai-csrf"), "")
        if not secrets.compare_digest(csrf, session["csrf"]):
            return _err(403, "csrf", "Sign-in session mismatch")
        if action == "page/start":
            if not isinstance(body, dict) or body.get("provider") != session["provider"]:
                return _err(403, "wrong_provider", "This link is for a different provider")
            with _lock:
                if session["state"] != "idle":
                    return _err(409, "already_started", "This sign-in is already running")
                session.update(state="working", message="Starting provider sign-in…")
            hermes = argv_of(hermes_python)
            # argv_of is Hermes' interpreter, not its executable. Resolve the
            # official CLI entrypoint from the same venv as that interpreter.
            executable = str(Path(hermes[0]).parent / "hermes")
            command = [executable] if Path(executable).is_file() else ["hermes"]
            threading.Thread(target=_worker, args=(session, session["provider"], command, hermes_python), daemon=True).start()
            return 200, {"started": True}
        code = body.get("code") if isinstance(body, dict) else None
        if session["provider"] != "anthropic" or session["state"] != "need_code" or not isinstance(code, str) or not (3 <= len(code) <= 2048):
            return _err(422, "invalid_code", "Paste the newest code Claude showed you")
        with _lock:
            proc = session.get("proc")
            session.update(state="working", message="Checking with Claude…")
        try:
            fd = session.get("fd")
            os.write(fd, code.strip().encode() + b"\r")
        except (OSError, AttributeError):
            return _err(410, "session_expired", "This sign-in expired. Try again")
        return 200, {"sent": True}
    return _err(405, "method_not_allowed", "Wrong method")
