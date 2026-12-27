"""Herald Relay plugin for Hermes — connects your local Hermes to Herald Cloud."""
__version__ = "0.9.18"


def is_local_door(path: str) -> bool:
    """A path the tunnel answers itself (``/_herald/...``), never Hermes.

    One list for both transports (SSE forward and the edge socket), so a new
    door can't be wired into one and silently missed in the other.
    """
    from herald_relay import phone_tools, private_push, secure_entry  # noqa: PLC0415

    if any(m.matches(path) for m in (secure_entry, phone_tools, private_push)):
        return True

    from herald_relay import (  # noqa: PLC0415
        agent_info, local_agent_settings, local_ai, local_bridge, local_context, local_files, local_inbox,
        local_job_runs, local_memory, local_model_default, local_move, local_passwords, local_profiles,
        local_memory_import, local_screen, local_session_branch, local_session_notes, local_setup,
    )
    return bool(local_ai.matches(path) or local_setup.matches(path) or local_agent_settings.matches(path) or local_profiles.matches(path) or local_screen.matches(path) or local_passwords.matches(path)
                or agent_info.matches(path) or local_bridge.matches(path)
                or local_memory.matches(path) or local_memory_import.matches(path)
                or local_files.matches(path) or local_inbox.matches(path)
                or local_model_default.matches(path) or local_job_runs.matches(path)
                or local_context.matches(path) or local_session_branch.matches(path)
                or local_session_notes.matches(path) or local_move.matches(path))
