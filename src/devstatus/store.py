"""Shared repository contracts and private, checkout-bound handoff storage."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from .atomic import digest, atomic_write_bytes, atomic_write_json, file_lock, load_json_file, parse_timestamp, validate_id
from .errors import BlockedError, ValidationError
from .policy import permitted, relative_to_root, require_access
from .git_ops import GitInfo, discover_git_info

CONFIG_SCHEMA = "devstatus-config/2"
CONTROLS_SCHEMA = "devstatus-controls/2"
_BRANCH_TASK_RE = re.compile(r"(?:^|/)(?P<id>[A-Za-z]{1,12}-\d+|[Tt]\d+)(?:[-_/]|$)")


@dataclass(frozen=True)
class ProjectStore:
    workspace_root: Path
    contract_dir: Path       # private records or team .devstatus contracts
    runtime_dir: Path        # private runtime or shared local team runtime
    git_info: Optional[GitInfo]
    config: Dict[str, Any]
    read_only: bool = False
    personal: bool = False

    @property
    def mode(self) -> str:
        return "personal" if self.personal else "team"

    def require_team(self, operation: str) -> None:
        if self.personal:
            raise BlockedError("TEAM_ONLY", f"{operation} requires shared repository state. Personal records stay local.")

    @property
    def project_name(self) -> str:
        return str(self.config["project"])

    @property
    def worktree_id(self) -> str:
        """Canonical absolute path of the current worktree / checkout."""
        if self.git_info is not None:
            return str(self.git_info.toplevel)
        return str(self.workspace_root)

    @property
    def current_branch(self) -> Optional[str]:
        return self.git_info.branch if self.git_info else None

    @property
    def repositories(self) -> Dict[str, Path]:
        repos: Dict[str, Path] = {}
        for repo_id, entry in self.config["repositories"].items():
            rel = entry["root"]
            target = self.workspace_root if rel == "." else (self.workspace_root / rel).resolve()
            repos[repo_id] = target
        return repos

    def require_task_source(self, task_id: str, path: Path) -> None:
        """Check the project boundary before reading source documents or evidence."""
        from_root = path.resolve()
        require_access(from_root)
        if self.workspace_root not in from_root.parents or ".git" in from_root.relative_to(self.workspace_root).parts:
            raise BlockedError("OUTSIDE_WORKSPACE_READ", "Source must be inside the authorized workspace.")
        if self.task_dir(task_id) in from_root.parents:
            return
        task = load_json_file(self.task_file(task_id))[0]
        repos = self.repositories
        allowed = task.get("repositories") or repos.keys()
        if not any(repos.get(rid) in from_root.parents for rid in allowed):
            raise BlockedError("READ_NOT_AUTHORIZED", "The task has no read access to this repository.")

    def task_dir(self, task_id: str) -> Path:
        validate_id(task_id, "task_id")
        return self.contract_dir / "tasks" / task_id

    def task_file(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "task.json"

    def receipt_file(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "receipt.json"

    def decisions_file(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "decisions.jsonl"

    def specs_dir(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "specs"

    def journal_dir(self, task_id: str) -> Path:
        """Git-tracked journal: one immutable file per event, .devstatus/tasks/<ID>/journal/<event_id>.json."""
        return self.task_dir(task_id) / "journal"

    def legacy_journal_dir(self, task_id: str) -> Path:
        """Pre-0.3 machine-local journal location, migrated on first access."""
        validate_id(task_id, "task_id")
        return self.runtime_dir / "journals" / task_id

    def journal_cache_dir(self, task_id: str) -> Path:
        """Machine-local replay snapshot cache (never committed)."""
        validate_id(task_id, "task_id")
        return self.runtime_dir / "journal-cache" / task_id

    def journal_mirror_dir(self, task_id: str) -> Path:
        """Machine-local copy of every event written on this machine (shared by all local worktrees)."""
        validate_id(task_id, "task_id")
        return self.runtime_dir / "journal-events" / task_id

    @property
    def journal_writer_id(self) -> str:
        """Stable random writer ID for this worktree, persisted in the worktree-shared runtime registry."""
        return resolve_writer_id(self)

    def logs_dir(self, task_id: str) -> Path:
        validate_id(task_id, "task_id")
        return self.runtime_dir / "logs" / task_id

    @property
    def claims_file(self) -> Path:
        return self.runtime_dir / "claims.json"

    @property
    def claims_lock(self) -> Path:
        return self.runtime_dir / "claims.lock"

    @property
    def controls_file(self) -> Path:
        """Worktree-shared live control overlay so `task pause` stops agents across all local worktrees in 0ms."""
        return self.runtime_dir / "controls.json"

    @property
    def controls_lock(self) -> Path:
        return self.runtime_dir / "controls.lock"

    @property
    def cache_db(self) -> Path:
        return self.runtime_dir / "state.sqlite"

    def list_task_ids(self) -> List[str]:
        tasks_root = self.contract_dir / "tasks"
        if not tasks_root.is_dir():
            return []
        return sorted(
            child.name
            for child in tasks_root.iterdir()
            if child.is_dir() and (child / "task.json").is_file()
        )


def resolve_writer_id(store: ProjectStore) -> str:
    """Return (creating on first use) the journal writer ID bound to this worktree path."""
    registry = store.runtime_dir / "writers.json"
    key = store.worktree_id
    if registry.is_file():
        try:
            doc, _ = load_json_file(registry)
            known = doc.get("writers", {})
            if isinstance(known, dict) and isinstance(known.get(key), str):
                return validate_id(known[key], "writer")
        except Exception:
            pass
    with file_lock(store.runtime_dir / "writers.lock", exclusive=True):
        writers: Dict[str, str] = {}
        if registry.is_file():
            try:
                doc, _ = load_json_file(registry)
                raw = doc.get("writers", {})
                if isinstance(raw, dict):
                    writers = {str(k): str(v) for k, v in raw.items()}
            except Exception:
                writers = {}
        if key not in writers:
            writers[key] = f"w-{secrets.token_hex(5)}"
            atomic_write_json(registry, {"schema": "devstatus-writers/1", "writers": writers}, pretty=True, mode=0o600)
        return validate_id(writers[key], "writer")


def read_shared_controls(store: ProjectStore) -> Dict[str, Dict[str, Any]]:
    if not store.controls_file.is_file():
        return {}
    try:
        doc, _ = load_json_file(store.controls_file)
        controls = doc.get("controls", {})
        if not isinstance(controls, dict) or any(not isinstance(v, dict) for v in controls.values()):
            raise BlockedError("CONTROL_UNAVAILABLE", "Malformed shared task controls.")
        return {str(k): v for k, v in controls.items() if isinstance(v, dict)}
    except (OSError, ValidationError) as exc:
        raise BlockedError("CONTROL_UNAVAILABLE", "Cannot verify the shared pause state.") from exc


def write_shared_control(store: ProjectStore, task_id: str, control: Dict[str, Any]) -> None:
    """Persist live control transition in <git-common-dir>/devstatus/controls.json under lock."""
    with file_lock(store.controls_lock, exclusive=True):
        controls = read_shared_controls(store)
        controls[task_id] = dict(control)
        atomic_write_json(
            store.controls_file,
            {"schema": CONTROLS_SCHEMA, "controls": controls},
            pretty=True,
            mode=0o600,
        )


def resolve_effective_control(
    store: ProjectStore,
    task_id: str,
    file_control: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge worktree-local task.json control with shared runtime controls.json (newest updated_at wins)."""
    shared = read_shared_controls(store).get(task_id)
    if not isinstance(shared, dict) or "state" not in shared or "updated_at" not in shared:
        return file_control
    try:
        file_ts = parse_timestamp(str(file_control.get("updated_at", "")))
        shared_ts = parse_timestamp(str(shared["updated_at"]))
        if shared_ts >= file_ts:
            return dict(shared)
    except Exception:
        pass
    return file_control


def find_contract_root(start_dir: Path) -> Optional[Path]:
    cur = start_dir.resolve()
    for candidate in (cur, *cur.parents):
        if not permitted(candidate):
            break
        marker = candidate / ".devstatus"
        if marker.is_symlink() or (marker / "config.json").is_symlink():
            raise BlockedError("UNSAFE_TEAM_LINK", "Project configuration must not be a symbolic link.")
        if (marker / "config.json").is_file():
            return candidate
    return None


def _default_config(project_name: str, repositories: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    repo_map = repositories or {"default": "."}
    return {
        "schema": CONFIG_SCHEMA,
        "project": validate_id(project_name, "project"),
        "repositories": {validate_id(k, "repo_id"): {"root": v} for k, v in sorted(repo_map.items())},
    }


def _validate_config(cfg: Dict[str, Any], workspace_root: Path) -> Dict[str, Any]:
    if cfg.get("schema") != CONFIG_SCHEMA:
        raise ValidationError("UNSUPPORTED_CONFIG_SCHEMA", f"Unsupported config schema: {cfg.get('schema')}")
    validate_id(str(cfg.get("project", "")), "project")
    repos = cfg.get("repositories")
    if not isinstance(repos, dict) or not repos:
        raise ValidationError("INVALID_REPOSITORIES", "Config must declare at least one repository.")
    roots: List[Path] = []
    for repo_id, spec in repos.items():
        validate_id(repo_id, "repo_id")
        if not isinstance(spec, dict) or not isinstance(spec.get("root"), str):
            raise ValidationError("INVALID_REPO_ENTRY", f"Repository '{repo_id}' must declare a string 'root'.")
        raw_root = spec["root"]
        p = Path(raw_root)
        if p.is_absolute() or ".." in p.parts:
            raise ValidationError("OUTSIDE_WORKSPACE", f"Repository '{repo_id}' root must be workspace-relative.")
        target = workspace_root if raw_root == "." else (workspace_root / p).resolve()
        # A portfolio shares a task index. Do not inject any of it if the
        # host excludes a member. Use independent roots for independent access.
        require_access(target, tree=True)
        if target != workspace_root and workspace_root not in target.parents:
            raise ValidationError("OUTSIDE_WORKSPACE", f"Repository '{repo_id}' escapes workspace root.")
        if any(target == prior or target in prior.parents or prior in target.parents for prior in roots):
            raise BlockedError("OVERLAPPING_REPOSITORIES", "Register disjoint repository roots to keep task access separate.")
        roots.append(target)
    return cfg


def _applicable_contract(start_dir: Path, info: Optional[GitInfo]) -> Optional[Path]:
    """An independent nested checkout only belongs to a portfolio that registered it."""
    root = find_contract_root(start_dir)
    if root is not None and info is not None and root in info.toplevel.parents:
        require_access(root / ".devstatus", tree=True)
        cfg, _ = load_json_file(root / ".devstatus" / "config.json")
        _validate_config(cfg, root)
        if not any((root / entry["root"]).resolve() == info.toplevel for entry in cfg["repositories"].values()):
            return None
    return root


def _resolve_runtime_dir(workspace_root: Path, git_info: Optional[GitInfo]) -> Path:
    # Share <git-common-dir>/devstatus whenever workspace_root lives inside a Git repository/worktree.
    # Compare by file identity: a checkout opened as `/Repo` on a case-insensitive volume must not get a
    # runtime directory of its own and miss the shared pause and claim state.
    rel = relative_to_root(workspace_root, git_info.toplevel) if git_info is not None else None
    if git_info is not None and rel is not None:
        if not rel.parts:
            return git_info.common_dir / "devstatus"
        return git_info.common_dir / "devstatus" / "subprojects" / rel.as_posix().replace("/", "__")
    return workspace_root / ".devstatus" / "local"


def _identity(directory: Path) -> List[Any]:
    st = directory.stat()
    return [str(directory), st.st_dev, st.st_ino, getattr(st, "st_birthtime", None)]


def _private_dirs(info: GitInfo) -> Tuple[Path, Path]:
    """Keep personal data out of worktrees, Git admin directories and other clones."""
    home = Path(os.environ.get("DEVSTATUS_HOME", str(Path.home() / ".local/state/devstatus"))).expanduser()
    if not home.is_absolute() or ".." in home.parts or home.is_symlink():
        raise ValidationError("INVALID_STATE_HOME", "Use an absolute, dedicated DevStatus directory outside Git.")
    home = home.resolve()
    for folder in (home, *home.parents):
        if folder in (info.toplevel, info.git_dir, info.common_dir) or (folder / ".git").exists():
            raise BlockedError("STATE_IN_REPOSITORY", "Choose a private state directory outside Git repositories.")
    project = digest(["personal/1", _identity(info.common_dir)])
    ref = ["branch", info.branch] if info.branch else ["detached", info.head_sha or "unborn"]
    checkout = digest([_identity(info.toplevel), _identity(info.git_dir), ref])
    base = home / "projects" / project
    return home, base / checkout


def _reject_links(root: Path) -> None:
    """A private record or runtime subdirectory must never redirect a write into the project."""
    def failed(error: OSError) -> None:
        raise BlockedError("PRIVATE_STATE_UNAVAILABLE", "Cannot inspect private storage.") from error

    for directory, subdirs, files in os.walk(root, onerror=failed):
        if any((Path(directory) / name).is_symlink() for name in subdirs + files):
            raise BlockedError("UNSAFE_STATE_LINK", "Personal state must not contain symbolic links.")


def _personal_store(info: GitInfo, *, create: bool = False, project_name: Optional[str] = None,
                    read_only: bool = False) -> Optional[Tuple[ProjectStore, bool]]:
    marker = info.toplevel / ".devstatus"
    if marker.exists() or marker.is_symlink():
        raise BlockedError("INCOMPLETE_TEAM_CONFIG", "Review existing .devstatus contents before choosing storage.")
    home, base = _private_dirs(info)
    if base.resolve() != base or base.is_symlink():
        raise BlockedError("UNSAFE_STATE_LINK", "Personal storage cannot follow project links.")
    if not create and not base.exists():
        return None
    if create:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not home.is_dir() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        raise BlockedError("INSECURE_STATE_HOME", "Use a private DevStatus directory owned by you with mode 0700.")
    if base.exists():
        _reject_links(base)
    contract = base / "contracts"
    runtime = base / "runtime"
    config = contract / "config.json"
    created = False
    if create:
        with file_lock(runtime / "init.lock", exclusive=True):
            if not config.exists():
                name = re.sub(r"[^A-Za-z0-9_.-]+", "-", info.toplevel.name).strip("-") or "project"
                if not name[0].isalnum():
                    name = "p-" + name
                cfg = _default_config(project_name or name, None)
                cfg.update(mode="personal", binding=base.name)
                _validate_config(cfg, info.toplevel)
                atomic_write_json(config, cfg, mode=0o600)
                created = True
    if not config.is_file():
        raise BlockedError("PRIVATE_STATE_UNAVAILABLE", "Private configuration is missing. Review the local data.")
    cfg, _ = load_json_file(config)
    if (cfg.get("mode") != "personal" or cfg.get("binding") != base.name
            or cfg.get("repositories") != {"default": {"root": "."}}):
        raise BlockedError("PRIVATE_STATE_MISMATCH", "Personal state does not match this checkout.")
    _validate_config(cfg, info.toplevel)
    return ProjectStore(info.toplevel, contract, runtime, info, cfg, read_only, personal=True), created


def init_personal(start_dir: Path, project_name: Optional[str] = None) -> Tuple[ProjectStore, bool]:
    """Default for the CLI. Existing shared contracts take precedence without being rewritten."""
    require_access(start_dir)
    info = discover_git_info(start_dir)
    if _applicable_contract(start_dir, info) is not None:
        return open_store(start_dir, read_only=True), False
    if info is None:
        raise ValidationError("NOT_A_GIT_REPO", "Run inside a Git repository, or use init --team --repo ID=PATH.")
    require_access(info.toplevel, tree=True)
    result = _personal_store(info, create=True, project_name=project_name)
    assert result is not None
    return result


def init_store(
    start_dir: Path,
    *,
    project_name: Optional[str] = None,
    repositories: Optional[Dict[str, str]] = None,
    standalone: bool = False,
) -> Tuple[ProjectStore, bool]:
    """Initialize .devstatus/ in a single Git repo or multi-repo workspace root. Idempotent."""
    require_access(start_dir)
    git_info = discover_git_info(start_dir)
    if git_info:
        require_access(git_info.toplevel, tree=True)
    existing_root = _applicable_contract(start_dir, git_info)
    if standalone and existing_root is not None:
        raise BlockedError("WORKSPACE_EXISTS", "A standalone checkout cannot inherit an existing workspace.")
    if existing_root is not None:
        workspace_root = existing_root
    elif repositories is not None:
        workspace_root = start_dir.resolve()
    elif git_info is not None:
        workspace_root = git_info.toplevel
    else:
        raise ValidationError(
            "NOT_A_GIT_REPO",
            f"No Git repository found at {start_dir}. Run `git init` first or pass `--repo id=path` for a multi-repo root.",
        )

    if git_info is None or git_info.toplevel != workspace_root:
        git_info = discover_git_info(workspace_root)

    contract_dir = workspace_root / ".devstatus"
    cfg_path = contract_dir / "config.json"
    require_access(contract_dir, tree=True)
    with file_lock(_resolve_runtime_dir(workspace_root, git_info) / "init.lock", exclusive=True):
        created = not cfg_path.is_file()
        _configure(cfg_path, workspace_root, project_name, repositories)
        cfg, _ = load_json_file(cfg_path)
    runtime_dir = _resolve_runtime_dir(workspace_root, git_info)
    return ProjectStore(workspace_root, contract_dir, runtime_dir, git_info, cfg), created


def _configure(
    cfg_path: Path, workspace_root: Path, project_name: Optional[str], repositories: Optional[Dict[str, str]],
) -> None:
    contract_dir = cfg_path.parent
    if cfg_path.is_file():
        cfg, _ = load_json_file(cfg_path)
        _validate_config(cfg, workspace_root)
        if repositories:
            for repo_id, rel in repositories.items():
                cfg["repositories"][validate_id(repo_id, "repo_id")] = {"root": rel}
            _validate_config(cfg, workspace_root)
            atomic_write_json(cfg_path, cfg)
    else:
        raw_name = project_name or re.sub(r"[^A-Za-z0-9_.-]+", "-", workspace_root.name).strip("-") or "project"
        if not raw_name[0].isalnum():
            raw_name = "p-" + raw_name
        cfg = _default_config(raw_name, repositories)
        _validate_config(cfg, workspace_root)
        atomic_write_json(cfg_path, cfg)

    gitignore_path = contract_dir / ".gitignore"
    if not gitignore_path.is_file():
        atomic_write_bytes(gitignore_path, b"# Local runtime state never committed to Git\n/local/\n*.lock\n.pending-*\n")


def open_store(start_dir: Path, *, auto_discover_single_repo: bool = False, read_only: bool = False) -> ProjectStore:
    """Open an initialized ProjectStore, or optionally operate zero-config on a Git repo."""
    require_access(start_dir)
    git_info = discover_git_info(start_dir)
    if git_info:
        require_access(git_info.toplevel, tree=True)
    contract_root = _applicable_contract(start_dir, git_info)

    if contract_root is not None:
        workspace_root = contract_root
        if git_info is None or git_info.toplevel != workspace_root:
            git_info = discover_git_info(workspace_root)
        require_access(workspace_root / ".devstatus", tree=True)
        cfg, _ = load_json_file(workspace_root / ".devstatus" / "config.json")
        _validate_config(cfg, workspace_root)
    elif git_info is not None and not auto_discover_single_repo:
        local = _personal_store(git_info, read_only=read_only)
        if local is None:
            raise ValidationError("NOT_INITIALIZED", "No handoff for this checkout and branch. Ask the owner to run devstatus init.")
        return local[0]
    elif auto_discover_single_repo and git_info is not None:
        workspace_root = git_info.toplevel
        raw_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", workspace_root.name).strip("-") or "project"
        if not raw_name[0].isalnum():
            raw_name = "p-" + raw_name
        cfg = _default_config(raw_name)
    else:
        raise ValidationError(
            "NOT_INITIALIZED",
            "DevStatus is not initialized in this workspace. Run `devstatus init` first.",
        )

    contract_dir = workspace_root / ".devstatus"
    runtime_dir = _resolve_runtime_dir(workspace_root, git_info)
    return ProjectStore(
        workspace_root=workspace_root,
        contract_dir=contract_dir,
        runtime_dir=runtime_dir,
        git_info=git_info,
        config=cfg,
        read_only=read_only,
    )


def infer_task_id(store: ProjectStore, explicit_task: Optional[str] = None) -> str:
    """Resolve task ID from explicit arg -> active worktree claim -> branch name -> sole open task."""
    if explicit_task:
        return validate_id(explicit_task, "task_id")

    known = set(store.list_task_ids())
    if not known:
        raise ValidationError("NO_TASKS", "No tasks exist yet. Create one with `devstatus task new <ID> <TITLE>`.")

    # 1. Check active claim for this worktree
    if store.claims_file.is_file():
        try:
            claims_doc, _ = load_json_file(store.claims_file)
            wt = store.worktree_id
            raw_claims = claims_doc.get("claims")
            if isinstance(raw_claims, dict):
                claimed = [
                    str(tid)
                    for tid, info in raw_claims.items()
                    if isinstance(info, dict) and info.get("worktree") == wt and tid in known
                ]
                if len(claimed) == 1:
                    return claimed[0]
        except Exception:
            pass

    # 2. Check current Git branch name (e.g. feat/T-01-csv-export)
    branch = store.current_branch
    if branch:
        lower_map = {t.lower(): t for t in known}
        matches = [
            tid
            for tid in known
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(tid) + r"(?![A-Za-z0-9])", branch, re.IGNORECASE)
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise ValidationError("TASK_ID_REQUIRED", "Multiple task IDs match this branch. Select a task explicitly.")
        m = _BRANCH_TASK_RE.search(branch)
        if m and m.group("id").lower() in lower_map:
            return lower_map[m.group("id").lower()]

    # 3. Sole non-closed task in the project (incorporating cross-worktree live controls!)
    if len(known) == 1:
        return next(iter(known))

    active_ids: List[str] = []
    for tid in sorted(known):
        try:
            t_doc, _ = load_json_file(store.task_file(tid))
            eff_ctrl = resolve_effective_control(store, tid, t_doc.get("control", {}))
            if eff_ctrl.get("state") != "CLOSED":
                active_ids.append(tid)
        except Exception:
            continue
    if len(active_ids) == 1:
        return active_ids[0]

    raise ValidationError(
        "TASK_ID_REQUIRED",
        f"Multiple tasks present ({', '.join(sorted(known))}). Specify the task ID or run `devstatus task claim <ID>`.",
        details={"available_tasks": sorted(known)},
    )
