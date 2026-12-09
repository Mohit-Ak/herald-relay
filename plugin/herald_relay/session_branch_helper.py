"""Create a point-in-time Hermes branch in the authenticated profile's store.

This runs under Hermes' own interpreter; never mutates or ends the source.
Only persisted, active user-row IDs are valid cutoffs. A branch carries the
normal Hermes lineage marker so it is visible in session listings.
"""
from __future__ import annotations

import json
import sys
import uuid


def run(job: dict) -> dict:
    """Probe for, or create, a branch of one Herald API conversation that ends before a given message."""
    try:
        from persistence_assembly import open_persistence, profile_scope
        from persistence.conversation.sessions import NewSession, SessionLineageKind
        from persistence.conversation.messages import NewMessage, ReplaceMode, TranscriptRead
    except ImportError:
        return {"error": "unsupported"}
    with open_persistence(profile_scope()) as store:
        source_id = job["session_id"]
        source = store.sessions.get(source_id)
        if source is None or source.source != "api_server":
            return {"error": "not_found"}
        if job.get("action") == "probe":
            return {"supported": True}
        rows = store.messages.read_transcript(source_id, TranscriptRead(include_lineage=True))
        if len(rows) > 20000:
            return {"error": "too_large"}
        target = job["before_message_id"]
        matches = [i for i, row in enumerate(rows) if int(row.id) == target]
        if len(matches) != 1 or rows[matches[0]].role != "user":
            return {"error": "invalid_target"}
        fork_id = "api_" + uuid.uuid4().hex
        # Reserve a unique, human-readable title; the parent title is still
        # available in the listing for the History provenance label.
        base = source.title or "Conversation"
        title = store.sessions.next_title_in_lineage(base[:170] + " (branch)")
        store.sessions.create(NewSession(
            session_id=fork_id, source="api_server", model=source.model,
            system_prompt=source.system_prompt, parent_session_id=source_id,
            lineage_kind=SessionLineageKind.BRANCH))
        try:
            # The source and its later rows are untouched, including active
            # turns that arrived after the snapshot above.
            store.messages.replace_transcript(
                fork_id, [NewMessage.from_live(row.as_wire_row()) for row in rows[:matches[0]]],
                ReplaceMode.DESTRUCTIVE)
            store.sessions.set_title(fork_id, title)
        except Exception:
            store.sessions.delete(fork_id)
            raise
        return {"session_id": fork_id, "parent_session_id": source_id,
                "parent_title": base, "title": title, "copied_messages": matches[0]}


def main() -> None:
    """Read one JSON job from stdin, run it, print one JSON line."""
    try:
        result = run(json.load(sys.stdin))
    except Exception:
        result = {"error": "branch_failed"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
