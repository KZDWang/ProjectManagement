"""Deterministic pre-tool write guard and turn-completion gate."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .errors import BlockedError
from .journal import TaskJournal
from .specs import inspect_specs
from .store import ProjectStore
from .tasks import get_claims, load_task, unmet_dependencies
from .verify import evaluate_receipt
from .workspace import capture_workspace, matches_task_scope


def _locate_repo_for_path(store: ProjectStore, resolved: Path) -> Optional[Tuple[str, str]]:
    """Return (repo_id, rel_posix_path) if `resolved` falls inside one of the workspace repositories."""
    for rid, r_root in store.repositories.items():
        if resolved == r_root or r_root in resolved.parents:
            return rid, resolved.relative_to(r_root).as_posix()
    return None


def check_write_guard(
    store: ProjectStore,
    task_id: Optional[str],
    target_path: str,
    *,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate whether an agent is permitted to edit/write `target_path` right now."""
    anchor = (base_dir or store.workspace_root).resolve()
    resolved = (anchor / target_path).resolve() if not Path(target_path).is_absolute() else Path(target_path).resolve()

    # 1. Always block direct agent edits to .devstatus/**, runtime_dir/**, and .claude/settings.json
    if (
        resolved == store.contract_dir
        or store.contract_dir in resolved.parents
        or resolved == store.runtime_dir
        or store.runtime_dir in resolved.parents
    ):
        raise BlockedError(
            "FORGED_EVIDENCE_BLOCKED",
            f"Direct edits to DevStatus state file '{resolved.name}' are forbidden. Use `devstatus` CLI subcommands.",
        )

    claude_settings = (store.workspace_root / ".claude" / "settings.json").resolve()
    if resolved == claude_settings:
        raise BlockedError(
            "HOOK_TAMPER_BLOCKED",
            "Direct edits to `.claude/settings.json` hook guardrails are blocked during active tasks.",
        )

    # 2. Enforce workspace containment
    repo_loc = _locate_repo_for_path(store, resolved)
    if repo_loc is None and store.workspace_root not in resolved.parents and resolved != store.workspace_root:
        raise BlockedError(
            "OUTSIDE_WORKSPACE_WRITE",
            f"Blocked write outside workspace '{store.workspace_root}': {resolved}",
        )

    # 3. Global cross-worktree claim check — runs even when `task_id` is None!
    claims = get_claims(store)
    repos = store.repositories
    known_repos = set(repos.keys())
    default_repo = "default" if "default" in repos else sorted(repos)[0]

    if repo_loc is not None:
        hit_rid, hit_rel = repo_loc
        for claimed_tid, claim_info in claims.items():
            if claim_info.worktree == store.worktree_id:
                continue
            if not claim_info.scope or matches_task_scope(
                hit_rid,
                hit_rel,
                claim_info.scope,
                default_repo=default_repo,
                known_repos=known_repos,
            ):
                raise BlockedError(
                    "CLAIMED_BY_OTHER_WORKTREE",
                    f"Blocked write to '{hit_rel}': path is locked by task '{claimed_tid}' "
                    f"claimed in worktree '{claim_info.worktree}' (owner: {claim_info.owner}).",
                    details={"conflicting_task": claimed_tid, "claim": claim_info.to_dict()},
                )

    if task_id is None:
        return {"allowed": True, "reason": "No active task bound; no foreign worktree claim matched."}

    # 4. Task-specific control, dependency, limit, and scope checks
    task = load_task(store, task_id)
    if task.control.state == "PAUSED":
        raise BlockedError(
            "TASK_PAUSED",
            f"Blocked write to '{target_path}': task '{task_id}' is PAUSED by {task.control.by} ({task.control.reason}).",
        )
    if task.control.state == "CLOSED":
        raise BlockedError(
            "TASK_CLOSED",
            f"Blocked write to '{target_path}': task '{task_id}' is CLOSED. Reopen or switch tasks first.",
        )

    own_claim = claims.get(task_id)
    if own_claim is not None and own_claim.worktree != store.worktree_id:
        raise BlockedError(
            "CLAIMED_BY_OTHER_WORKTREE",
            f"Blocked write: task '{task_id}' is currently claimed by another worktree ({own_claim.worktree}).",
        )

    unmet = unmet_dependencies(store, task)
    if unmet:
        names = ", ".join(f"{u['task_id']} ({u['state']})" for u in unmet)
        raise BlockedError(
            "UNMET_DEPENDENCIES",
            f"Blocked write: task '{task_id}' waits on unfinished dependencies: {names}.",
        )

    j_view = TaskJournal(store, task_id).show()
    by_id = {r["id"]: r for r in j_view["state"]["history"]}
    for eid in j_view["state"]["limits"].values():
        lim = by_id.get(eid, {})
        if lim.get("action", "all") in ("all", "write", "edit"):
            raise BlockedError(
                "ACTIVE_LIMIT",
                f"Blocked write: active limit '{eid}' on task '{task_id}' ({lim.get('text')}).",
            )

    if task.scope:
        allowed_in_scope = False
        if repo_loc is not None:
            hit_rid, hit_rel = repo_loc
            allowed_in_scope = matches_task_scope(
                hit_rid,
                hit_rel,
                task.scope,
                default_repo=default_repo,
                known_repos=known_repos,
            )
        if not allowed_in_scope:
            try:
                disp = resolved.relative_to(store.workspace_root).as_posix()
            except ValueError:
                disp = str(resolved)
            raise BlockedError(
                "OUT_OF_SCOPE_WRITE",
                f"Blocked write to '{disp}': outside task '{task_id}' allowed scope {list(task.scope)}.",
                details={"path": disp, "allowed_scope": list(task.scope)},
            )

    return {"allowed": True, "task_id": task_id, "path": target_path}


def check_stop_guard(store: ProjectStore, task_id: Optional[str]) -> Dict[str, Any]:
    """Completion gate for Stop hooks: allow stopping if PAUSED, block premature finish if verification is STALE/FAILED."""
    if task_id is None:
        return {"allowed": True, "reason": "No active task bound."}

    task = load_task(store, task_id)
    if task.control.state in ("PAUSED", "CLOSED"):
        return {"allowed": True, "task_id": task_id, "reason": f"Task is {task.control.state}."}

    has_receipt = store.receipt_file(task_id).is_file()
    if not has_receipt and not task.verify_cmd:
        return {"allowed": True, "task_id": task_id, "reason": "No verification gate configured."}

    snap = capture_workspace(
        store,
        scope_rules=task.scope or None,
        required_repos=task.repositories,
    )
    spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
    ver = evaluate_receipt(store, task, snap, spec_view)

    if ver.status != "VALID_PASS":
        cmd_hint = task.verify_cmd or ver.command or "<test-command>"
        reasons = "; ".join(ver.stale_reasons) or f"{ver.verdict}/{ver.applicability}"
        raise BlockedError(
            "VERIFICATION_REQUIRED_BEFORE_STOP",
            f"Cannot finish turn with unverified changes on task '{task_id}' ({reasons}). "
            f"Run `devstatus verify -t {task_id} -- {cmd_hint}` before stopping.",
            details={"verification": ver.to_dict(include_receipt=False)},
        )

    return {"allowed": True, "task_id": task_id, "verification": ver.status}
