"""Who is calling: keep owner-only controls out of coding-agent sessions and record honest event origins.

This is a speed bump, not a security boundary: an agent can always unset environment variables. It stops
agents from casually lifting a human pause, adopting their own spec, or writing events that claim to be
from the owner, and it makes such attempts visible.
"""
from __future__ import annotations

import os

from .errors import BlockedError

# Claude Code sets CLAUDECODE=1 for Bash tool commands; `devstatus init --host ...` also writes
# DEVSTATUS_AGENT=1 into the host's session environment where the host supports it.
_AGENT_ENV_MARKERS = ("DEVSTATUS_AGENT", "CLAUDECODE")


def running_in_agent_session() -> bool:
    return any(os.environ.get(name, "").strip() not in ("", "0") for name in _AGENT_ENV_MARKERS)


def require_human(operation: str) -> None:
    """Refuse an owner-only operation when invoked from a coding-agent session."""
    if running_in_agent_session():
        raise BlockedError(
            "HUMAN_ONLY_OPERATION",
            f"`{operation}` is reserved for the task owner and was refused inside an agent session. "
            "Ask the owner to run it from their own terminal.",
            details={"operation": operation},
        )
