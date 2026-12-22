"""Side-by-side rehearsal for the legacy protected DevStatus checkout.

The original remains authoritative. A dedicated, independent candidate is
frozen before importing data. Only the rehearsal target is ever modified.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional

from .atomic import atomic_write_bytes, atomic_write_json, digest, file_lock, load_json_file, now_utc_iso, sha256_bytes
from .errors import BlockedError
from .git_ops import run_git
from .policy import require_access, require_human
from .store import find_contract_root, init_store, open_store
from .tasks import create_task, load_task, set_task_control

_HOOKS = ("pre-commit", "pre-merge-commit", "prepare-commit-msg", "pre-push")
_DENY = b"#!/bin/sh\necho 'DevStatus migration rehearsal: commit and transport disabled' >&2\nexit 2\n"
_LOCKDOWN = {"core.hooksPath": ".git/devstatus/frozen-hooks", "protocol.allow": "never",
             "protocol.https.allow": "never", "pull.ff": "only"}
_ORIGIN = "https://github.com/KZDWang/ProjectManagement.git"


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise BlockedError("MIGRATION_BLOCKED", message)


def _git(root: Path, *args: str) -> str:
    return (run_git(root, *args) or b"").decode().strip()


def _setting(root: Path, key: str) -> str:
    return (run_git(root, "config", "--get-all", key, allow_missing=True) or b"").decode().strip()


def _regular(path: Path) -> bytes:
    _require(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1,
             f"Expected an independent regular file: {path.name}")
    return path.read_bytes()


def _identity(root: Path) -> str:
    require_access(root, tree=True)
    dot = root / ".git"
    _require(dot.is_dir() and dot.resolve() == dot, "An independent Git checkout is required.")
    for name in ("worktrees", "commondir", "objects/info/alternates", "MERGE_HEAD", "rebase-merge", "rebase-apply"):
        _require(not (dot / name).exists(), "Shared Git metadata or unfinished operation.")
    _regular(dot / "config")
    _require(_git(root, "rev-parse", "--show-toplevel") == str(root), "Wrong Git root.")
    _require(_git(root, "symbolic-ref", "--short", "HEAD") == "main", "Only the reviewed main branch can migrate.")
    _require(_git(root, "remote") == "origin" and _git(root, "remote", "get-url", "--all", "origin") == _ORIGIN
             and _git(root, "remote", "get-url", "--push", "--all", "origin") == _ORIGIN, "Unexpected remote.")
    return _git(root, "rev-parse", "HEAD")


def _legacy(root: Path) -> Dict[str, Any]:
    head = _identity(root)
    dot = root / ".git"
    _require(not (dot / "devstatus-task.json").exists(), "Finish the old task before migration.")
    _require(not _git(root, "status", "--porcelain", "--untracked-files=all"), "Source has unclaimed changes.")
    _require(_setting(root, "devstatus.root") == str(root), "Legacy root binding mismatch.")
    _require(_setting(root, "core.hooksPath") == ".git/devstatus-hooks", "Legacy hooks not active.")
    for key in ("protocol.allow", "protocol.https.allow"):
        _require(_setting(root, key) == "never", "Legacy transport restrictions missing.")
    guard = _regular(root / "repo")
    for hook in _HOOKS:
        path = dot / "devstatus-hooks" / hook
        _require(_regular(path) == guard and bool(path.stat().st_mode & 0o100), "Stale legacy hook.")
    baseline = load_json_file(dot / "devstatus-files.json")[0]
    tracked = set(_git(root, "ls-files", "-z").rstrip("\0").split("\0"))
    _require(set(baseline) == tracked, "Legacy inventory differs from the tracked paths.")
    for name, expected in baseline.items():
        src = root / name
        _require(expected == [src.stat().st_mode, sha256_bytes(_regular(src))], "Legacy baseline is stale.")
    binding = load_json_file(root / "binding.json")[0]
    _require(binding == {"project": "devstatus", "change": "DS-01"}, "Unknown product binding.")
    local = root / ".local"
    _require(not local.is_symlink(), "Linked legacy storage.")
    records: Dict[str, str] = {}
    for item in local.rglob("*"):
        _require(not item.is_symlink(), "Linked legacy record.")
        if not item.is_dir():
            records[item.relative_to(root).as_posix()] = sha256_bytes(_regular(item))
    state = "UNKNOWN"
    if ".local/DS-01.json" in records:
        record = load_json_file(local / "DS-01.json")[0]
        _require(all(record.get(k) == v for k, v in binding.items()), "Legacy record identity mismatch.")
        state = record.get("decision", {}).get("state", "UNKNOWN")
    return {"source": str(root), "head": head, "files": records, "state": state, "baseline": digest(baseline),
            "config": sha256_bytes(_regular(dot / "config")), "hooks": sha256_bytes(guard)}


def _target(root: Path) -> Dict[str, Any]:
    head = _identity(root)
    _require(not _git(root, "status", "--porcelain", "--untracked-files=all"), "Candidate must be clean.")
    _require(find_contract_root(root) is None, "Candidate must be outside existing DevStatus workspaces.")
    _require(not _setting(root, "core.hooksPath"), "An existing hook policy cannot be replaced.")
    _require(not any(not f.name.endswith(".sample") for f in (root / ".git/hooks").glob("*")),
             "Candidate contains custom hooks.")
    for path in (root / ".devstatus", root / ".git/devstatus", root / ".local"):
        _require(not path.exists() and not path.is_symlink(), "Use an unused rehearsal checkout.")
    return {"target": str(root), "head": head, "config": sha256_bytes(_regular(root / ".git/config"))}


def _freeze(root: Path, runtime: Path) -> None:
    for hook in _HOOKS:
        atomic_write_bytes(runtime / "frozen-hooks" / hook, _DENY, mode=0o700)
    for name, value in _LOCKDOWN.items():
        _git(root, "config", "--local", "--replace-all", name, value)


def _audit(root: Path, manifest: Dict[str, Any]) -> None:
    runtime = root / ".git/devstatus"
    _require(_identity(root) == manifest["candidate"]["head"], "Candidate revision changed.")
    _require(all(_setting(root, name) == value for name, value in _LOCKDOWN.items()), "Protection settings changed.")
    for hook in _HOOKS:
        path = runtime / "frozen-hooks" / hook
        _require(_regular(path) == _DENY and bool(path.stat().st_mode & 0o100), "Candidate hook changed.")
    for name, sha in manifest["legacy"]["files"].items():
        _require(name.startswith(".local/") and ".." not in Path(name).parts, "Invalid backup path.")
        _require(sha256_bytes(_regular(runtime / "backup" / name)) == sha, "Backup verification failed.")
    _require(not _git(root, "diff", "HEAD", "--name-only"), "Candidate code changed.")
    pending = _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    _require(all(not p or p.startswith(".devstatus/") for p in pending), "Foreign file in the candidate.")
    store = open_store(root)
    _require(store.workspace_root == root and store.contract_dir == root / ".devstatus" and store.runtime_dir == runtime,
             "Candidate contract or runtime is outside the isolated checkout.")
    _require(load_task(store, "DS-01").control.state == "PAUSED", "Candidate is no longer paused.")
    _require(manifest["status"] == "STAGED", "Rehearsal is not active.")


def _stage(source: Path, target: Path, approval: Optional[str], plan: Dict[str, Any]) -> Dict[str, Any]:
    _require(approval == digest(plan), "Approval does not match the reviewed inventory and candidate.")
    runtime = target / ".git/devstatus"
    with file_lock(runtime / "migration.lock", exclusive=True):
        manifest = {**plan, "status": "STAGING", "at": now_utc_iso()}
        marker = runtime / "migration.json"
        _require(not marker.exists(), "Candidate already staged.")
        atomic_write_json(marker, manifest, mode=0o600)
        _freeze(target, runtime)
        for name, sha in plan["legacy"]["files"].items():
            raw = _regular(source / name)
            _require(sha256_bytes(raw) == sha, "Record changed during backup.")
            atomic_write_bytes(runtime / "backup" / name, raw, mode=0o600)
        store, _ = init_store(target, project_name="devstatus", standalone=True)
        create_task(store, "DS-01", "Legacy task awaiting review")
        set_task_control(store, "DS-01", "PAUSED", reason="Migration rehearsal. No authorization transferred.")
        _require(load_task(store, "DS-01").control.state == "PAUSED", "Pause not preserved.")
        _require(_legacy(source) == plan["legacy"], "Original changed during staging.")
        manifest["status"] = "STAGED"
        _audit(target, manifest)
        atomic_write_json(marker, manifest, mode=0o600)
        return {"status": "STAGED", "task": "PAUSED", "records": len(plan["legacy"]["files"]),
                "commit": "DENIED", "release": "DENIED"}


def cmd_migration(args: argparse.Namespace, cwd: Path) -> int:
    require_human("migration")
    source = cwd.resolve()
    target = Path(args.target).resolve()
    _require(source != target and source not in target.parents and target not in source.parents,
             "Choose two separate checkouts.")
    legacy = _legacy(source)
    result: Dict[str, Any]
    if args.action in ("plan", "stage"):
        plan = {"legacy": legacy, "candidate": _target(target)}
        if args.action == "plan":
            result = {"approval": digest(plan), "inventory": plan, "operation": "ISOLATED_REHEARSAL"}
        else:
            result = _stage(source, target, args.approve, plan)
    else:
        _identity(target)
        marker = target / ".git/devstatus/migration.json"
        _regular(marker)
        with file_lock(marker.parent / "migration.lock", exclusive=True):
            manifest = load_json_file(marker)[0]
            _require(manifest["candidate"]["target"] == str(target) and legacy == manifest["legacy"],
                     "Original or rehearsal identity changed. Keep both workspaces frozen.")
            if args.action == "rollback":
                # Never re-enable transport on a discarded candidate or reset user files.
                _freeze(target, marker.parent)
                manifest.update(status="ROLLED_BACK", rolled_back_at=now_utc_iso())
                atomic_write_json(marker, manifest, mode=0o600)
                result = {"status": "ROLLED_BACK", "use": str(source), "head": legacy["head"], "original_verified": True}
            else:
                _audit(target, manifest)
                result = {"status": "STAGED", "backup_verified": True, "original_verified": True}
    print(json.dumps(result, indent=2))
    return 0
