"""Who is calling: keep owner-only controls out of coding-agent sessions and record honest event origins.

This is a speed bump, not a security boundary: an agent can always unset environment variables. It stops
agents from casually lifting a human pause, adopting their own spec, or writing events that claim to be
from the owner, and it makes such attempts visible.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Tuple
import unicodedata

from .errors import BlockedError, ValidationError

# Claude Code sets CLAUDECODE=1 for Bash tool commands; `devstatus init --team --host ...` also writes
# DEVSTATUS_AGENT=1 into the host's session environment where the host supports it.
_AGENT_ENV_MARKERS = ("DEVSTATUS_AGENT", "CLAUDECODE")
# Every limit action is one that some guard enforces: writes (`all`, `write`, `edit`) or a delivery step.
LIMIT_ACTIONS = ("all", "write", "edit", "merge", "commit", "push", "publish", "deploy")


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


def folded_parts(path: Path) -> Tuple[str, ...]:
    """Path components as a case- and width-insensitive volume compares them."""
    return tuple(unicodedata.normalize("NFKC", part).casefold() for part in path.parts)


def relative_to_root(path: Path, root: Path) -> Optional[Path]:
    """`path` relative to `root` when it is `root` or lies below it by file identity, otherwise None.

    On a case-insensitive volume `/Repo/src` and `/repo/src` are one file, so comparing strings is not enough.
    """
    if path == root or root in path.parents:
        return path.relative_to(root)
    for candidate in (path, *path.parents):
        try:
            if os.path.samefile(candidate, root):
                return path.relative_to(candidate)
        except OSError:
            continue
    return None


def inside(path: Path, root: Path, *, by_name: bool = False) -> bool:
    """True when `path` is `root` or lies below it, judged by file identity rather than by spelling.

    `by_name` also matches folded names, which covers targets that do not exist yet (`.DEVSTATUS/new.json`).
    It can match a different directory on a case-sensitive volume, so use it only where a wrong match blocks.
    """
    if relative_to_root(path, root) is not None:
        return True
    if by_name:
        ours, theirs = folded_parts(path), folded_parts(root)
        return ours[: len(theirs)] == theirs
    return False


def permitted(path: Path, *, tree: bool = False) -> bool:
    """Host supplies absolute project roots before launching any DevStatus process."""
    target = path.resolve()
    allow = os.environ.get("DEVSTATUS_ALLOW_ROOTS")
    deny = os.environ.get("DEVSTATUS_DENY_ROOTS", "")
    if allow is not None:
        roots = [Path(x).resolve() for x in allow.split(os.pathsep) if Path(x).is_absolute()]
        if not any(inside(target, root) for root in roots):
            return False
    for name in deny.split(os.pathsep):
        if not name:
            continue
        root = Path(name)
        if not root.is_absolute():
            return False
        root = root.resolve()
        if inside(target, root, by_name=True) or (tree and inside(root, target, by_name=True)):
            return False
    return True


def require_access(path: Path, *, tree: bool = False) -> None:
    if not permitted(path, tree=tree):
        raise BlockedError("ACCESS_DENIED", "The host excluded this project. Confirm the allowed project before reading.")


def limits_writes(action: str) -> bool:
    return action in ("all", "write", "edit")


def limit_action(raw: str) -> str:
    """Refuse a limit no guard would enforce, so a mistyped action cannot read as an active limit."""
    action = raw.strip().lower()
    if action not in LIMIT_ACTIONS:
        raise ValidationError(
            "UNKNOWN_LIMIT_ACTION", f"Unknown limit action '{raw}'. Use one of: {', '.join(LIMIT_ACTIONS)}.",
        )
    return action
