"""Append one assistant note to a Herald (API server) conversation.

Runs under Hermes' own interpreter with HERMES_HOME set to the authenticated
profile. Uses the persistence store on Hermes builds that have it, else the
stock ``hermes_state.SessionDB``. Never touches any other session and never
prints content: one JSON line with the outcome.
"""
from __future__ import annotations

import json
import sys


def _with_store(job: dict) -> dict | None:
    try:
        from persistence_assembly import open_persistence, profile_scope
        from persistence.conversation.messages import NewMessage
    except ImportError:
        return None
    with open_persistence(profile_scope()) as store:
        if job.get("action") == "probe":
            return {"supported": True}
        source = store.sessions.get(job["session_id"])
        if source is None or source.source != "api_server":
            return {"error": "not_found"}
        try:
            store.messages.append(job["session_id"], NewMessage(
                role="assistant", content=job["content"],
                display_metadata={"herald_job_result": job.get("meta") or {}}))
        except Exception as e:  # noqa: BLE001
            # A conversation compressed into a successor no longer takes rows.
            if type(e).__name__ in ("CompressionClosed", "SessionRowMissing"):
                return {"error": "closed" if type(e).__name__ == "CompressionClosed" else "not_found"}
            raise
        return {"appended": True}


def _with_session_db(job: dict) -> dict:
    try:
        from hermes_state import SessionDB
    except ImportError:
        return {"error": "unsupported"}
    db = SessionDB()
    if job.get("action") == "probe":
        return {"supported": True}
    row = db.get_session(job["session_id"])
    if not row or (row.get("source") if isinstance(row, dict) else None) != "api_server":
        return {"error": "not_found"}
    db.append_message(job["session_id"], role="assistant", content=job["content"])
    return {"appended": True}


def run(job: dict) -> dict:
    """Append one assistant note to a Herald API conversation, with whichever store this Hermes has."""
    result = _with_store(job)
    return result if result is not None else _with_session_db(job)


def main() -> None:
    """Read one JSON job from stdin, run it, print one JSON line."""
    try:
        result = run(json.load(sys.stdin))
    except Exception:  # noqa: BLE001
        result = {"error": "note_failed"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
