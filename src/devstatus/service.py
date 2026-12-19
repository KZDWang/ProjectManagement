"""Single-direction orchestration: tasks, cross-worktree claims, 32 KiB handoff, 400-token brief, and host guard."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .atomic import (
    atomic_write_json,
    digest,
    file_lock,
    has_bidi_override,
    load_json_file,
    now_utc_iso,
    safe_display,
    validate_id,
    visible_text,
)
from .errors import BlockedError, ValidationError
from .journal import TaskJournal
from .specs import inspect_specs
from .store import ProjectStore, resolve_effective_control, write_shared_control
from .verify import evaluate_receipt
from .workspace import capture_workspace, matches_task_scope, normalize_scope_pattern

TASK_SCHEMA = "devstatus-task/2"
HANDOFF_SCHEMA = "devstatus-handoff/2"
CLAIMS_SCHEMA = "devstatus-claims/2"

HANDOFF_BUDGET_BYTES = 32768
BRIEF_MAX_CHARS = 1500


def _task_lock(store: ProjectStore, task_id: str) -> Path:
    return store.runtime_dir / "locks" / f"task-{task_id}.lock"


# ---------------------------------------------------------------------------
# Task CRUD & Lifecycle (with Cross-Worktree Live Control Overlay)
# ---------------------------------------------------------------------------

def load_task(store: ProjectStore, task_id: str) -> Dict[str, Any]:
    validate_id(task_id, "task_id")
    path = store.task_file(task_id)
    if not path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    doc, _ = load_json_file(path)
    if doc.get("schema") != TASK_SCHEMA or doc.get("id") != task_id:
        raise ValidationError("INVALID_TASK_FILE", f"Invalid task metadata in {path}.")
    doc["control"] = resolve_effective_control(store, task_id, doc.get("control", {}))
    return doc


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
) -> Dict[str, Any]:
    validate_id(task_id, "task_id")
    if not visible_text(title) or has_bidi_override(title):
        raise ValidationError("INVALID_TITLE", "Task title must be non-empty visible text.")

    repos_cfg = store.repositories
    known_repos = set(repos_cfg.keys())
    default_repo = "default" if "default" in repos_cfg else sorted(repos_cfg)[0]
    req_repos: Optional[List[str]] = None
    if repositories:
        req_repos = sorted({validate_id(r, "repo_id") for r in repositories})
        for r in req_repos:
            if r not in repos_cfg:
                raise ValidationError("UNKNOWN_REPO", f"Repository '{r}' not found in config.json.")

    clean_scope: List[str] = []
    for pat in scope or []:
        r_id, _norm_pat = normalize_scope_pattern(pat, default_repo=default_repo, known_repos=known_repos)
        if r_id != "*" and r_id not in repos_cfg:
            raise ValidationError("UNKNOWN_REPO_IN_SCOPE", f"Unknown repo '{r_id}' in scope pattern '{pat}'.")
        clean_scope.append(pat.strip())

    deps = sorted({validate_id(d, "depends_on") for d in (depends_on or []) if d != task_id})
    specs_req = sorted({validate_id(s, "purpose") for s in (required_specs or [])})

    with file_lock(_task_lock(store, task_id), exclusive=True):
        task_path = store.task_file(task_id)
        if task_path.exists():
            raise ValidationError("TASK_ALREADY_EXISTS", f"Task '{task_id}' already exists.")

        now = now_utc_iso()
        control = {
            "state": "ACTIVE",
            "reason": "Task created",
            "by": "owner",
            "updated_at": now,
        }
        doc: Dict[str, Any] = {
            "schema": TASK_SCHEMA,
            "id": task_id,
            "title": title.strip(),
            "description": description.strip(),
            "scope": clean_scope,
            "repositories": req_repos,
            "depends_on": deps,
            "required_specs": specs_req,
            "verify_cmd": verify_cmd.strip() if verify_cmd and verify_cmd.strip() else None,
            "control": control,
            "created_at": now,
        }
        atomic_write_json(task_path, doc, pretty=True)
        write_shared_control(store, task_id, control)
        return doc


def set_task_control(
    store: ProjectStore,
    task_id: str,
    state: str,
    *,
    reason: str,
    by: str = "owner",
    force: bool = False,
) -> Dict[str, Any]:
    if state not in ("ACTIVE", "PAUSED", "CLOSED"):
        raise ValidationError("INVALID_CONTROL_STATE", f"Unsupported task control state '{state}'.")
    if not visible_text(reason) or has_bidi_override(reason):
        raise ValidationError("INVALID_REASON", "Control transition requires a non-empty reason.")

    with file_lock(_task_lock(store, task_id), exclusive=True):
        doc = load_task(store, task_id)
        if state == "CLOSED" and not force:
            snap = capture_workspace(
                store,
                scope_rules=doc.get("scope") or None,
                required_repos=doc.get("repositories"),
            )
            spec_view = inspect_specs(store, task_id, required_purposes=doc.get("required_specs") or [])
            ver = evaluate_receipt(store, doc, snap, spec_view)
            if doc.get("required_specs") and spec_view["status"] != "OK":
                raise BlockedError(
                    "CLOSE_SPEC_INCOMPLETE",
                    f"Cannot close '{task_id}': required specifications are missing or drifted.",
                    details={"spec_issues": spec_view["issues"]},
                )
            if (doc.get("verify_cmd") or ver["verdict"] != "MISSING") and ver["status"] != "VALID_PASS":
                raise BlockedError(
                    "CLOSE_VERIFICATION_REQUIRED",
                    f"Cannot close '{task_id}': verification is {ver['verdict']}/{ver['applicability']}. "
                    f"Run `devstatus verify {task_id}` first (or pass `--force` to override).",
                    details={"stale_reasons": ver["stale_reasons"]},
                )

        now = now_utc_iso()
        new_control = {
            "state": state,
            "reason": reason.strip(),
            "by": validate_id(by, "by"),
            "updated_at": now,
        }
        doc["control"] = new_control
        atomic_write_json(store.task_file(task_id), doc, pretty=True)
        # Mirror immediately into <git-common-dir>/devstatus/controls.json so all local worktrees see it in 0ms!
        write_shared_control(store, task_id, new_control)

    if state == "CLOSED":
        release_task(store, task_id, force=True)
    return doc


# ---------------------------------------------------------------------------
# Cross-Worktree Claims (<git-common-dir>/devstatus/claims.json)
# ---------------------------------------------------------------------------

def _load_clean_claims(store: ProjectStore) -> Dict[str, Dict[str, Any]]:
    if not store.claims_file.is_file():
        return {}
    raw_doc, _ = load_json_file(store.claims_file)
    claims = raw_doc.get("claims", {})
    if not isinstance(claims, dict):
        return {}
    cleaned: Dict[str, Dict[str, Any]] = {}
    for tid, info in claims.items():
        wt_path = info.get("worktree")
        if isinstance(wt_path, str) and Path(wt_path).exists():
            cleaned[tid] = info
    return cleaned


def _scopes_potentially_overlap(
    scope_a: Sequence[str],
    scope_b: Sequence[str],
    *,
    known_repos: Optional[Sequence[str]] = None,
) -> bool:
    """Empty scope means full-repository write scope, which overlaps with any claim!"""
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


def get_claims(store: ProjectStore) -> Dict[str, Dict[str, Any]]:
    if not store.claims_file.is_file():
        return {}
    with file_lock(store.claims_lock, exclusive=False):
        return _load_clean_claims(store)


def claim_task(
    store: ProjectStore,
    task_id: str,
    *,
    owner: str = "agent",
    force: bool = False,
) -> Dict[str, Any]:
    doc = load_task(store, task_id)
    ctrl_state = doc["control"]["state"]
    if ctrl_state != "ACTIVE" and not force:
        raise BlockedError(
            f"TASK_{ctrl_state}",
            f"Cannot claim task '{task_id}' while it is {ctrl_state} ({doc['control']['reason']}).",
        )

    validate_id(owner, "owner")
    wt = store.worktree_id
    my_scope = doc.get("scope") or []
    known_repos = list(store.repositories.keys())

    with file_lock(store.claims_lock, exclusive=True):
        claims = _load_clean_claims(store)
        existing = claims.get(task_id)
        if existing and existing.get("worktree") != wt and not force:
            raise BlockedError(
                "ALREADY_CLAIMED",
                f"Task '{task_id}' is already claimed by worktree '{existing['worktree']}' (owner: {existing.get('owner')}).",
                details={"claim": existing},
            )

        if not force:
            for other_tid, other_claim in claims.items():
                if other_tid == task_id or other_claim.get("worktree") == wt:
                    continue
                other_scope = other_claim.get("scope") or []
                if _scopes_potentially_overlap(my_scope, other_scope, known_repos=known_repos):
                    raise BlockedError(
                        "SCOPE_COLLISION_ACROSS_WORKTREES",
                        f"Task '{task_id}' scope {my_scope or ['<entire-workspace>']} overlaps with '{other_tid}' "
                        f"claimed in worktree '{other_claim['worktree']}'.",
                        details={"conflicting_task": other_tid, "conflicting_claim": other_claim},
                    )

        record = {
            "task_id": task_id,
            "worktree": wt,
            "branch": store.current_branch,
            "owner": owner,
            "scope": my_scope,
            "claimed_at": now_utc_iso(),
        }
        claims[task_id] = record
        atomic_write_json(
            store.claims_file,
            {"schema": CLAIMS_SCHEMA, "claims": claims},
            pretty=True,
            mode=0o600,
        )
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
        if existing.get("worktree") != wt and not force:
            raise BlockedError(
                "CLAIM_OWNED_BY_OTHER_WORKTREE",
                f"Task '{task_id}' is claimed by '{existing.get('worktree')}'; pass --force to release.",
            )
        del claims[task_id]
        atomic_write_json(
            store.claims_file,
            {"schema": CLAIMS_SCHEMA, "claims": claims},
            pretty=True,
            mode=0o600,
        )
        return True


def list_tasks(store: ProjectStore) -> List[Dict[str, Any]]:
    claims = get_claims(store)
    rows: List[Dict[str, Any]] = []
    for tid in store.list_task_ids():
        doc = load_task(store, tid)
        receipt_path = store.receipt_file(tid)
        verdict = "MISSING"
        if receipt_path.is_file():
            try:
                r_doc, _ = load_json_file(receipt_path)
                verdict = r_doc.get("verdict", "UNKNOWN")
            except Exception:
                verdict = "CORRUPTED"
        rows.append(
            {
                "id": tid,
                "title": doc["title"],
                "state": doc["control"]["state"],
                "reason": doc["control"]["reason"],
                "scope": doc.get("scope") or [],
                "depends_on": doc.get("depends_on") or [],
                "last_receipt_verdict": verdict,
                "claim": claims.get(tid),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Proof-Carrying Handoff, 32 KiB Bounding, 400-Token Brief & AgentSlot
# ---------------------------------------------------------------------------

def _unmet_dependencies(store: ProjectStore, task_doc: Dict[str, Any]) -> List[Dict[str, str]]:
    unmet: List[Dict[str, str]] = []
    for dep_id in task_doc.get("depends_on") or []:
        dep_path = store.task_file(dep_id)
        if not dep_path.is_file():
            unmet.append({"task_id": dep_id, "state": "MISSING"})
            continue
        dep_doc = load_task(store, dep_id)
        st = dep_doc.get("control", {}).get("state", "ACTIVE")
        if st != "CLOSED":
            unmet.append({"task_id": dep_id, "state": st})
    return unmet


def _wire_len(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))


def _bound_handoff_events(packet: Dict[str, Any], budget: int = HANDOFF_BUDGET_BYTES) -> Dict[str, Any]:
    events = list(packet.pop("events", []))
    packet["events"] = []
    base_cost = _wire_len(packet) + 512
    remaining = budget - base_cost
    if remaining < 0:
        return {
            "schema": HANDOFF_SCHEMA,
            "status": "REVIEW_REQUIRED",
            "task": {"id": packet["task"]["id"], "state": packet["control"]["state"]},
            "can_continue": False,
            "execution": "NOT_GRANTED",
            "next_step": "Control metadata exceeds 32 KiB budget; run `devstatus history` to inspect.",
        }

    priority_ids = set(packet["journal_summary"]["pending"])
    for group in ("limits", "decisions", "choices"):
        priority_ids.update(packet["journal_summary"][group].values())
    for f in packet["journal_summary"]["failed_attempts"]:
        priority_ids.add(f["id"])

    chosen: Dict[str, Dict[str, Any]] = {}
    abbreviated = 0

    def _fit_row(row: Dict[str, Any], allow_abbreviate: bool) -> Optional[Dict[str, Any]]:
        nonlocal remaining, abbreviated
        candidate = dict(row)
        cost = _wire_len(candidate) + 2
        if cost > 4096 or (allow_abbreviate and cost > remaining):
            candidate = {
                k: row[k]
                for k in ("id", "n", "kind", "object", "outcome", "applicability", "active", "at")
                if k in row
            }
            candidate["detail"] = "FETCH_EVENT"
            cost = _wire_len(candidate) + 2
            if cost <= remaining:
                abbreviated += 1
        if cost <= remaining:
            remaining -= cost
            return candidate
        return None

    for row in events:
        if row["id"] in priority_ids:
            fitted = _fit_row(row, allow_abbreviate=True)
            if fitted is not None:
                chosen[row["id"]] = fitted

    for row in reversed(events):
        if row["id"] in chosen:
            continue
        fitted = _fit_row(row, allow_abbreviate=False)
        if fitted is None:
            break
        chosen[row["id"]] = fitted

    packet["events"] = [chosen[r["id"]] for r in events if r["id"] in chosen]
    dropped = len(events) - len(packet["events"])
    packet["context_budget"] = {
        "max_bytes": budget,
        "dropped_events": dropped,
        "abbreviated_events": abbreviated,
    }
    return packet


def assemble_handoff(store: ProjectStore, task_id: str, *, bounded: bool = True) -> Dict[str, Any]:
    """Assemble proof-carrying task handoff from Git inputs, adopted specs, receipt, claims, and journal."""
    task_doc = load_task(store, task_id)
    scope_rules: List[str] = task_doc.get("scope") or []
    req_repos: Optional[List[str]] = task_doc.get("repositories")
    req_specs: List[str] = task_doc.get("required_specs") or []

    snapshot = capture_workspace(store, scope_rules=scope_rules or None, required_repos=req_repos)
    spec_view = inspect_specs(store, task_id, required_purposes=req_specs)
    verification = evaluate_receipt(store, task_doc, snapshot, spec_view)
    journal_view = TaskJournal(store, task_id).show(current_workspace_sha256=snapshot.workspace_sha256)
    j_state = journal_view["state"]

    claims = get_claims(store)
    claim = claims.get(task_id)
    unmet_deps = _unmet_dependencies(store, task_doc)

    blockers: List[Dict[str, Any]] = []
    ctrl = task_doc["control"]
    if ctrl["state"] == "PAUSED":
        blockers.append({"code": "TASK_PAUSED", "reason": ctrl["reason"], "by": ctrl["by"]})
    elif ctrl["state"] == "CLOSED":
        blockers.append({"code": "TASK_CLOSED", "reason": ctrl["reason"]})

    if claim and claim.get("worktree") != store.worktree_id:
        blockers.append(
            {
                "code": "CLAIMED_BY_OTHER_WORKTREE",
                "worktree": claim["worktree"],
                "owner": claim.get("owner"),
            }
        )
    if unmet_deps:
        blockers.append({"code": "UNMET_DEPENDENCIES", "dependencies": unmet_deps})
    if snapshot.conflicts:
        blockers.append({"code": "GIT_MERGE_CONFLICTS", "files": snapshot.conflicts})
    if j_state["pending"]:
        blockers.append({"code": "UNRESOLVED_ATTEMPT", "pending_ids": j_state["pending"]})
    for issue in spec_view["issues"]:
        if issue["code"] in (
            "MISSING_REQUIRED_SPEC",
            "UNADOPTED_DRAFT_ONLY",
            "SPEC_DRIFT",
            "SPEC_FILE_MISSING",
            "BROKEN_REFERENCE",
            "MISSING_ANCHOR",
        ):
            blockers.append(issue)

    can_continue = len(blockers) == 0

    if ctrl["state"] == "PAUSED":
        allowed_actions = ["read", "inspect"]
        next_step = f"STOP — Task is PAUSED by {ctrl['by']}: \"{ctrl['reason']}\". Wait for `devstatus task resume {task_id}`."
    elif ctrl["state"] == "CLOSED":
        allowed_actions = ["read"]
        next_step = f"Task '{task_id}' is CLOSED. Run `devstatus task reopen {task_id}` before making new changes."
    elif any(b["code"] == "CLAIMED_BY_OTHER_WORKTREE" for b in blockers):
        allowed_actions = ["read"]
        next_step = f"STOP — Claimed in another worktree ({claim['worktree']}). Pick another task or switch worktree."
    elif unmet_deps:
        dep_names = ", ".join(f"{d['task_id']} ({d['state']})" for d in unmet_deps)
        allowed_actions = ["read"]
        next_step = f"Blocked by unfinished dependencies: {dep_names}."
    elif snapshot.conflicts:
        allowed_actions = ["read", "resolve_conflicts"]
        next_step = f"Resolve Git merge conflicts before continuing: {', '.join(snapshot.conflicts[:5])}."
    elif j_state["pending"]:
        allowed_actions = ["read", "resolve_attempt"]
        next_step = f"Unresolved attempt {j_state['pending'][0]} in progress; inspect outcome and record RESULT before retrying."
    elif any(
        i["code"]
        in ("MISSING_REQUIRED_SPEC", "UNADOPTED_DRAFT_ONLY", "SPEC_DRIFT", "SPEC_FILE_MISSING", "BROKEN_REFERENCE", "MISSING_ANCHOR")
        for i in spec_view["issues"]
    ):
        allowed_actions = ["read", "draft_spec"]
        next_step = f"Required specification is unadopted, drifted, or has broken links. Ask owner to run `devstatus spec adopt -t {task_id} <file>`."
    elif verification["verdict"] == "FAIL":
        allowed_actions = ["read", "edit_in_scope", "verify", "log"]
        cmd_hint = task_doc.get("verify_cmd") or verification["command"] or "<test-cmd>"
        next_step = f"Fix failing verification (`{cmd_hint}`) and re-run `devstatus verify -t {task_id} -- {cmd_hint}`."
    elif verification["applicability"] in ("STALE", "UNSTABLE", "COMMAND_MISMATCH") or (
        verification["verdict"] == "MISSING" and task_doc.get("verify_cmd")
    ):
        allowed_actions = ["read", "edit_in_scope", "verify", "log"]
        cmd_hint = task_doc.get("verify_cmd") or verification["command"] or "<test-cmd>"
        next_step = (
            j_state["latest_next_step"]
            or f"Verification is {verification['verdict']}/{verification['applicability']}. Run `devstatus verify -t {task_id} -- {cmd_hint}`."
        )
    else:
        allowed_actions = ["read", "edit_in_scope", "verify", "log", "close"]
        next_step = (
            j_state["latest_next_step"]
            or "Evidence and verification match current inputs. Ready for next edit or `devstatus task close`."
        )

    by_id = {r["id"]: r for r in j_state["history"]}
    working_choices = {
        obj: {"id": eid, "text": by_id[eid]["text"], "applicability": by_id[eid]["applicability"]}
        for obj, eid in j_state["choices"].items()
        if eid in by_id
    }
    working_decisions = {
        obj: {"id": eid, "text": by_id[eid]["text"], "applicability": by_id[eid]["applicability"]}
        for obj, eid in j_state["decisions"].items()
        if eid in by_id
    }
    active_limits = {
        slot: {"id": eid, "text": by_id[eid]["text"], "action": by_id[eid].get("action", "all")}
        for slot, eid in j_state["limits"].items()
        if eid in by_id
    }

    packet: Dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "project": store.project_name,
        "worktree": store.worktree_id,
        "branch": store.current_branch,
        "task": {
            "id": task_id,
            "title": task_doc["title"],
            "description": task_doc.get("description", ""),
            "scope": scope_rules,
            "depends_on": task_doc.get("depends_on") or [],
            "verify_cmd": task_doc.get("verify_cmd"),
        },
        "control": ctrl,
        "claim": claim,
        "can_continue": can_continue,
        "allowed_actions": allowed_actions,
        "execution": "NOT_GRANTED",
        "blockers": blockers,
        "adopted_specs": {
            purpose: info["current"]
            for purpose, info in spec_view["purposes"].items()
            if info["current"] is not None
        },
        "draft_specs": {
            purpose: info["latest_draft"]
            for purpose, info in spec_view["purposes"].items()
            if info["latest_draft"] is not None and info["current"] is None
        },
        "spec_issues": spec_view["issues"],
        "verification": {
            k: v for k, v in verification.items() if k != "receipt"
        },
        "workspace": snapshot.to_summary_dict(),
        "working_notes": {
            "note": "Working choices/decisions below are agent/session notes and NEVER override adopted_specs.",
            "choices": working_choices,
            "decisions": working_decisions,
            "limits": active_limits,
        },
        "journal_summary": {
            "count": journal_view["count"],
            "head": journal_view["head"],
            "cursor": journal_view["cursor"],
            "choices": j_state["choices"],
            "decisions": j_state["decisions"],
            "limits": j_state["limits"],
            "pending": j_state["pending"],
            "failed_attempts": j_state["failed_attempts"],
        },
        "next_step": next_step,
        "events": j_state["history"],
    }

    if bounded:
        packet = _bound_handoff_events(packet, budget=HANDOFF_BUDGET_BYTES)

    state_sha = digest({k: v for k, v in packet.items() if k != "state_sha256"})
    packet["state_sha256"] = state_sha
    return packet


def render_brief(packet: Dict[str, Any], *, max_chars: int = BRIEF_MAX_CHARS) -> str:
    """Render a <=1,500-char (~400-token) prompt-cache-friendly factual capsule for SessionStart."""
    task = packet["task"]
    ctrl = packet["control"]
    ver = packet["verification"]
    lines: List[str] = []

    branch_part = f" | Branch: {packet['branch']}" if packet.get("branch") else ""
    claim = packet.get("claim")
    claim_part = ""
    if claim:
        where = "this worktree" if claim.get("worktree") == packet.get("worktree") else f"OTHER worktree ({claim.get('worktree')})"
        claim_part = f" | Claimed: {claim.get('owner', 'agent')} @ {where}"

    lines.append(
        f"[DevStatus] Task {task['id']}: {safe_display(task['title'])} | State: {ctrl['state']}{branch_part}{claim_part}"
    )

    if ctrl["state"] != "ACTIVE":
        lines.append(f"Control note: {ctrl['state']} by {ctrl['by']} — {safe_display(ctrl['reason'])}")

    adopted = packet.get("adopted_specs") or {}
    drafts = packet.get("draft_specs") or {}
    if adopted:
        parts = [f"{p}={info['version']} ({info['integrity']}, {info['path']})" for p, info in sorted(adopted.items())]
        lines.append("Adopted specs: " + "; ".join(parts))
    elif drafts:
        parts = [f"{p}={info['version']} (DRAFT ONLY — not adopted)" for p, info in sorted(drafts.items())]
        lines.append("Specs: " + "; ".join(parts))

    if ver["verdict"] == "MISSING":
        v_line = "Verification: MISSING (no receipt recorded)"
    else:
        v_line = f"Verification: {ver['verdict']} / {ver['applicability']} (`{ver.get('command')}`)"
        if ver["stale_reasons"]:
            v_line += " — " + "; ".join(ver["stale_reasons"])
    lines.append(safe_display(v_line))

    if task.get("scope"):
        lines.append("Allowed write scope: " + ", ".join(task["scope"]))
    limits = packet.get("working_notes", {}).get("limits") or {}
    if limits:
        lim_str = "; ".join(f"{slot}: {info['text']}" for slot, info in sorted(limits.items()))
        lines.append("Active limits: " + safe_display(lim_str))

    if packet["blockers"]:
        b_codes = ", ".join(b["code"] for b in packet["blockers"])
        lines.append(f"Blockers: {b_codes}")

    failed = packet.get("journal_summary", {}).get("failed_attempts") or []
    if failed:
        recent = failed[-2:]
        avoid = " | ".join(f"[{f['id']}] {safe_display(f['text'][:140])}" for f in recent)
        lines.append(f"Prior failed attempts (do not repeat): {avoid}")

    lines.append("Next step: " + safe_display(packet["next_step"]))

    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[: max_chars - 24].rstrip() + "\n...(run devstatus show)"
    return out


class AgentSlot:
    """Client-side polling slot that suppresses duplicate context injection when state_sha256 is unchanged."""

    def __init__(self) -> None:
        self.state_sha256: Optional[str] = None
        self.packet: Optional[Dict[str, Any]] = None

    def refresh(self, fetch_fn: Callable[[Optional[str]], Dict[str, Any]]) -> bool:
        reply = fetch_fn(self.state_sha256)
        if reply.get("unchanged") is True and self.packet is not None:
            return False
        self.packet = reply
        self.state_sha256 = reply.get("state_sha256")
        return True


# ---------------------------------------------------------------------------
# Deterministic Host Guard (PreToolUse write check & Stop completion gate)
# ---------------------------------------------------------------------------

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

    # 1. Always block direct agent edits to .devstatus/**, runtime_dir/**, and .claude/settings.json!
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

    # 2. Enforce workspace containment (prevent writes escaping workspace_root entirely)
    repo_loc = _locate_repo_for_path(store, resolved)
    if repo_loc is None and store.workspace_root not in resolved.parents and resolved != store.workspace_root:
        raise BlockedError(
            "OUTSIDE_WORKSPACE_WRITE",
            f"Blocked write outside workspace '{store.workspace_root}': {resolved}",
        )

    # 3. Global cross-worktree claim check — runs EVEN WHEN `task_id` is None or bound to a different task!
    claims = get_claims(store)
    repos = store.repositories
    known_repos = set(repos.keys())
    default_repo = "default" if "default" in repos else sorted(repos)[0]

    if repo_loc is not None:
        hit_rid, hit_rel = repo_loc
        for claimed_tid, claim_info in claims.items():
            if claim_info.get("worktree") == store.worktree_id:
                continue
            claimed_scope = claim_info.get("scope") or []
            # Empty scope means the other worktree claimed full-repo write ownership
            if not claimed_scope or matches_task_scope(
                hit_rid,
                hit_rel,
                claimed_scope,
                default_repo=default_repo,
                known_repos=known_repos,
            ):
                raise BlockedError(
                    "CLAIMED_BY_OTHER_WORKTREE",
                    f"Blocked write to '{hit_rel}': path is locked by task '{claimed_tid}' "
                    f"claimed in worktree '{claim_info.get('worktree')}' (owner: {claim_info.get('owner')}).",
                    details={"conflicting_task": claimed_tid, "claim": claim_info},
                )

    if task_id is None:
        return {"allowed": True, "reason": "No active task bound; no foreign worktree claim matched."}

    # 4. Task-specific control, dependency, limit, and scope checks
    task_doc = load_task(store, task_id)
    ctrl = task_doc["control"]
    if ctrl["state"] == "PAUSED":
        raise BlockedError(
            "TASK_PAUSED",
            f"Blocked write to '{target_path}': task '{task_id}' is PAUSED by {ctrl['by']} ({ctrl['reason']}).",
        )
    if ctrl["state"] == "CLOSED":
        raise BlockedError(
            "TASK_CLOSED",
            f"Blocked write to '{target_path}': task '{task_id}' is CLOSED. Reopen or switch tasks first.",
        )

    own_claim = claims.get(task_id)
    if own_claim and own_claim.get("worktree") != store.worktree_id:
        raise BlockedError(
            "CLAIMED_BY_OTHER_WORKTREE",
            f"Blocked write: task '{task_id}' is currently claimed by another worktree ({own_claim['worktree']}).",
        )

    unmet = _unmet_dependencies(store, task_doc)
    if unmet:
        names = ", ".join(f"{u['task_id']} ({u['state']})" for u in unmet)
        raise BlockedError(
            "UNMET_DEPENDENCIES",
            f"Blocked write: task '{task_id}' waits on unfinished dependencies: {names}.",
        )

    j_view = TaskJournal(store, task_id).show()
    limits = j_view["state"]["limits"]
    by_id = {r["id"]: r for r in j_view["state"]["history"]}
    for _slot, eid in limits.items():
        lim = by_id.get(eid, {})
        if lim.get("action", "all") in ("all", "write", "edit"):
            raise BlockedError(
                "ACTIVE_LIMIT",
                f"Blocked write: active limit '{eid}' on task '{task_id}' ({lim.get('text')}).",
            )

    scope_rules: List[str] = task_doc.get("scope") or []
    if scope_rules:
        allowed_in_scope = False
        if repo_loc is not None:
            hit_rid, hit_rel = repo_loc
            allowed_in_scope = matches_task_scope(
                hit_rid,
                hit_rel,
                scope_rules,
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
                f"Blocked write to '{disp}': outside task '{task_id}' allowed scope {scope_rules}.",
                details={"path": disp, "allowed_scope": scope_rules},
            )

    return {"allowed": True, "task_id": task_id, "path": target_path}


def check_stop_guard(store: ProjectStore, task_id: Optional[str]) -> Dict[str, Any]:
    """Completion gate for Stop hooks: allow stopping if PAUSED, block premature finish if verification is STALE/FAILED."""
    if task_id is None:
        return {"allowed": True, "reason": "No active task bound."}

    task_doc = load_task(store, task_id)
    if task_doc["control"]["state"] in ("PAUSED", "CLOSED"):
        return {"allowed": True, "task_id": task_id, "reason": f"Task is {task_doc['control']['state']}."}

    has_receipt = store.receipt_file(task_id).is_file()
    verify_cmd = task_doc.get("verify_cmd")
    if not has_receipt and not verify_cmd:
        return {"allowed": True, "task_id": task_id, "reason": "No verification gate configured."}

    snap = capture_workspace(
        store,
        scope_rules=task_doc.get("scope") or None,
        required_repos=task_doc.get("repositories"),
    )
    spec_view = inspect_specs(store, task_id, required_purposes=task_doc.get("required_specs") or [])
    ver = evaluate_receipt(store, task_doc, snap, spec_view)

    if ver["status"] != "VALID_PASS":
        cmd_hint = verify_cmd or ver["command"] or "<test-command>"
        reasons = "; ".join(ver["stale_reasons"]) or f"{ver['verdict']}/{ver['applicability']}"
        raise BlockedError(
            "VERIFICATION_REQUIRED_BEFORE_STOP",
            f"Cannot finish turn with unverified changes on task '{task_id}' ({reasons}). "
            f"Run `devstatus verify -t {task_id} -- {cmd_hint}` before stopping.",
            details={"verification": {k: v for k, v in ver.items() if k != "receipt"}},
        )

    return {"allowed": True, "task_id": task_id, "verification": ver["status"]}
