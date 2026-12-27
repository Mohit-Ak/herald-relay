"""Apply a validated Gemini key with the target profile's Hermes interpreter."""
from __future__ import annotations

import json
import sys


def main() -> int:
    try:
        from providers import get_provider_profile
        from hermes_cli.config import save_env_value_secure
        from hermes_cli.model_setup import persist_model_selection

        provider = get_provider_profile("gemini")
        if provider is None or "GOOGLE_API_KEY" not in provider.env_vars:
            return 1
        if sys.argv[1:] == ["check"]:
            return 0
        job = json.load(sys.stdin)
        save_env_value_secure("GOOGLE_API_KEY", job.pop("key"))
        persist_model_selection(job["model"], "gemini")
        return 0
    except Exception:
        # Never print an error: credential/configuration libraries can include the key.
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
