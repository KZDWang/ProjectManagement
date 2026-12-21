"""Task lifecycle management and cross-worktree atomic claims."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .acceptance import history, needs_plan
from .atomic import (
    atomic_write_json,
    digest,
    file_lock,
    has_bidi_override,
    load_json_file,
    now_utc_iso,
    validate_id,
    visible_text,
)
from .errors import BlockedError, DevStatusError, ValidationError
from .models import CLAIMS_SCHEMA, CONTROL_STATES, TaskControl, TaskRecord, WorktreeClaim
from .evidence import activity_excerpt, material_pins, read_activity, sensitive_activity_path
from .policy import require_human, running_in_agent_session
from .specs import inspect_specs
from .store import ProjectStore, resolve_effective_control, write_shared_control
from .verify import evaluate_receipt
from .workspace import capture_workspace, changed_paths_in_scope, normalize_scope_pattern, selected_repos


def _task_lock(store: ProjectStore, task_id: str) -> Path:
    return store.runtime_dir / "locks" / f"task-{task_id}.lock"


def load_task(store: ProjectStore, task_id: str) -> TaskRecord:
    """Load TaskRecord and overlay any newer cross-worktree live control state."""
    validate_id(task_id, "task_id")
    path = store.task_file(task_id)
    if not path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    raw, _ = load_json_file(path)
    record = TaskRecord.from_dict(raw, expected_id=task_id)
    merged_ctrl = resolve_effective_control(store, task_id, record.control.to_dict())
    return record.with_control(TaskControl.from_dict(merged_ctrl))


def create_task(
    store: ProjectStore,
    task_id: str,
    title: str,
    *,
    description: str = "",
    scope: Optional[Sequence[str]] = None,
    repositories: Optional[Sequence[str]] = None,
    depends_on: Optional[Sequence[str]] = None,
    required_specs: Optional[Sequence[str]] = None,
    verify_cmd: Optional[str] = None,
    verify_inputs: Optional[Sequence[str]] = None,
) -> TaskRecord:
    validate_id(task_id, "task_id")
    if not visible_text(title) or has_bidi_override(title):
        raise ValidationError("INVALID_TITLE", "Task title must be non-empty visible text.")

    repos_cfg = store.repositories
    known_repos = set(repos_cfg.keys())
    default_repo = "default" if "default" in repos_cfg else sorted(repos_cfg)[0]
    req_repos: Optional[Tuple[str, ...]] = None
    if repositories:
        validated_repos = sorted({validate_id(r, "repo_id") for r in repositories})
        for r in validated_repos:
            if r not in repos_cfg:
                raise ValidationError("UNKNOWN_REPO", f"Repository '{r}' not found in config.json.")
        req_repos = tuple(validated_repos)

    clean_scope: List[str] = []
    for pat in scope or []:
        r_id, _ = normalize_scope_pattern(pat, default_repo=default_repo, known_repos=known_repos)
        if r_id != "*" and r_id not in repos_cfg:
            raise ValidationError("UNKNOWN_REPO_IN_SCOPE", f"Unknown repo '{r_id}' in scope pattern '{pat}'.")
        clean_scope.append(pat.strip())

    if clean_scope:
        selected = selected_repos(store, clean_scope, req_repos)
        if len(repos_cfg) > 1:
            req_repos = tuple(selected)
    deps = tuple(sorted({validate_id(d, "depends_on") for d in (depends_on or []) if d != task_id}))
    specs_req = tuple(sorted({validate_id(s, "purpose") for s in (required_specs or [])}))

    with file_lock(_task_lock(store, task_id), exclusive=True):
        task_path = store.task_file(task_id)
        if task_path.exists():
            raise ValidationError("TASK_ALREADY_EXISTS", f"Task '{task_id}' already exists.")

        now = now_utc_iso()
        control = TaskControl(state="ACTIVE", reason="Task created", by="owner", updated_at=now)
        record = TaskRecord(
            id=task_id,
            title=title.strip(),
            description=description.strip(),
            scope=tuple(clean_scope),
            repositories=req_repos,
            depends_on=deps,
            required_specs=specs_req,
            verify_cmd=verify_cmd.strip() if verify_cmd and verify_cmd.strip() else None,
            control=control,
            created_at=now,
            verify_inputs=_input_rules(store, clean_scope, req_repos, verify_inputs),
        )
        atomic_write_json(task_path, record.to_dict(), pretty=True)
        write_shared_control(store, task_id, control.to_dict())
        return record


def _input_rules(
    store: ProjectStore, scope: Sequence[str], repos: Optional[Sequence[str]], values: Optional[Sequence[str]],
) -> Tuple[str, ...]:
    selected = selected_repos(store, scope, repos)
    default = "default" if "default" in store.repositories else sorted(store.repositories)[0]
    for rule in values or ():
        rid, path = normalize_scope_pattern(rule, default, store.repositories)
        if (rid != "*" and rid not in selected) or {".git", ".devstatus"}.intersection(Path(path).parts):
            raise ValidationError("INVALID_VERIFY_INPUT", "Use an input inside the task repositories.")
    return tuple(sorted({v.strip() for v in values or ()}))


def set_verify(
    store: ProjectStore, task_id: str, command: str, inputs: Optional[Sequence[str]] = None,
) -> TaskRecord:
    if not visible_text(command):
        raise ValidationError("EMPTY_COMMAND", "Provide a base verification command.")
    with file_lock(_task_lock(store, task_id), exclusive=True):
        with file_lock(store.runtime_dir / "locks" / f"verify-{task_id}.lock", exclusive=True):
            current = load_task(store, task_id)
            rules = current.verify_inputs if inputs is None else _input_rules(store, current.scope, current.repositories, inputs)
            task = replace(current, verify_cmd=command.strip(), verify_inputs=rules)
            atomic_write_json(store.task_file(task_id), task.to_dict())
            return task


def set_task_control(
    store: ProjectStore,
    task_id: str,
    state: str,
    *,
    reason: str,
    by: str = "owner",
    force: bool = False,
) -> TaskRecord:
    if state not in CONTROL_STATES:
        raise ValidationError("INVALID_CONTROL_STATE", f"Unsupported task control state '{state}'.")
    if not visible_text(reason) or has_bidi_override(reason):
        raise ValidationError("INVALID_REASON", "Control transition requires a non-empty reason.")

    with file_lock(_task_lock(store, task_id), exclusive=True):
        task = load_task(store, task_id)
        # Check the live pause under the same lock as the control write.
        if running_in_agent_session():
            by = "agent"
            if state == "ACTIVE" or force or (state == "CLOSED" and task.control.state == "PAUSED"):
                require_human("task control override")
        if state == "PAUSED" and task.control.state == "CLOSED":
            raise BlockedError("TASK_CLOSED", "Reopen a closed task before changing its control state.")
        if state == "CLOSED" and task.control.state == "CLOSED":
            return task
        if state == "CLOSED" and not force:
            claim = get_claims(store).get(task_id)
            if claim and claim.worktree != store.worktree_id:
                raise BlockedError("CLAIMED_BY_OTHER_WORKTREE", "Only the claiming worktree can close this task.")
            unmet = unmet_dependencies(store, task)
            if unmet:
                names = ", ".join(f"{u['task_id']} ({u['state']})" for u in unmet)
                raise BlockedError(
                    "CLOSE_DEPENDENCIES_UNMET",
                    f"Cannot close '{task_id}': dependencies are not done: {names}.",
                    details={"dependencies": unmet},
                )
            snap = capture_workspace(
                store,
                scope_rules=task.scope or None,
                required_repos=task.repositories,
            )
            spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
            ver = evaluate_receipt(store, task, snap, spec_view)
            if task.required_specs and spec_view["status"] != "OK":
                raise BlockedError(
                    "CLOSE_SPEC_INCOMPLETE",
                    f"Cannot close '{task_id}': required specifications are missing or drifted.",
                    details={"spec_issues": spec_view["issues"]},
                )
            if any(pin.get("withdrawn") for pin in material_pins(store, task_id).values()):
                raise BlockedError("MATERIAL_WITHDRAWN", "Select a valid replacement material before closing.")
            gate = bool(task.verify_cmd or needs_plan(store, task, spec_view))
            if not gate and ver.verdict == "MISSING":
                # Allowed, but the record must not read as if the work was verified.
                reason = reason.strip() + " [closed without verification]"
            if (gate or ver.verdict != "MISSING") and ver.status != "VALID_PASS":
                raise BlockedError(
                    "CLOSE_VERIFICATION_REQUIRED",
                    f"Cannot close '{task_id}': verification is {ver.verdict}/{ver.applicability}. "
                    f"Run `devstatus verify {task_id}` first (or pass `--force` to override).",
                    details={"stale_reasons": ver.stale_reasons},
                )

        stamp = now_utc_iso()
        rounds = task.control.reopened_at
        if task.control.state == "CLOSED" and state == "ACTIVE":
            rounds += (stamp,)
        new_ctrl = TaskControl(
            state=state,
            reason=reason.strip(),
            by=validate_id(by, "by"),
            updated_at=stamp,
            reopened_at=rounds,
        )
        updated = task.with_control(new_ctrl)
        atomic_write_json(store.task_file(task_id), updated.to_dict(), pretty=True)
        write_shared_control(store, task_id, new_ctrl.to_dict())

        if state == "CLOSED":
            release_task(store, task_id, force=force)
    return updated


def unmet_dependencies(
    store: ProjectStore,
    task: TaskRecord,
    _seen: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    """Direct and indirect dependencies that are not done.

    A dependency counts as done only if it is CLOSED and everything it depends on is done too, so reopening
    an upstream task blocks every task downstream of it, not just its direct dependents.
    """
    seen = set(_seen or ()) | {task.id}
    unmet: List[Dict[str, str]] = []
    for dep_id in task.depends_on:
        if dep_id in seen:
            unmet.append({"task_id": dep_id, "state": "CYCLE"})
            continue
        if not store.task_file(dep_id).is_file():
            unmet.append({"task_id": dep_id, "state": "MISSING"})
            continue
        dep = load_task(store, dep_id)
        if dep.control.state != "CLOSED":
            unmet.append({"task_id": dep_id, "state": dep.control.state})
            continue
        upstream = unmet_dependencies(store, dep, seen)
        if upstream:
            causes = ", ".join(u["task_id"] for u in upstream)
            unmet.append({"task_id": dep_id, "state": "UPSTREAM_REOPENED", "via": causes})
    return unmet


# ---------------------------------------------------------------------------
# Cross-Worktree Claims (<git-common-dir>/devstatus/claims.json)
# ---------------------------------------------------------------------------

def _load_clean_claims(store: ProjectStore) -> Dict[str, WorktreeClaim]:
    if not store.claims_file.is_file():
        return {}
    raw_doc, _ = load_json_file(store.claims_file)
    claims_raw = raw_doc.get("claims", {})
    if not isinstance(claims_raw, dict):
        return {}
    cleaned: Dict[str, WorktreeClaim] = {}
    for tid, info in claims_raw.items():
        if not isinstance(info, dict):
            continue
        claim = WorktreeClaim.from_dict(info)
        if claim.worktree and Path(claim.worktree).exists():
            cleaned[tid] = claim
    return cleaned


def _save_claims(store: ProjectStore, claims: Dict[str, WorktreeClaim]) -> None:
    atomic_write_json(
        store.claims_file,
        {"schema": CLAIMS_SCHEMA, "claims": {tid: c.to_dict() for tid, c in sorted(claims.items())}},
        pretty=True,
        mode=0o600,
    )


def scopes_potentially_overlap(
    scope_a: Sequence[str],
    scope_b: Sequence[str],
    *,
    known_repos: Optional[Sequence[str]] = None,
) -> bool:
    """Empty scope means full-repository write scope, which overlaps with any active claim."""
    if not scope_a or not scope_b:
        return True

    def _prefix(rule: str) -> Tuple[str, str]:
        rid, pat = normalize_scope_pattern(rule, known_repos=known_repos)
        for idx, ch in enumerate(pat):
            if ch in "*?[":
                pat = pat[:idx]
                break
        return rid, pat.rstrip("/")

    for ra in scope_a:
        rid_a, pa = _prefix(ra)
        for rb in scope_b:
            rid_b, pb = _prefix(rb)
            if rid_a not in ("*", rid_b) and rid_b != "*":
                continue
            if not pa or not pb or pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                return True
    return False


def get_claims(store: ProjectStore) -> Dict[str, WorktreeClaim]:
    if not store.claims_file.is_file():
        return {}
    with file_lock(store.claims_lock, exclusive=False, read_only=store.read_only):
        return _load_clean_claims(store)


def claim_task(
    store: ProjectStore,
    task_id: str,
    *,
    owner: str = "agent",
    force: bool = False,
) -> WorktreeClaim:
    validate_id(task_id, "task_id")
    # Match control transitions' lock order, so a close cannot race a new claim.
    with file_lock(_task_lock(store, task_id), exclusive=True), file_lock(store.claims_lock, exclusive=True):
        task = load_task(store, task_id)
        if task.control.state != "ACTIVE" and not force:
            raise BlockedError(
                f"TASK_{task.control.state}",
                f"Cannot claim task '{task_id}' while it is {task.control.state} ({task.control.reason}).",
            )
        validate_id(owner, "owner")
        wt = store.worktree_id
        known_repos = list(store.repositories.keys())
        claims = _load_clean_claims(store)
        existing = claims.get(task_id)
        if existing and existing.worktree != wt and not force:
            raise BlockedError(
                "ALREADY_CLAIMED",
                f"Task '{task_id}' is already claimed by worktree '{existing.worktree}' (owner: {existing.owner}).",
                details={"claim": existing.to_dict()},
            )

        if not force:
            for other_tid, other_claim in claims.items():
                if other_tid == task_id or other_claim.worktree == wt:
                    continue
                if scopes_potentially_overlap(task.scope, other_claim.scope, known_repos=known_repos):
                    raise BlockedError(
                        "SCOPE_COLLISION_ACROSS_WORKTREES",
                        f"Task '{task_id}' scope {list(task.scope) or ['<entire-workspace>']} overlaps with "
                        f"'{other_tid}' claimed in worktree '{other_claim.worktree}'.",
                        details={"conflicting_task": other_tid, "conflicting_claim": other_claim.to_dict()},
                    )

        record = WorktreeClaim(
            task_id=task_id,
            worktree=wt,
            branch=store.current_branch,
            owner=owner,
            scope=task.scope,
            claimed_at=now_utc_iso(),
        )
        claims[task_id] = record
        _save_claims(store, claims)
        return record


def release_task(store: ProjectStore, task_id: str, *, force: bool = False) -> bool:
    validate_id(task_id, "task_id")
    if not store.claims_file.is_file():
        return False
    wt = store.worktree_id
    with file_lock(store.claims_lock, exclusive=True):
        claims = _load_clean_claims(store)
        existing = claims.get(task_id)
        if not existing:
            return False
        if existing.worktree != wt and not force:
            raise BlockedError(
                "CLAIM_OWNED_BY_OTHER_WORKTREE",
                f"Task '{task_id}' is claimed by '{existing.worktree}'; pass --force to release.",
            )
        del claims[task_id]
        _save_claims(store, claims)
        return True


def list_tasks(store: ProjectStore) -> List[Dict[str, Any]]:
    claims = get_claims(store)
    rows: List[Dict[str, Any]] = []
    for tid in store.list_task_ids():
        task = load_task(store, tid)
        receipt_path = store.receipt_file(tid)
        verdict = "MISSING"
        if receipt_path.is_file():
            try:
                r_doc, _ = load_json_file(receipt_path)
                verdict = str(r_doc.get("verification_outcome", r_doc.get("verdict", "UNKNOWN")))
                if any(c.get("exit_code") != 0 for c in r_doc.get("checks", [])):
                    verdict = "FAIL"
            except Exception:
                verdict = "CORRUPTED"
        claim = claims.get(tid)
        unmet = unmet_dependencies(store, task)
        rows.append(
            {
                "id": tid,
                "title": task.title,
                "state": task.control.state,
                "reason": task.control.reason,
                "scope": list(task.scope),
                "depends_on": list(task.depends_on),
                "last_receipt_verdict": verdict,
                "unmet_dependencies": unmet,
                # A closed task whose upstream reopened keeps its state but its result needs re-checking.
                "needs_recheck": task.control.state == "CLOSED" and bool(unmet),
                "claim": claim.to_dict() if claim else None,
            }
        )
    return rows


def task_activity(store: ProjectStore, task: TaskRecord, receipt: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Use live paths on resume, even when the session disconnected before the next commit."""
    try:
        rows = read_activity(store, task)
        paths = changed_paths_in_scope(store, task, limit=40, include_last_commit=False)
        pending = [p for p in paths if not sensitive_activity_path(Path(p.split(":", 1)[-1]))]
        if not rows and not pending:
            return {}
        versions = history(store, task) if rows else []
        plan = digest(versions[-1]) if versions else None
        events = activity_excerpt(rows, plan, digest(receipt) if receipt else None)
        return {"events": events, "pending_paths": pending[:3], "more_pending": len(pending) > 3,
                "retained": len(rows), "authority": "NONE"}
    except (DevStatusError, OSError, ValueError, RecursionError):
        return {"unavailable": True}
