"""Fast incremental content-addressed workspace and task-scope fingerprinting + exact stale-file diffing."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath
import re
import shlex
from typing import Any, Dict, Iterable, List, Optional, Pattern, Sequence, Tuple

from .atomic import digest
from .cache import StateCache
from .errors import RetryableError, ValidationError
from .git_ops import last_commit_paths, list_changed_paths, list_repo_files, run_git
from .models import TaskRecord
from .store import ProjectStore


def _strip_leading_dot_slash(pat: str) -> str:
    norm = pat.strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def normalize_scope_pattern(
    pattern: str,
    default_repo: str = "default",
    known_repos: Optional[Iterable[str]] = None,
) -> Tuple[str, str]:
    """Parse an optional 'repo_id:glob' or plain 'glob' scope rule without breaking hidden paths."""
    raw = pattern.strip()
    if not raw:
        raise ValidationError("EMPTY_SCOPE_PATTERN", "Scope pattern cannot be empty.")
    repo_id = default_repo
    pat = raw
    if ":" in raw:
        cand_repo, _, cand_pat = raw.partition(":")
        cand_repo_clean = cand_repo.strip()
        if "/" not in cand_repo_clean and (
            known_repos is None or cand_repo_clean == "*" or cand_repo_clean in set(known_repos)
        ):
            repo_id = cand_repo_clean
            pat = cand_pat.strip()
    pat = _strip_leading_dot_slash(pat)
    if not pat:
        raise ValidationError("EMPTY_SCOPE_PATTERN", f"Scope pattern '{pattern}' has empty path.")
    p = PurePosixPath(pat)
    if p.is_absolute() or ".." in p.parts:
        raise ValidationError("INVALID_SCOPE_PATTERN", f"Scope pattern '{pattern}' cannot be absolute or contain '..'.")
    return repo_id, pat


@lru_cache(maxsize=512)
def _compile_glob_regex(norm: str) -> Pattern[str]:
    """Compile gitignore/glob-style path rule ('**', '*', '?', hidden dirs) into an exact regex."""
    i = 0
    n = len(norm)
    out: List[str] = ["^"]
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 3] == "/**" and i + 3 == n:
            out.append("(?:/.*)?")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def path_matches_rule(rel_path: str, pat: str) -> bool:
    """Match a POSIX relative path against directory prefix ('src/export/'), '**' glob, or exact path."""
    norm = _strip_leading_dot_slash(pat)
    if not norm or norm in ("**", "**/*"):
        return True
    if norm.endswith("/"):
        base = norm.rstrip("/")
        return rel_path == base or rel_path.startswith(base + "/")
    if any(ch in norm for ch in "*?["):
        return _compile_glob_regex(norm).match(rel_path) is not None
    # Bare directory or exact file
    return rel_path == norm or rel_path.startswith(norm + "/")


def matches_task_scope(
    repo_id: str,
    rel_path: str,
    scope_rules: Sequence[str],
    *,
    default_repo: str = "default",
    known_repos: Optional[Iterable[str]] = None,
) -> bool:
    if not scope_rules:
        return True
    for rule in scope_rules:
        r_id, pat = normalize_scope_pattern(rule, default_repo=default_repo, known_repos=known_repos)
        if r_id in ("*", repo_id) and path_matches_rule(rel_path, pat):
            return True
    return False


@dataclass(frozen=True)
class WorkspaceSnapshot:
    workspace_sha256: str
    task_input_sha256: Optional[str]
    repositories: Dict[str, Dict[str, Any]]
    # Qualified key "repo_id:rel_path" (or "rel_path" when single default repo) -> pure content signature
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


def selected_repos(
    store: ProjectStore, scope: Optional[Sequence[str]], required: Optional[Sequence[str]],
) -> List[str]:
    repos = store.repositories
    if not scope:
        return sorted(required or repos)
    default = "default" if "default" in repos else sorted(repos)[0]
    included = {normalize_scope_pattern(p, default, repos)[0] for p in scope}
    if "*" in included:
        return sorted(required or repos)
    if not included.issubset(set(required or repos)):
        raise ValidationError("SCOPE_REPO_CONFLICT", "Scope names a repository outside the task's authorized repositories.")
    return sorted(required or included)


def capture_workspace(
    store: ProjectStore,
    *,
    scope_rules: Optional[Sequence[str]] = None,
    required_repos: Optional[Sequence[str]] = None,
    max_retries: int = 2,
) -> WorkspaceSnapshot:
    """Scan physical working-tree contents via SQLite stat cache.

    Crucial invariant: `workspace_sha256` and `task_input_sha256` depend ONLY on physical file
    modes & content SHA-256s (plus gitlink commits and merge conflicts), NOT on Git index staging
    or HEAD commit SHAs. Running `git add` or `git commit` without modifying file bytes preserves
    receipt validity (`VALID_PASS`).
    """
    repos_map = store.repositories
    known_repo_ids = set(repos_map.keys())
    default_repo = "default" if "default" in repos_map else sorted(repos_map)[0]
    target_repos = selected_repos(store, scope_rules, required_repos)
    for rid in target_repos:
        if rid not in repos_map:
            raise ValidationError("UNKNOWN_REPO", f"Repository '{rid}' is not registered in .devstatus/config.json.")

    single_default = list(repos_map.keys()) == ["default"]

    for _attempt in range(max_retries + 1):
        before_guard = _index_guard_token(store, target_repos)
        repo_summaries: Dict[str, Dict[str, Any]] = {}
        all_files: Dict[str, str] = {}
        scoped_files: Dict[str, str] = {}
        all_conflicts: List[str] = []

        with StateCache(store.cache_db, memory_only=store.read_only) as cache:
            for rid in target_repos:
                root = repos_map[rid]
                listing = list_repo_files(root)
                prefix = "" if single_default else f"{rid}:"

                for c_path in sorted(listing.conflicts):
                    all_conflicts.append(f"{prefix}{c_path}")

                disk_candidates: List[str] = []
                repo_entries: Dict[str, str] = {}
                for rel, (mode, oid) in listing.tracked.items():
                    if mode == "160000":
                        sub_dir = root / rel
                        sub_head = run_git(sub_dir, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True) if sub_dir.is_dir() else None
                        dirty_sub = bool(run_git(sub_dir, "status", "--porcelain", allow_missing=True)) if sub_dir.is_dir() else False
                        actual_sub = sub_head.decode("ascii", errors="ignore").strip() if sub_head else oid
                        repo_entries[rel] = f"gitlink:{actual_sub}" + (":dirty" if dirty_sub else "")
                    else:
                        disk_candidates.append(rel)
                disk_candidates.extend(listing.untracked)

                hashed = cache.hash_files(str(root), root, disk_candidates)
                for rel in sorted(set(disk_candidates)):
                    if rel in hashed:
                        imode, sha = hashed[rel]
                        exec_bit = "x" if (imode & 0o100) else "f"
                        # Pure physical content signature: staging or committing identical bytes never alters this!
                        repo_entries[rel] = f"{exec_bit}:{sha}"

                for rel, sig in sorted(repo_entries.items()):
                    qkey = f"{prefix}{rel}"
                    all_files[qkey] = sig
                    if scope_rules and matches_task_scope(
                        rid,
                        rel,
                        scope_rules,
                        default_repo=default_repo,
                        known_repos=known_repo_ids,
                    ):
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
                    "workspace/3",
                    store.project_name,
                    [[rid, repo_summaries[rid]["worktree_digest"]] for rid in target_repos],
                    all_conflicts,
                ]
            )
            task_sha: Optional[str] = None
            if scope_rules:
                task_sha = digest(["task-scope/3", sorted(scope_rules), scoped_files, all_conflicts])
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


_CONFIG_INPUTS = ("config/**", "configs/**", "pyproject.toml", "pytest.ini", "setup.cfg",
                  "tox.ini", "requirements*.txt", "uv.lock", "poetry.lock", "package.json", "package-lock.json")


def extra_input_rules(store: ProjectStore, task: TaskRecord) -> Tuple[str, ...]:
    """Read-only dependencies never participate in claims, write checks or rewind."""
    patterns = set(task.verify_inputs)
    if task.scope:
        patterns.update("*:" + name for name in _CONFIG_INPUTS)
        try:
            tokens = shlex.split(task.verify_cmd or "")
        except ValueError:
            tokens = []
        for token in tokens:
            if token.startswith("-") or not token.endswith((".py", ".sh", ".js", ".rb", ".pl")):
                continue
            # Translate a literal script operand to the same qualified path as the scanner.
            script = store.workspace_root / token
            if ".." in script.parts or any(c in token for c in "*?[]:"):
                continue
            for rid, root in store.repositories.items():
                if script.is_relative_to(root):
                    patterns.add(f"{rid}:{script.relative_to(root).as_posix()}")
    return tuple(sorted(patterns))


def verification_manifest(
    store: ProjectStore, task: TaskRecord, snapshot: WorkspaceSnapshot,
) -> Tuple[str, Dict[str, str], List[str]]:
    """Bind declared inputs and detected dependencies to the existing scope fingerprint."""
    rules = extra_input_rules(store, task)
    files = dict(snapshot.scoped_files if task.scope else snapshot.all_files)
    repos = store.repositories
    single = list(repos) == ["default"]
    default = "default" if "default" in repos else sorted(repos)[0]
    missing = set(task.verify_inputs)
    for key in snapshot.all_files:
        if key in files and not missing:
            continue
        rid, name = ("default", key) if single else key.split(":", 1)
        if matches_task_scope(rid, name, rules, default_repo=default, known_repos=repos):
            files[key] = snapshot.all_files[key]
            for rule in tuple(missing):
                if matches_task_scope(rid, name, [rule], default_repo=default, known_repos=repos):
                    missing.remove(rule)
    base = snapshot.task_input_sha256 if task.scope else snapshot.workspace_sha256
    assert base is not None
    extras = {k: v for k, v in files.items() if task.scope and k not in snapshot.scoped_files}
    if extras or task.verify_inputs:
        base = digest(["verification-inputs/1", base, sorted(task.verify_inputs), extras])
    return base, files, sorted(missing)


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


def changed_paths_in_scope(
    store: ProjectStore, task: TaskRecord, *, limit: int = 40, include_last_commit: bool = True,
) -> List[str]:
    """In-scope paths the agent is working on, qualified like snapshot keys (used to recall failures elsewhere).

    Uses uncommitted changes first; if everything was already committed, falls back to the HEAD commit's files.
    """
    repos = store.repositories
    known = set(repos)
    default_repo = "default" if "default" in repos else sorted(repos)[0]
    single = list(repos) == ["default"]
    target = selected_repos(store, task.scope, task.repositories)

    def _collect(lister: Any) -> List[str]:
        found: List[str] = []
        for rid in target:
            for rel in lister(repos[rid]):
                if task.scope and not matches_task_scope(rid, rel, task.scope, default_repo=default_repo, known_repos=known):
                    continue
                found.append(rel if single else f"{rid}:{rel}")
                if len(found) >= limit:
                    return found
        return found

    pending = _collect(list_changed_paths)
    return pending or (_collect(last_commit_paths) if include_last_commit else [])
