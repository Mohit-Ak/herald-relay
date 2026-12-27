"""Encrypt the existing backend-authored notification preview on this Bridge.

The phone acquires its key only by scanning the local owner's pairing QR. No
key is accepted from the relay or returned by the sealing route.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import secure_entry

_ROUTE = re.compile(r"^(?:/p/([A-Za-z0-9][A-Za-z0-9_.-]{0,63}))?/_herald/private-push/?$")
_SLOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")
_KID = re.compile(r"[0-9a-f]{64}\Z")
_EVENT = re.compile(r"[A-Za-z0-9_-]{1,160}\Z")
_TYPES = {"herald_task_done", "herald_approval", "herald_ask"}
_FIELDS = {"title", "message", "choices", "agent_name", "account_email", "more", "job_name"}


def matches(path: str) -> bool:
    return bool(_ROUTE.fullmatch(path.split("?", 1)[0]))


def _directory(home: Path) -> Path:
    directory = home / "herald" / "private-push"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def rotate(home: Path, slot: str) -> str:
    """One physical phone per slot. A new QR invalidates the previous key."""
    if not _SLOT.fullmatch(slot):
        raise ValueError("Invalid phone label; use up to 32 ASCII letters, digits, hyphens or underscores.")
    directory = _directory(home)
    index = directory / ("slot-" + slot)
    old = _slot_key(index)
    key = AESGCM.generate_key(bit_length=256)
    kid = hashlib.sha256(key).hexdigest()
    secret = directory / kid
    secure_entry._write_private(secret, key, exclusive=True)
    try:
        secure_entry._write_private(index, kid.encode("ascii"))
    except OSError:
        secret.unlink(missing_ok=True)
        raise
    if old:
        (directory / old).unlink(missing_ok=True)
    return secure_entry.b64e(key)


def _slot_key(index: Path) -> str:
    try:
        kid = index.read_text()
    except (OSError, UnicodeError):
        return ""
    return kid if _KID.fullmatch(kid) else ""


def forget(home: Path, slot: str) -> None:
    if not _SLOT.fullmatch(slot):
        raise ValueError("Invalid phone label.")
    directory = _directory(home)
    index = directory / ("slot-" + slot)
    kid = _slot_key(index)
    if kid:
        (directory / kid).unlink(missing_ok=True)
    index.unlink(missing_ok=True)


def _key(home: Path, kid: str) -> bytes | None:
    if not _KID.fullmatch(kid):
        return None
    try:
        key = (_directory(home) / kid).read_bytes()
    except OSError:
        return None
    return key if len(key) == 32 and hashlib.sha256(key).hexdigest() == kid else None


def seal(key: bytes, kid: str, kind: str, event_id: str, preview: dict) -> str:
    """Base64url(nonce || ciphertext || tag), bound to this event/action ID."""
    if not _KID.fullmatch(kid) or kind not in _TYPES or not _EVENT.fullmatch(event_id):
        raise ValueError("Invalid preview routing.")
    if set(preview) - _FIELDS or not all(isinstance(value, str) for value in preview.values()):
        raise ValueError("Invalid preview fields.")
    clear = json.dumps(preview, ensure_ascii=False, separators=(",", ":")).encode()
    if len(clear) > 1700:
        raise ValueError("Preview exceeds notification size budget.")
    aad = f"herald-private-push-v1\n{kid}\n{kind}\n{event_id}".encode()
    nonce = os.urandom(12)
    return secure_entry.b64e(nonce + AESGCM(key).encrypt(nonce, clear, aad))


async def handle(method: str, path: str, headers: dict, body, *, hermes_url: str,
                 hermes_home: Path) -> tuple[int, dict]:
    from . import local_screen  # noqa: PLC0415

    m = _ROUTE.fullmatch(path.split("?", 1)[0])
    if m is None or method != "POST":
        return 404, {"error": "not_found"}
    prefix = f"/p/{m[1]}" if m[1] else ""
    if not await local_screen._caller_owns(hermes_url.rstrip("/"), prefix, headers):
        return 401, {"error": "agent_key_required"}
    if isinstance(body, str) and len(body) <= 4096:
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if not isinstance(body, dict):
        return 400, {"error": "invalid_preview"}
    kid = body.get("kid")
    if not isinstance(kid, str):
        return 400, {"error": "invalid_preview"}
    key = _key(hermes_home, kid)
    if key is None:
        return 404, {"error": "phone_not_paired"}
    if "revoke" in body:
        proof = body["revoke"]
        expected = hmac.new(key, f"herald-private-push-v1\nrevoke\n{kid}".encode(),
                            hashlib.sha256).hexdigest()
        if not isinstance(proof, str) or not _KID.fullmatch(proof) or not hmac.compare_digest(expected, proof):
            return 401, {"error": "phone_proof_required"}
        (_directory(hermes_home) / kid).unlink(missing_ok=True)
        return 200, {"removed": True}
    kind, event_id, preview = (body.get(k) for k in ("type", "id", "preview"))
    if not isinstance(kind, str) or not isinstance(event_id, str) or not isinstance(preview, dict):
        return 400, {"error": "invalid_preview"}
    try:
        return 200, {"sealed": seal(key, kid, kind, event_id, preview)}
    except ValueError:
        return 400, {"error": "invalid_preview"}
