"""Last-green working-tree snapshots: pin the exact tree that passed verification, diff against it, rewind to it.

Snapshots are plain Git tree objects built from a throwaway copy of the index, so the user's real index,
HEAD, and branch are never touched. Each snapshot is kept alive by a local ref
(`refs/devstatus/green/<task>`) that is never pushed by default.
"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import shlex
import shutil
from typing import Any, Callable, Dict, List, Optional

from .atomic import now_utc_iso
from .errors import ValidationError
from .git_ops import ephemeral_exclude_pathspecs, run_git
from .models import TaskRecord
from .store import ProjectStore
from .workspace import matches_task_scope, selected_repos

GREEN_REF_PREFIX = "refs/devstatus/green/"
BACKUP_REF_PREFIX = "refs/devstatus/backup/"

_SNAPSHOT_EXCLUDES = (":(exclude).devstatus", *ephemeral_exclude_pathspecs())
_IDENTITY = {
    "GIT_AUTHOR_NAME": "DevStatus",
    "GIT_AUTHOR_EMAIL": "devstatus@localhost",
    "GIT_COMMITTER_NAME": "DevStatus",
    "GIT_COMMITTER_EMAIL": "devstatus@localhost",
}


def _git_text(repo_root: Path, *args: str, extra_env: Optional[Dict[str, str]] = None) -> str:
    out = run_git(repo_root, *args, extra_env=extra_env) or b""
    return out.decode("utf-8", errors="replace").strip()


def capture_tree(repo_root: Path) -> str:
    """Write the current working tree (tracked + untracked, honoring .gitignore) as a Git tree object."""
    index_rel = _git_text(repo_root, "rev-parse", "--git-path", "index")
    real_index = (repo_root / index_rel).resolve()
    tmp_index = real_index.parent / f"devstatus-snapshot-{secrets.token_hex(6)}.index"
    env = {"GIT_INDEX_FILE": str(tmp_index)}
    try:
        if real_index.is_file():
            # Start from the real index so unchanged files reuse cached stat data instead of being re-hashed.
            # copy2 keeps the index mtime: Git uses it to spot "racily clean" entries (same size, changed
            # within the same second) and re-hash them. A fresh mtime would snapshot stale content.
            shutil.copy2(real_index, tmp_index)
        run_git(repo_root, "add", "-A", "--", ".", *_SNAPSHOT_EXCLUDES, extra_env=env, timeout=120)
        run_git(repo_root, "rm", "--cached", "-r", "-q", "--ignore-unmatch", "--", ".devstatus", extra_env=env)
        return _git_text(repo_root, "write-tree", extra_env=env)
    finally:
        for leftover in (tmp_index, tmp_index.with_name(tmp_index.name + ".lock")):
            try:
                os.unlink(leftover)
            except OSError:
                pass


def _pin_tree(repo_root: Path, tree: str, ref: str, message: str, *, chain: bool = False) -> str:
    """Wrap `tree` in a commit and point `ref` at it.

    Green snapshots are parentless, so only the latest stays reachable and `git gc` can reclaim old ones.
    Rewind backups are chained (rare, and each one may be the only copy of someone's work).
    """
    args = ["commit-tree", tree, "-m", message]
    parent_raw = run_git(repo_root, "rev-parse", "--verify", "--quiet", ref, allow_missing=True) if chain else None
    if parent_raw:
        args += ["-p", parent_raw.decode("ascii", errors="ignore").strip()]
    commit = _git_text(repo_root, *args, extra_env=_IDENTITY)
    run_git(repo_root, "update-ref", ref, commit)
    return commit


def record_green(store: ProjectStore, task: TaskRecord, stable: Callable[[], bool]) -> Dict[str, Any]:
    """Pin the current working tree of every task repository as the task's last-green snapshot."""
    repos = store.repositories
    store.require_team("record snapshot")
    target = selected_repos(store, task.scope, task.repositories)
    ref = GREEN_REF_PREFIX + task.id
    pinned: Dict[str, Dict[str, str]] = {}
    trees = {rid: capture_tree(repos[rid]) for rid in target}
    if not stable():
        raise ValidationError("UNSTABLE_SNAPSHOT", "Inputs changed while preparing the last-green snapshot.")
    for rid, tree in trees.items():
        commit = _pin_tree(repos[rid], tree, ref, f"devstatus: last green for {task.id}")
        pinned[rid] = {"tree": tree, "commit": commit, "ref": ref}
    return {"recorded_at": now_utc_iso(), "repos": pinned}


def green_warning(receipt: Optional[Dict[str, Any]]) -> Optional[str]:
    """Distinguish an old recovery point from no recovery point at all."""
    if not receipt or not receipt.get("green_error"):
        return None
    green = receipt.get("last_green")
    if isinstance(green, dict) and green.get("repos"):
        return "Latest pass was not saved as a snapshot. Diff and rewind use an older run."
    return "Latest pass was not saved as a snapshot. Diff and rewind are unavailable."


def _require_green(receipt: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    green = (receipt or {}).get("last_green") or {}
    repos = green.get("repos") if isinstance(green, dict) else None
    if not isinstance(repos, dict) or not repos:
        raise ValidationError(
            "NO_GREEN_SNAPSHOT",
            green_warning(receipt) or "No last-green snapshot recorded for this task yet.",
        )
    return repos


def _object_exists(repo_root: Path, sha: str) -> bool:
    return run_git(repo_root, "cat-file", "-e", f"{sha}^{{tree}}", allow_missing=True) is not None


def _qualified(store: ProjectStore, rid: str, rel: str) -> str:
    return rel if list(store.repositories) == ["default"] else f"{rid}:{rel}"


def changes_since_green(store: ProjectStore, task: TaskRecord, receipt: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """List in-scope files whose content differs between the last-green snapshot and the working tree now."""
    store.require_team("Git snapshot diff and rewind")
    green = _require_green(receipt)
    repos = store.repositories
    known = set(repos)
    default_repo = "default" if "default" in repos else sorted(repos)[0]
    changes: List[Dict[str, str]] = []
    for rid, pin in sorted(green.items()):
        if rid not in selected_repos(store, task.scope, task.repositories):
            continue
        root = repos[rid]
        if not _object_exists(root, pin["tree"]):
            raise ValidationError(
                "GREEN_SNAPSHOT_UNAVAILABLE",
                f"Last-green tree {pin['tree'][:12]} is not in this clone (snapshots are machine-local).",
            )
        current = capture_tree(root)
        raw = run_git(root, "diff", "--no-renames", "--name-status", "-z", pin["tree"], current) or b""
        parts = [os.fsdecode(x) for x in raw.split(b"\0") if x]
        for status, rel in zip(parts[0::2], parts[1::2]):
            if task.scope and not matches_task_scope(rid, rel, task.scope, default_repo=default_repo, known_repos=known):
                continue
            changes.append(
                {
                    "repo": rid,
                    "path": rel,
                    "display": _qualified(store, rid, rel),
                    "status": {"A": "added", "D": "deleted"}.get(status[:1], "modified"),
                    "green_tree": pin["tree"],
                    "current_tree": current,
                    "green_commit": pin["commit"],
                }
            )
    return changes


def diff_since_green(store: ProjectStore, task: TaskRecord, receipt: Optional[Dict[str, Any]], *, stat: bool = False) -> str:
    """Render a unified diff (or --stat) of in-scope changes made after the last passing verification."""
    changes = changes_since_green(store, task, receipt)
    chunks: List[str] = []
    by_repo: Dict[str, List[Dict[str, str]]] = {}
    for ch in changes:
        by_repo.setdefault(ch["repo"], []).append(ch)
    for rid, items in sorted(by_repo.items()):
        args = ["--literal-pathspecs", "diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv"]
        if stat:
            args.append("--stat")
        args += [items[0]["green_tree"], items[0]["current_tree"], "--", *[c["path"] for c in items]]
        out = (run_git(store.repositories[rid], *args) or b"").decode("utf-8", errors="replace")
        if len(by_repo) > 1 and out:
            out = f"# repo: {rid}\n{out}"
        chunks.append(out)
    return "".join(chunks)


def rewind_to_green(
    store: ProjectStore,
    task: TaskRecord,
    receipt: Optional[Dict[str, Any]],
    *,
    apply: bool = False,
) -> Dict[str, Any]:
    """Restore in-scope files to the last-green snapshot; the current state is pinned to a backup ref first."""
    changes = changes_since_green(store, task, receipt)
    result: Dict[str, Any] = {"task_id": task.id, "applied": False, "changes": changes, "backups": {}}
    if not apply or not changes:
        return result

    repos = store.repositories
    by_repo: Dict[str, List[Dict[str, str]]] = {}
    for ch in changes:
        by_repo.setdefault(ch["repo"], []).append(ch)
    for rid, items in sorted(by_repo.items()):
        root = repos[rid]
        backup_ref = BACKUP_REF_PREFIX + task.id
        backup = _pin_tree(
            root, items[0]["current_tree"], backup_ref, f"devstatus: pre-rewind backup for {task.id}", chain=True
        )
        # Undo = put back what existed before the rewind, and remove files the rewind re-created.
        existed = [c["path"] for c in items if c["status"] != "deleted"]
        recreated = [c["path"] for c in items if c["status"] == "deleted"]
        undo: List[str] = []
        if existed:
            undo.append(
                f"git -C {shlex.quote(str(root))} --literal-pathspecs restore --source={backup} --worktree -- "
                + " ".join(shlex.quote(p) for p in existed)
            )
        if recreated:
            undo.append(f"(cd {shlex.quote(str(root))} && rm -f -- " + " ".join(shlex.quote(p) for p in recreated) + ")")
        result["backups"][rid] = {
            "ref": backup_ref,
            "commit": backup,
            "paths": [c["path"] for c in items],
            "undo": " && ".join(undo),
        }
        restore = [c["path"] for c in items if c["status"] != "added"]
        if restore:
            run_git(root, "--literal-pathspecs", "restore", f"--source={items[0]['green_commit']}", "--worktree", "--", *restore)
        for c in items:
            if c["status"] == "added":
                target = root / c["path"]
                if target.is_file() or target.is_symlink():
                    target.unlink()
    result["applied"] = True
    return result
