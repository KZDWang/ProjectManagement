"""Who is calling: keep owner-only controls out of coding-agent sessions and record honest event origins.

This is a speed bump, not a security boundary: an agent can always unset environment variables. It stops
agents from casually lifting a human pause, adopting their own spec, or writing events that claim to be
from the owner, and it makes such attempts visible.
"""
from __future__ import annotations

import os
from pathlib import Path

from .errors import BlockedError

# Claude Code sets CLAUDECODE=1 for Bash tool commands; `devstatus init --team --host ...` also writes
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


def permitted(path: Path, *, tree: bool = False) -> bool:
    """Host supplies absolute project roots before launching any DevStatus process."""
    target = path.resolve()
    allow = os.environ.get("DEVSTATUS_ALLOW_ROOTS")
    deny = os.environ.get("DEVSTATUS_DENY_ROOTS", "")
    if allow is not None:
        roots = [Path(x).resolve() for x in allow.split(os.pathsep) if Path(x).is_absolute()]
        if not any(root == target or root in target.parents for root in roots):
            return False
    for name in deny.split(os.pathsep):
        if not name:
            continue
        root = Path(name)
        if not root.is_absolute():
            return False
        root = root.resolve()
        if root == target or root in target.parents or (tree and target in root.parents):
            return False
    return True


def require_access(path: Path, *, tree: bool = False) -> None:
    if not permitted(path, tree=tree):
        raise BlockedError("ACCESS_DENIED", "The host excluded this project. Confirm the allowed project before reading.")


def limits_writes(action: str) -> bool:
    return action in ("all", "write", "edit")
