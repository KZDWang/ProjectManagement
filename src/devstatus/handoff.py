"""Proof-carrying handoff assembly, 32 KiB context bounding, 400-token brief capsule, and AgentSlot polling."""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from .atomic import atomic_write_json, digest, load_json_file, safe_display
from .errors import DevStatusError
from .journal import TaskJournal
from .models import HANDOFF_SCHEMA, TaskRecord, VerificationEval, WorktreeClaim
from .specs import inspect_specs
from .store import ProjectStore
from .tasks import get_claims, load_task, unmet_dependencies
from .verify import evaluate_receipt
from .workspace import capture_workspace, matches_task_scope

HANDOFF_BUDGET_BYTES = 32768
BRIEF_MAX_CHARS = 1500
_BLOCKING_SPEC_CODES = frozenset(
    {
        "MISSING_REQUIRED_SPEC",
        "UNADOPTED_DRAFT_ONLY",
        "SPEC_DRIFT",
        "SPEC_FILE_MISSING",
        "BROKEN_REFERENCE",
        "MISSING_ANCHOR",
    }
)


def _wire_len(obj: Any) -> int:
    return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))


RELATED_FAILURE_LIMIT = 3
_RELATED_SCAN_MAX_TASKS = 100


def related_failures(store: ProjectStore, task: TaskRecord, *, limit: int = RELATED_FAILURE_LIMIT) -> List[Dict[str, Any]]:
    """Recall failed attempts from OTHER tasks whose recorded files fall inside this task's scope.

    Matching is structural (file paths recorded on the failure vs. this task's scope globs), so it needs no
    embeddings and stays deterministic. Tasks without a scope get no recall: every path would match.
    """
    if not task.scope:
        return []
    repos = store.repositories
    known = set(repos)
    default_repo = "default" if "default" in repos else sorted(repos)[0]
    single = list(repos) == ["default"]

    def _in_scope(qualified: str) -> bool:
        rid, rel = (default_repo, qualified)
        if not single and ":" in qualified:
            rid, _, rel = qualified.partition(":")
        return matches_task_scope(rid, rel, task.scope, default_repo=default_repo, known_repos=known)

    hits: List[Dict[str, Any]] = []
    def _last_activity(tid: str) -> float:
        stamps = [d.stat().st_mtime for d in (store.journal_dir(tid), store.journal_mirror_dir(tid)) if d.is_dir()]
        return max(stamps, default=0.0)

    # Most recently active tasks first (task IDs do not sort by age: T-100 < T-11).
    others = sorted((t for t in store.list_task_ids() if t != task.id), key=_last_activity, reverse=True)
    others = others[:_RELATED_SCAN_MAX_TASKS]
    cache_path = store.runtime_dir / "recall-cache.json"
    try:
        cache: Dict[str, Any] = load_json_file(cache_path)[0] if cache_path.is_file() else {}
    except DevStatusError:
        cache = {}
    fresh: Dict[str, Any] = {}
    for tid in others:
        # Key on directory state: adding, replacing, or removing event files changes a directory's mtime.
        key = [
            [d.stat().st_mtime_ns, sum(1 for _ in d.iterdir())] if d.is_dir() else None
            for d in (store.journal_dir(tid), store.journal_mirror_dir(tid))
        ]
        entry = cache.get(tid)
        if isinstance(entry, dict) and entry.get("key") == key and isinstance(entry.get("failed"), list):
            failed = entry["failed"]
        else:
            try:
                failed = TaskJournal(store, tid).show()["state"]["failed_attempts"]
            except DevStatusError:
                continue
        fresh[tid] = {"key": key, "failed": failed}
        for row in failed:
            matched = [p for p in row.get("paths") or [] if _in_scope(p)]
            if matched:
                hits.append({**row, "task_id": tid, "matched_paths": matched[:5]})
    if fresh != {k: cache.get(k) for k in fresh}:
        try:
            atomic_write_json(cache_path, fresh, pretty=False, mode=0o600)
        except OSError:
            pass
    hits.sort(key=lambda h: str(h["at"]), reverse=True)
    return hits[:limit]


def _over_budget_packet(packet: Dict[str, Any], events: List[Dict[str, Any]], budget: int) -> Dict[str, Any]:
    """Compact packet for tasks whose control notes alone exceed the budget: still says why it stopped and where to look."""
    tid = packet["task"]["id"]
    recheck = [f"devstatus handoff {tid} --unbounded", f"devstatus history {tid}"]
    summary = packet.get("journal_summary", {})
    core: Dict[str, Any] = {
        k: packet[k]
        for k in ("schema", "project", "worktree", "branch", "control", "claim", "verification", "adopted_specs", "draft_specs")
        if k in packet
    }
    core["task"] = {k: v for k, v in packet["task"].items() if k != "description"}
    core["status"] = "REVIEW_REQUIRED"
    core["can_continue"] = False
    core["execution"] = "NOT_GRANTED"
    core["allowed_actions"] = ["read"]
    core["blockers"] = list(packet.get("blockers", [])) + [
        {"code": "CONTEXT_OVER_BUDGET", "reason": f"Task notes exceed the {budget // 1024} KiB handoff budget.", "recheck": recheck}
    ]
    core["journal_summary"] = {
        "count": summary.get("count"),
        "head": summary.get("head"),
        "cursor": summary.get("cursor"),
        "pending": summary.get("pending", []),
        "failed_attempts": [],
        "conflicts": summary.get("conflicts", []),
    }
    core["working_notes"] = {"choices": {}, "decisions": {}, "limits": {}}
    core["upcoming"] = []
    core["related_failures"] = []
    core["events"] = []
    core["context_budget"] = {"max_bytes": budget, "dropped_events": len(events), "abbreviated_events": 0}
    core["next_step"] = (
        "STOP — task notes are too large for a handoff, so continuing is not granted. "
        f"Review them with `{recheck[0]}` or `{recheck[1]}`."
    )
    return core


def _bound_handoff_events(packet: Dict[str, Any], budget: int = HANDOFF_BUDGET_BYTES) -> Dict[str, Any]:
    events = list(packet.pop("events", []))
    packet["events"] = []
    remaining = budget - (_wire_len(packet) + 512)
    if remaining < 0:
        return _over_budget_packet(packet, events, budget)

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
    packet["context_budget"] = {
        "max_bytes": budget,
        "dropped_events": len(events) - len(packet["events"]),
        "abbreviated_events": abbreviated,
    }
    return packet


def _derive_next_step(
    store: ProjectStore,
    task: TaskRecord,
    claim: Optional[WorktreeClaim],
    unmet_deps: List[Dict[str, str]],
    conflicts: List[str],
    pending_attempts: List[str],
    spec_issues: List[Dict[str, Any]],
    verification: VerificationEval,
    latest_journal_next: Optional[str],
) -> Tuple[List[str], str]:
    ctrl = task.control
    if ctrl.state == "PAUSED":
        return (
            ["read", "inspect"],
            f"STOP — Task is PAUSED by {ctrl.by}: \"{ctrl.reason}\". Wait for `devstatus task resume {task.id}`.",
        )
    if ctrl.state == "CLOSED":
        return (
            ["read"],
            f"Task '{task.id}' is CLOSED. Run `devstatus task reopen {task.id}` before making new changes.",
        )
    if claim is not None and claim.worktree != store.worktree_id:
        return (
            ["read"],
            f"STOP — Claimed in another worktree ({claim.worktree}). Pick another task or switch worktree.",
        )
    if unmet_deps:
        dep_names = ", ".join(f"{d['task_id']} ({d['state']})" for d in unmet_deps)
        return (["read"], f"Blocked by unfinished dependencies: {dep_names}.")
    if conflicts:
        return (
            ["read", "resolve_conflicts"],
            f"Resolve Git merge conflicts before continuing: {', '.join(conflicts[:5])}.",
        )
    if pending_attempts:
        return (
            ["read", "resolve_attempt"],
            f"Unresolved attempt {pending_attempts[0]} in progress; inspect outcome and record RESULT before retrying.",
        )
    if any(i["code"] in _BLOCKING_SPEC_CODES for i in spec_issues):
        return (
            ["read", "draft_spec"],
            f"Required specification is unadopted, drifted, or has broken links. Ask owner to run `devstatus spec adopt -t {task.id} <file>`.",
        )

    cmd_hint = task.verify_cmd or verification.command or "<test-cmd>"
    if verification.verdict == "FAIL":
        return (
            ["read", "edit_in_scope", "verify", "log"],
            f"Fix failing verification (`{cmd_hint}`) and re-run `devstatus verify -t {task.id} -- {cmd_hint}`.",
        )
    if verification.applicability in ("STALE", "UNSTABLE", "COMMAND_MISMATCH") or (
        verification.verdict == "MISSING" and task.verify_cmd
    ):
        return (
            ["read", "edit_in_scope", "verify", "log"],
            latest_journal_next
            or f"Verification is {verification.verdict}/{verification.applicability}. Run `devstatus verify -t {task.id} -- {cmd_hint}`.",
        )
    if verification.verdict == "MISSING":
        return (
            ["read", "edit_in_scope", "verify", "log", "close"],
            latest_journal_next
            or "No verification is configured and nothing has been tested. Add one with `devstatus verify -- <cmd>` "
            "or close without verification.",
        )
    return (
        ["read", "edit_in_scope", "verify", "log", "close"],
        latest_journal_next
        or "Verification passed and matches current inputs. Ready for next edit or `devstatus task close`.",
    )


def assemble_handoff(store: ProjectStore, task_id: str, *, bounded: bool = True) -> Dict[str, Any]:
    """Assemble proof-carrying task handoff from Git inputs, adopted specs, receipt, claims, and journal."""
    task = load_task(store, task_id)
    snapshot = capture_workspace(
        store,
        scope_rules=task.scope or None,
        required_repos=task.repositories,
    )
    spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
    verification = evaluate_receipt(store, task, snapshot, spec_view)
    journal_view = TaskJournal(store, task_id).show(current_workspace_sha256=snapshot.workspace_sha256)
    j_state = journal_view["state"]

    claim = get_claims(store).get(task_id)
    unmet_deps = unmet_dependencies(store, task)

    blockers: List[Dict[str, Any]] = []
    if task.control.state == "PAUSED":
        blockers.append({"code": "TASK_PAUSED", "reason": task.control.reason, "by": task.control.by})
    elif task.control.state == "CLOSED":
        blockers.append({"code": "TASK_CLOSED", "reason": task.control.reason})
        if unmet_deps:
            blockers.append({"code": "UPSTREAM_REOPENED_RECHECK", "dependencies": unmet_deps})
    if claim is not None and claim.worktree != store.worktree_id:
        blockers.append({"code": "CLAIMED_BY_OTHER_WORKTREE", "worktree": claim.worktree, "owner": claim.owner})
    if unmet_deps:
        blockers.append({"code": "UNMET_DEPENDENCIES", "dependencies": unmet_deps})
    if snapshot.conflicts:
        blockers.append({"code": "GIT_MERGE_CONFLICTS", "files": snapshot.conflicts})
    if j_state["pending"]:
        blockers.append({"code": "UNRESOLVED_ATTEMPT", "pending_ids": j_state["pending"]})
    for issue in spec_view["issues"]:
        if issue["code"] in _BLOCKING_SPEC_CODES:
            blockers.append(issue)

    allowed_actions, next_step = _derive_next_step(
        store,
        task,
        claim,
        unmet_deps,
        snapshot.conflicts,
        j_state["pending"],
        spec_view["issues"],
        verification,
        j_state["latest_next_step"],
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
            "id": task.id,
            "title": task.title,
            "description": task.description,
            "scope": list(task.scope),
            "depends_on": list(task.depends_on),
            "verify_cmd": task.verify_cmd,
        },
        "control": task.control.to_dict(),
        "claim": claim.to_dict() if claim else None,
        "can_continue": len(blockers) == 0,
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
        "verification": verification.to_dict(include_receipt=False),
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
            "conflicts": j_state.get("conflicts", []),
        },
        "related_failures": [
            {k: r[k] for k in ("task_id", "id", "text", "matched_paths", "at") if k in r}
            for r in related_failures(store, task)
        ],
        "upcoming": sorted(
            (
                {k: v for k, v in item.items() if k in ("id", "kind", "object", "action", "text", "effective_at")}
                for item in j_state.get("scheduled", {}).values()
            ),
            key=lambda u: str(u.get("effective_at")),
        ),
        "next_step": next_step,
        "events": j_state["history"],
    }

    if bounded:
        packet = _bound_handoff_events(packet, budget=HANDOFF_BUDGET_BYTES)

    packet["state_sha256"] = digest({k: v for k, v in packet.items() if k != "state_sha256"})
    return packet


def render_brief(packet: Dict[str, Any], *, max_chars: int = BRIEF_MAX_CHARS) -> str:
    """Render a <=1,500-char (~400-token) prompt-cache-friendly factual capsule for SessionStart."""
    task = packet.get("task") or {}
    ctrl = packet.get("control") or {"state": task.get("state", "UNKNOWN"), "by": "?", "reason": ""}
    ver = packet.get("verification") or {"verdict": "UNKNOWN", "applicability": None, "stale_reasons": []}
    lines: List[str] = []

    branch_part = f" | Branch: {packet['branch']}" if packet.get("branch") else ""
    claim = packet.get("claim")
    claim_part = ""
    if claim:
        where = (
            "this worktree"
            if claim.get("worktree") == packet.get("worktree")
            else f"OTHER worktree ({claim.get('worktree')})"
        )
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
        v_line = (
            "Verification: NOT RUN (verify_cmd set, no receipt yet)"
            if task.get("verify_cmd")
            else "Verification: NOT CONFIGURED (no verify_cmd, nothing tested)"
        )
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

    upcoming = packet.get("upcoming") or []
    if upcoming:
        up_str = "; ".join(
            f"{u.get('kind')} {u.get('action', '')} from {u.get('effective_at')}: {safe_display(str(u.get('text', ''))[:100])}"
            for u in upcoming[:3]
        )
        lines.append("Upcoming (not yet in effect): " + up_str)

    blockers = packet.get("blockers") or []
    if blockers:
        lines.append("Blockers: " + ", ".join(b["code"] for b in blockers))
        for b in blockers:
            if b.get("recheck"):
                lines.append("Review with: " + " | ".join(b["recheck"]))

    failed = (packet.get("journal_summary") or {}).get("failed_attempts") or []
    if failed:
        avoid = " | ".join(
            f"[{f['id']}] {safe_display(f['text'][:140])}" + (f" (x{f['count']})" if f.get("count", 1) > 1 else "")
            for f in failed[-2:]
        )
        lines.append(f"Prior failed attempts (do not repeat): {avoid}")

    related = packet.get("related_failures") or []
    if related:
        rel_str = " | ".join(f"[{r['task_id']}/{r['id']}] {safe_display(r['text'][:100])}" for r in related)
        lines.append(f"Related failures in other tasks (same files): {rel_str}")

    conflicts = packet.get("journal_summary", {}).get("conflicts") or []
    if conflicts:
        lines.append(
            "Journal merge conflicts (ignored events): "
            + ", ".join(f"{c['id']} ({c['code']})" for c in conflicts[:3])
        )

    lines.append("Next step: " + safe_display(str(packet.get("next_step", ""))))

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
