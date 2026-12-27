"""Gemini Developer API setup, on the agent, using the secure-entry transport."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

from . import secure_entry

KEY_NAME = "GOOGLE_API_KEY"  # First in the official Hermes Google plugin's lookup order.
LABEL = "Gemini API"
_API = "https://generativelanguage.googleapis.com/v1beta/models"
_MODEL = re.compile(r"gemini-(?:helium|\d+(?:\.\d+)?-(?:hydrogen|neon|carbon|helium|flash(?:-lite)?|pro)(?:-preview)?)\Z")
_flows: dict[Path, dict] = {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never forward the key to a redirect destination.


def _google(key: str, suffix: str = "", *, payload: dict | None = None) -> dict:
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(_API + suffix, data=data, headers=headers)
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=8) as response:
        return json.loads(response.read(2_000_000))


def probe(key: str) -> tuple[list[str], str, str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,512}", key):
        return [], "", "invalid_key"
    available: set[str] = set()
    try:
        token = ""
        for _ in range(5):
            params = {"pageSize": 1000, **({"pageToken": token} if token else {})}
            page = _google(key, "?" + urlencode(params))
            for row in page.get("models", ()):
                model = str(row.get("name", "")).removeprefix("models/")
                if _MODEL.fullmatch(model) and "generateContent" in row.get("supportedGenerationMethods", ()):
                    available.add(model)
            token = page.get("nextPageToken")
            if not token:
                break
        if not available:
            return [], "", "no_models"
        # ListModels may show models unavailable to this project. Verify only
        # known production text models, with a one-token generation request.
        verified = []
        failures = set()
        for candidate in ("gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash",
                          "gemini-3.7-flash", "gemini-3.5-flash-lite", "gemini-4-neon", "gemini-4-carbon"):
            if candidate not in available:
                continue
            try:
                _google(key, f"/{candidate}:generateContent", payload={
                    "contents": [{"parts": [{"text": "Reply OK"}]}],
                    "generationConfig": {"maxOutputTokens": 1},
                })
            except urllib.error.HTTPError as exc:
                failures.add(exc.code)
            except (OSError, ValueError):
                failures.add(503)
            else:
                verified.append(candidate)
        if verified:
            return sorted(verified), verified[0], ""
        return [], "", ("quota" if 429 in failures else
                        "unavailable" if any(code >= 500 for code in failures) else "no_models")
    except urllib.error.HTTPError as exc:
        return [], "", ("quota" if exc.code == 429 else
                        "invalid_key" if exc.code in (400, 401, 403) else "unavailable")
    except (OSError, ValueError, TypeError, AttributeError):
        return [], "", "unavailable"


def _configure(home: Path, hermes_python, key: str, model: str) -> bool:
    from .local_ai import _env
    from .local_screen import argv_of

    argv = argv_of(hermes_python)
    if not argv:
        return False
    env = _env(home)
    sibling = Path(argv[0]).with_name("hermes")
    cli = str(sibling) if sibling.is_file() else shutil.which("hermes", path=env["PATH"])
    # Hermes 1.1.1 moved Gemini into the official Google plugin. Use the
    # installed provider if present; otherwise use Hermes' curated installer.
    script = Path(__file__).with_name("gemini_config_helper.py")
    check = subprocess.run([*argv, str(script), "check"], env=env, capture_output=True, timeout=30)
    if check.returncode:
        if not cli:
            return False
        installed = subprocess.run([cli, "plugins", "install", "google", "--yes-deps", "--enable"],
                                   env=env, stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=100)
        if installed.returncode:
            return False
    result = subprocess.run([*argv, str(script)], env=env, capture_output=True, timeout=45,
                            input=json.dumps({"key": key, "model": model}).encode())
    return result.returncode == 0


def _catalog_file(home: Path) -> Path:
    return home / "herald" / "gemini-models.json"


def models(home: Path) -> list[str]:
    try:
        path = _catalog_file(home)
        if path.stat().st_size <= 8192:
            return [m for m in json.loads(path.read_text()) if isinstance(m, str) and _MODEL.fullmatch(m)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _connect(home: Path, hermes_python, req: dict, sk) -> str:
    result = secure_entry.wait_answer(home, req, seen_timeout=secure_entry.TTL_S["api_key"])
    answer = result.get("answer")
    if not answer:
        return "expired"
    if answer.get("declined"):
        return "declined"
    try:
        key = secure_entry.open_answer(sk, req, answer)["secret"].strip()
        available, model, error = probe(key)
        if error:
            return error
        if not _configure(home, hermes_python, key, model):
            return "setup_failed"
        secure_entry._write_private(_catalog_file(home), json.dumps(available).encode())
        # Cloud's existing Connect your AI status also reads this machine-local
        # file. Named profiles must never overwrite a cloud root's status.
        cloud = home.parent / ".herald"
        if home == Path.home() / ".hermes" and (cloud / "plan.json").is_file():
            status = {"mode": "gemini_key", "detail": LABEL, "label": LABEL}
            secure_entry._write_private(cloud / "ai.json", json.dumps(status).encode())
        return ""
    except Exception:
        # Exceptions from provider/credential code can include secrets.
        return "setup_failed"


async def _finish(home: Path, hermes_python, req: dict, sk, flow: dict) -> None:
    error = await asyncio.to_thread(_connect, home, hermes_python, req, sk)
    flow.update(state="error" if error else "connected", error=error)
    flow.pop("request", None)


def start(home: Path, hermes_python) -> dict:
    flow = _flows.get(home)
    if flow and flow["state"] == "working":
        return {**flow}
    req, sk = secure_entry.create_request(home, "api_key", "", KEY_NAME, LABEL, purpose="gemini")
    flow = _flows[home] = {"id": req["id"], "state": "working", "request": req}
    task = asyncio.create_task(_finish(home, hermes_python, req, sk, flow))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {**flow}


_tasks: set[asyncio.Task] = set()


def status(home: Path) -> dict:
    flow = {k: v for k, v in _flows.get(home, {}).items() if k != "request"}
    available = models(home)
    return {"supported": True, "state": "connected" if available else "idle", **flow, "models": available}
