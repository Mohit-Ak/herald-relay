"""Read one profile's stored context with Hermes's own estimator, never raw text.

Runs in Hermes's interpreter with HERMES_HOME pinned by the authenticated door.
The tunnel is a separate process and cannot inspect the gateway's live agent;
therefore occupancy and categories are explicitly marked local estimates.
"""
from __future__ import annotations

import json
import sys


def run(session_id: str) -> dict:
    """Context breakdown for one Herald API conversation, from Hermes' stored estimator."""
    try:
        from agent.context_breakdown import stored_context_breakdown
        from agent.model_metadata import get_model_context_length
        from hermes_cli.config import load_config
        from persistence.conversation.messages import ConversationRequest
        from persistence_assembly import open_persistence_reader, profile_scope
        from tools.mcp_tool_agent import pinned_tool_defs
    except ImportError:
        return {"error": "unsupported"}

    with open_persistence_reader(profile_scope().profile_dir) as store:
        # The key authorizes one profile; read only a Herald API conversation.
        original = store.sessions.get(session_id)
        if original is None or original.source != "api_server":
            return {"error": "not_found"}
        tip = store.lineage.tip(session_id)
        row = store.sessions.get(tip)
        if row is None or row.source != "api_server" or not row.system_prompt:
            return {"error": "not_found"}
        messages = [m.as_openai_message() for m in store.messages.read_conversation(
            tip, ConversationRequest(repair_alternation=True, include_row_ids=True))
            if m.role != "session_meta"]
        result = stored_context_breakdown(row.system_prompt, pinned_tool_defs(row.tool_pin), messages)
        model = row.model or ""
        if not model:
            return {"error": "not_found"}
        route = row.model_config if isinstance(row.model_config, dict) else {}
        config = load_config().get("model") or {}
        provider = str(route.get("provider") or row.billing_provider or config.get("provider") or "")
        base_url = str(route.get("base_url") or row.billing_base_url or "")
        # An explicit pin for the default route applies only while the stored
        # session still names that model/provider; never borrow a new default's
        # window for a conversation that used a different model.
        pinned = route.get("context_length")
        if not isinstance(pinned, int) or pinned <= 0:
            pinned = (config.get("context_length") if isinstance(config, dict)
                      and config.get("default") == model
                      and config.get("provider") == provider else None)
        maximum = get_model_context_length(
            model, base_url=base_url, provider=provider,
            config_context_length=pinned if isinstance(pinned, int) and pinned > 0 else None)
        if type(maximum) is not int or maximum <= 0:
            return {"error": "unsupported"}
        # Category counts are approximate and may not equal the provider's
        # prefill. Never use the lifetime input_tokens counter as occupancy.
        used = min(max(0, result["estimated_total"]), maximum)
        return {**result, "context_used": used, "context_max": maximum,
                "context_percent": round(used / maximum * 100),
                "context_estimated": True, "context_source": "local_estimate",
                "model": model}


def main() -> None:
    """Read one JSON job from stdin, run it, print one JSON line."""
    try:
        data = json.load(sys.stdin)
        result = run(data["session_id"])
    except Exception:
        # A storage/config error may contain private paths or credentials.
        result = {"error": "unavailable"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
