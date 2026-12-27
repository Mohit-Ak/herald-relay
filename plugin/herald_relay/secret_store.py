#!/usr/bin/env python3
"""Put ONE login into this Hermes profile's vault, or take one out (herald#398).

    echo '{"op":"add","origin":..,"identifier":..,"password":..,"label":..}' | python3 secret_store.py
    echo '{"op":"remove","handle":"vault_…"}'                                | python3 secret_store.py

Run with HERMES' OWN interpreter and HERMES_HOME set (like passwords_import.py):
it uses Hermes' vault store, so browser_vault fills the login, bound to its
origin. The secret arrives on stdin only (never argv, never env, never a file)
and the one JSON line printed carries the handle, never the password.

An earlier login for the same site and username is replaced, so the newest
password wins and the agent sees one handle.
"""
from __future__ import annotations

import json
import sys


def _id_type(identifier: str) -> str:
    if "@" in identifier:
        return "email"
    return "phone" if identifier.lstrip("+").isdigit() else "username"


def _save_env(job: dict) -> dict:
    """Save one API key with Hermes' own .env writer, then read it back."""
    name, value = str(job.get("name") or ""), str(job.get("value") or "").strip()
    file = str(job.get("file") or "")
    job.clear()
    if not value or any(c.isspace() or not c.isprintable() for c in value):
        return {"error": "not_a_key"}
    from pathlib import Path

    from agent.secret_scope import load_env_file  # Hermes
    from hermes_cli import config  # Hermes
    path = Path(file) if file else None
    if path is None:
        config.save_env_value_secure(name, value)
    else:
        new = not path.exists()
        config.save_env_value(name, value, env_path=path)
        if new:
            path.chmod(0o600)
    ok = load_env_file(path or config.get_env_path()).get(name) == value
    return {"saved": True, "name": name} if ok else {"error": "not_saved"}


def main() -> int:
    """Read one JSON job from stdin; add or remove one login; print one JSON line without the secret."""
    try:
        job = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        job = {}
    if job.get("op") == "env":
        try:
            out = _save_env(job)
        except Exception as exc:  # noqa: BLE001 - the message could carry the key
            out = {"error": "not_saved", "type": type(exc).__name__}
        print(json.dumps(out))
        return 0 if out.get("saved") else 1
    try:
        from agent.vault_store import get_vault_store  # Hermes
    except Exception:  # noqa: BLE001
        print(json.dumps({"error": "vault_unavailable"}))
        return 2
    store = get_vault_store()
    op = job.get("op")
    try:
        if op == "remove":
            handle = str(job.get("handle") or "")
            removed = bool(handle.startswith("vault_") and store.remove_item(handle))
            print(json.dumps({"removed": removed}))
            return 0
        if op != "add":
            print(json.dumps({"error": "bad_op"}))
            return 2
        origin = str(job.get("origin") or "")
        identifier = str(job.get("identifier") or "").strip()
        password = str(job.get("password") or "")
        if not origin or not identifier or not password:
            print(json.dumps({"error": "missing_field"}))
            return 2
        label = str(job.get("label") or "").strip() or origin.split("://", 1)[-1]
        payload = {"identifier_type": _id_type(identifier), "identifier": identifier, "password": password}
        from agent.vault_store import normalize_origin  # Hermes
        olds = [m for m in store.list_items() if m.kind == "login" and m.origin == normalize_origin(origin)
                and (m.identifier or "") == identifier]
        for old in olds:                 # keep the login's authenticator (2FA) key
            if old.has_otp:
                payload["otp_secret"] = str(store.resolve_secret(old.id).get("otp_secret") or "")
                break
        replace = job.get("replace", True) is not False   # a one-time login leaves the saved one alone
        meta = store.add_item("login", label, payload, origin=origin)
        del password
        payload.clear()
        job.clear()
        replaced = sum(int(bool(store.remove_item(old.id))) for old in olds) if replace else 0
        print(json.dumps({"handle": meta.id, "origin": meta.origin, "identifier": identifier,
                          "replaced": replaced}))
        return 0
    except Exception as exc:  # noqa: BLE001 - the message never carries the secret
        print(json.dumps({"error": "vault_error", "type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
