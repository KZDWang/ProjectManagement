"""Offline-safe Git discovery and repository file listing (remotes, worktrees, symlinks, submodules supported)."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Dict, List, Optional, Set, Tuple

from .errors import ValidationError

_CLT_GIT = Path("/Library/Developer/CommandLineTools/usr/bin/git")
GIT_BIN = str(_CLT_GIT) if _CLT_GIT.is_file() else "git"


@dataclass(frozen=True)
class GitInfo:
    toplevel: Path
    git_dir: Path
    common_dir: Path
    branch: Optional[str]
    head_sha: Optional[str]


def git_env() -> Dict[str, str]:
    """Offline, non-interactive environment for deterministic local Git queries."""
    path_dir = str(Path(GIT_BIN).parent) if "/" in GIT_BIN else ""
    base_path = os.environ.get("PATH", "/usr/bin:/bin")
    full_path = f"{path_dir}:{base_path}" if path_dir else base_path
    return {
        "PATH": full_path,
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def run_git(cwd: Path, *args: str, allow_missing: bool = False, timeout: int = 20) -> Optional[bytes]:
    cmd = [GIT_BIN, "--no-optional-locks", "-C", str(cwd), *args]
    try:
        proc = subprocess.run(
            cmd,
            env=git_env(),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ValidationError("GIT_NOT_FOUND", "Git executable is required.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValidationError("GIT_TIMEOUT", f"Git command timed out in {cwd}: git {' '.join(args)}") from exc

    if allow_missing and proc.returncode != 0:
        return None
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValidationError("GIT_FAILED", f"git {args[0]} failed in {cwd}: {stderr or proc.returncode}")
    return proc.stdout


def discover_git_info(start_dir: Path) -> Optional[GitInfo]:
    """Discover repository root, worktree git-dir, and shared git-common-dir."""
    start = start_dir.resolve()
    if not start.exists():
        return None
    out = run_git(start, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir", allow_missing=True)
    if out is None:
        return None
    lines = [line.strip() for line in out.decode("utf-8", errors="replace").splitlines() if line.strip()]
    if len(lines) != 3:
        return None
    toplevel = (start / lines[0]).resolve()
    git_dir = (start / lines[1]).resolve()
    common_dir = (start / lines[2]).resolve()

    head_raw = run_git(toplevel, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True)
    head_sha = head_raw.decode("ascii", errors="ignore").strip() if head_raw else None

    ref_raw = run_git(toplevel, "symbolic-ref", "--quiet", "--short", "HEAD", allow_missing=True)
    branch = ref_raw.decode("utf-8", errors="replace").strip() if ref_raw else None

    return GitInfo(
        toplevel=toplevel,
        git_dir=git_dir,
        common_dir=common_dir,
        branch=branch,
        head_sha=head_sha,
    )


@dataclass(frozen=True)
class RepoIndexListing:
    head_sha: Optional[str]
    branch: Optional[str]
    # rel_path -> (mode_str, index_oid) for stage-0 tracked entries
    tracked: Dict[str, Tuple[str, str]]
    # rel_path for untracked non-ignored files
    untracked: Set[str]
    # rel_path for unmerged conflict entries
    conflicts: Set[str]


_EPHEMERAL_UNTRACKED_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
        ".tox",
        ".nox",
    }
)
_EPHEMERAL_UNTRACKED_FILES = frozenset({".DS_Store", ".coverage"})


def _is_internal_devstatus_path(rel_path: str) -> bool:
    return rel_path == ".devstatus" or rel_path.startswith(".devstatus/")


def _is_ephemeral_untracked_cache(rel_path: str) -> bool:
    """Ignore untracked bytecode/test-runner cache byproducts even when .gitignore is absent."""
    parts = rel_path.split("/")
    if any(seg in _EPHEMERAL_UNTRACKED_DIRS for seg in parts[:-1]):
        return True
    leaf = parts[-1]
    return leaf in _EPHEMERAL_UNTRACKED_FILES or leaf.endswith((".pyc", ".pyo"))


def list_repo_files(repo_root: Path) -> RepoIndexListing:
    """List tracked, untracked (respecting .gitignore), and conflicted entries, excluding .devstatus/."""
    info = discover_git_info(repo_root)
    if info is None or info.toplevel != repo_root.resolve():
        raise ValidationError("NOT_GIT_ROOT", f"Directory is not a Git repository root: {repo_root}")

    tracked: Dict[str, Tuple[str, str]] = {}
    conflicts: Set[str] = set()

    staged_raw = run_git(repo_root, "ls-files", "--stage", "-z") or b""
    for record in staged_raw.split(b"\0"):
        if not record:
            continue
        meta, raw_path = record.split(b"\t", 1)
        rel_path = os.fsdecode(raw_path)
        if _is_internal_devstatus_path(rel_path):
            continue
        mode, oid, stage = meta.decode("ascii").split()
        if stage != "0":
            conflicts.add(rel_path)
            continue
        tracked[rel_path] = (mode, oid)

    others_raw = run_git(repo_root, "ls-files", "--others", "--exclude-standard", "-z") or b""
    untracked: Set[str] = set()
    for raw_path in others_raw.split(b"\0"):
        if not raw_path:
            continue
        rel_path = os.fsdecode(raw_path)
        if (
            _is_internal_devstatus_path(rel_path)
            or _is_ephemeral_untracked_cache(rel_path)
            or rel_path in tracked
            or rel_path in conflicts
        ):
            continue
        untracked.add(rel_path)

    return RepoIndexListing(
        head_sha=info.head_sha,
        branch=info.branch,
        tracked=tracked,
        untracked=untracked,
        conflicts=conflicts,
    )


def list_worktrees(repo_root: Path) -> List[Dict[str, Optional[str]]]:
    """Return active Git worktrees sharing this repository."""
    raw = run_git(repo_root, "worktree", "list", "--porcelain", allow_missing=True)
    if not raw:
        return []
    items: List[Dict[str, Optional[str]]] = []
    current: Dict[str, Optional[str]] = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            current["path"] = str(Path(val).resolve())
        elif key == "HEAD":
            current["head"] = val
        elif key == "branch":
            current["branch"] = val.removeprefix("refs/heads/")
        elif key == "detached":
            current["branch"] = None
    if current:
        items.append(current)
    return items
