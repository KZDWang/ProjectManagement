"""Fast incremental workspace and task-scope fingerprinting + exact stale-file diffing."""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
from pathlib import PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .atomic import digest
from .cache import StateCache
from .errors import RetryableError, ValidationError
from .git_ops import GIT_BIN, list_repo_files, run_git
from .store import ProjectStore


def normalize_scope_pattern(pattern: str, default_repo: str = "default") -> Tuple[str, str]:
    """Parse an optional 'repo_id:glob' or plain 'glob' scope rule."""
    raw = pattern.strip()
    if not raw:
        raise ValidationError("EMPTY_SCOPE_PATTERN", "Scope pattern cannot be empty.")
    if ":" in raw:
        repo_id, _, pat = raw.partition(":")
        repo_id = repo_id.strip()
        pat = pat.strip()
    else:
        repo_id = default_repo
        pat = raw
    p = PurePosixPath(pat)
    if p.is_absolute() or ".." in p.parts:
        raise ValidationError("INVALID_SCOPE_PATTERN", f"Scope pattern '{pattern}' cannot be absolute or contain '..'.")
    return repo_id, pat


def path_matches_rule(rel_path: str, pat: str) -> bool:
    """Match a POSIX relative path against directory prefix ('src/export/'), '**' glob, or exact path."""
    norm = pat.lstrip("./")
    if not norm or norm in ("*", "**", "**/*"):
        return True
    if norm.endswith("/"):
        return rel_path.startswith(norm) or rel_path == norm.rstrip("/")
    if norm.endswith("/**"):
        prefix = norm[:-3]
        return rel_path == prefix or rel_path.startswith(prefix + "/")
    if any(ch in norm for ch in "*?["):
        return fnmatch.fnmatchcase(rel_path, norm) or (
            "**/" in norm and fnmatch.fnmatchcase(rel_path, norm.replace("**/", ""))
        )
    # Bare directory or exact file
    return rel_path == norm or rel_path.startswith(norm + "/")


def matches_task_scope(
    repo_id: str,
    rel_path: str,
    scope_rules: Sequence[str],
    *,
    default_repo: str = "default",
) -> bool:
    if not scope_rules:
        return True
    for rule in scope_rules:
        r_id, pat = normalize_scope_pattern(rule, default_repo=default_repo)
        if r_id in ("*", repo_id) and path_matches_rule(rel_path, pat):
            return True
    return False


@dataclass(frozen=True)
class WorkspaceSnapshot:
    workspace_sha256: str
    task_input_sha256: Optional[str]
    repositories: Dict[str, Dict[str, Any]]
    # Qualified key "repo_id:rel_path" (or "rel_path" when single default repo) -> file signature string
    all_files: Dict[str, str]
    scoped_files: Dict[str, str]
    conflicts: List[str]

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "input_sha256": self.workspace_sha256,
            "task_input_sha256": self.task_input_sha256,
            "total_files": len(self.all_files),
            "scoped_files": len(self.scoped_files) if self.task_input_sha256 is not None else None,
            "conflicts": self.conflicts,
            "repositories": self.repositories,
        }


def _index_guard_token(store: ProjectStore, repo_ids: Iterable[str]) -> Dict[str, Any]:
    repos = store.repositories
    guard: Dict[str, Any] = {}
    for rid in sorted(repo_ids):
        root = repos[rid]
        head = run_git(root, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True)
        git_dir_raw = run_git(root, "rev-parse", "--git-dir", allow_missing=True)
        idx_stamp = None
        if git_dir_raw:
            idx = (root / git_dir_raw.decode("utf-8", errors="replace").strip() / "index").resolve()
            if idx.exists():
                st = idx.stat()
                idx_stamp = (st.st_size, st.st_mtime_ns)
        guard[rid] = (head.strip() if head else None, idx_stamp)
    return guard


def capture_workspace(
    store: ProjectStore,
    *,
    scope_rules: Optional[Sequence[str]] = None,
    required_repos: Optional[Sequence[str]] = None,
    max_retries: int = 2,
) -> WorkspaceSnapshot:
    """Scan workspace incrementally via SQLite stat cache, retrying automatically on concurrent index changes."""
    repos_map = store.repositories
    default_repo = "default" if "default" in repos_map else sorted(repos_map)[0]
    target_repos = sorted(required_repos) if required_repos else sorted(repos_map)
    for rid in target_repos:
        if rid not in repos_map:
            raise ValidationError("UNKNOWN_REPO", f"Repository '{rid}' is not registered in .devstatus/config.json.")

    single_default = list(repos_map.keys()) == ["default"]

    for attempt in range(max_retries + 1):
        before_guard = _index_guard_token(store, target_repos)
        repo_summaries: Dict[str, Dict[str, Any]] = {}
        all_files: Dict[str, str] = {}
        scoped_files: Dict[str, str] = {}
        all_conflicts: List[str] = []

        with StateCache(store.cache_db) as cache:
            for rid in target_repos:
                root = repos_map[rid]
                listing = list_repo_files(root)
                prefix = "" if single_default else f"{rid}:"

                for c_path in sorted(listing.conflicts):
                    all_conflicts.append(f"{prefix}{c_path}")

                # Separate gitlinks (160000) from disk files (regular / symlink)
                disk_candidates: List[str] = []
                repo_entries: Dict[str, str] = {}
                for rel, (mode, oid) in listing.tracked.items():
                    if mode == "160000":
                        repo_entries[rel] = f"gitlink:{oid}"
                    else:
                        disk_candidates.append(rel)
                disk_candidates.extend(listing.untracked)

                hashed = cache.hash_files(str(root), root, disk_candidates)
                for rel in sorted(set(disk_candidates)):
                    if rel in hashed:
                        imode, sha = hashed[rel]
                        exec_bit = "x" if (imode & 0o100) else "f"
                        idx_part = listing.tracked[rel][1] if rel in listing.tracked else "untracked"
                        repo_entries[rel] = f"{exec_bit}:{sha}:{idx_part}"
                    elif rel in listing.tracked:
                        # Tracked file deleted in working tree without `git rm`
                        repo_entries[rel] = f"deleted:{listing.tracked[rel][1]}"

                for rel, sig in sorted(repo_entries.items()):
                    qkey = f"{prefix}{rel}"
                    all_files[qkey] = sig
                    if scope_rules and matches_task_scope(rid, rel, scope_rules, default_repo=default_repo):
                        scoped_files[qkey] = sig

                repo_summaries[rid] = {
                    "root": "." if root == store.workspace_root else str(root.relative_to(store.workspace_root)),
                    "head_sha": listing.head_sha,
                    "branch": listing.branch,
                    "tracked": len(listing.tracked),
                    "untracked": len(listing.untracked),
                    "conflicts": len(listing.conflicts),
                    "worktree_digest": digest(repo_entries),
                }

        after_guard = _index_guard_token(store, target_repos)
        if before_guard == after_guard:
            ws_sha = digest(
                [
                    "workspace/2",
                    store.project_name,
                    [[rid, repo_summaries[rid]["head_sha"], repo_summaries[rid]["worktree_digest"]] for rid in target_repos],
                    all_conflicts,
                ]
            )
            task_sha: Optional[str] = None
            if scope_rules:
                task_sha = digest(["task-scope/2", sorted(scope_rules), scoped_files, all_conflicts])
            return WorkspaceSnapshot(
                workspace_sha256=ws_sha,
                task_input_sha256=task_sha,
                repositories=repo_summaries,
                all_files=all_files,
                scoped_files=scoped_files,
                conflicts=all_conflicts,
            )

    raise RetryableError(
        "WORKSPACE_CHANGING",
        f"Git index or HEAD changed concurrently across {max_retries + 1} attempts; retry query.",
    )


def diff_against_manifest(current_files: Dict[str, str], recorded_files: Dict[str, str]) -> Dict[str, List[str]]:
    """Identify exact added, modified, and deleted paths relative to a verification receipt."""
    added = sorted(k for k in current_files if k not in recorded_files)
    deleted = sorted(k for k in recorded_files if k not in current_files)
    modified = sorted(
        k
        for k in current_files
        if k in recorded_files and current_files[k] != recorded_files[k]
    )
    return {"added": added, "modified": modified, "deleted": deleted}
