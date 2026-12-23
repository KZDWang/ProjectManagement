"""Offline-safe Git discovery and repository file listing (remotes, worktrees, symlinks, submodules supported)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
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
    env = {
        "PATH": full_path,
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    # Keep HOME/XDG so the user's global core.excludesFile applies: otherwise globally ignored files (secrets,
    # build output) would be hashed into receipts and written into last-green snapshot refs.
    for name in ("HOME", "XDG_CONFIG_HOME"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def run_git(
    cwd: Path,
    *args: str,
    allow_missing: bool = False,
    timeout: int = 20,
    extra_env: Optional[Dict[str, str]] = None,
) -> Optional[bytes]:
    cmd = [GIT_BIN, "--no-optional-locks", "-C", str(cwd), *args]
    env = git_env()
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            cmd,
            env=env,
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


def ephemeral_exclude_pathspecs() -> List[str]:
    """Git pathspecs excluding the same untracked cache byproducts that workspace scans ignore."""
    specs = [f":(exclude,glob)**/{d}/**" for d in sorted(_EPHEMERAL_UNTRACKED_DIRS)]
    specs += [f":(exclude,glob)**/{f}" for f in sorted(_EPHEMERAL_UNTRACKED_FILES)]
    specs += [":(exclude,glob)**/*.pyc", ":(exclude,glob)**/*.pyo"]
    return specs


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


def git_blob_sha1(data: bytes) -> str:
    """Object ID Git would assign to `data` as a blob (lets us compare files with HEAD without spawning git)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def head_tree_blobs(repo_root: Path, rel_dir: str) -> Dict[str, str]:
    """Map file name -> blob ID for files committed at HEAD directly under `rel_dir`."""
    raw = run_git(repo_root, "ls-tree", "-z", "HEAD", "--", rel_dir.rstrip("/") + "/", allow_missing=True)
    blobs: Dict[str, str] = {}
    for record in (raw or b"").split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            blobs[os.fsdecode(path).rsplit("/", 1)[-1]] = parts[2].decode("ascii")
    return blobs


def read_blob(repo_root: Path, blob_id: str) -> Optional[bytes]:
    """Content of a Git blob by object ID, or None when the object is not available locally."""
    return run_git(repo_root, "cat-file", "blob", blob_id, allow_missing=True)


def last_commit_paths(repo_root: Path) -> List[str]:
    """Paths touched by the HEAD commit (empty for root/merge commits or an unborn branch)."""
    parents = run_git(repo_root, "rev-list", "--parents", "-n", "1", "HEAD", allow_missing=True)
    if not parents or len(parents.split()) != 2:
        return []
    raw = run_git(repo_root, "diff", "--name-only", "-z", "--no-renames", "HEAD~1", "HEAD", allow_missing=True)
    if not raw:
        return []
    return sorted(
        p for p in (os.fsdecode(x) for x in raw.split(b"\0") if x) if not _is_internal_devstatus_path(p)
    )


def list_changed_paths(repo_root: Path) -> List[str]:
    """List working-tree paths that differ from HEAD (modified, added, deleted, untracked), excluding .devstatus/."""
    raw = run_git(
        repo_root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
        allow_missing=True,
    )
    if not raw:
        return []
    changed: List[str] = []
    for record in raw.split(b"\0"):
        if len(record) < 4:
            continue
        rel_path = os.fsdecode(record[3:])
        if _is_internal_devstatus_path(rel_path) or _is_ephemeral_untracked_cache(rel_path):
            continue
        changed.append(rel_path)
    return sorted(set(changed))
