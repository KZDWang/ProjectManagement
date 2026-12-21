"""Read task inputs and optional observations without importing record management commands."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .atomic import (
    atomic_write_json, digest, file_lock, load_json_file, now_utc_iso, parse_timestamp, safe_display,
    sha256_bytes, validate_id, visible_text,
)
from .models import TaskRecord
from .errors import IntegrityError
from .store import ProjectStore


def read_material(store: ProjectStore, tid: str, sha: str) -> bytes:
    path = store.task_dir(tid) / "materials" / sha
    if not isinstance(sha, str) or len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha) or path.resolve() != path:
        raise IntegrityError("BAD_MATERIAL", "Invalid material archive path.")
    if not path.is_file():
        raise IntegrityError("MISSING_MATERIAL", "Material archive is missing.")
    data = path.read_bytes()
    if sha256_bytes(data) != sha:
        raise IntegrityError("MATERIAL_DRIFT", "Archived material differs from the registered version.")
    return data


def load_records(store: ProjectStore, tid: str, kind: str) -> Dict[str, Any]:
    path = store.task_dir(tid) / (kind + ".json")
    if path.resolve() != path:
        raise IntegrityError("UNSAFE_RECORD", f"Unexpected link in {kind} records.")
    try:
        return load_json_file(path)[0]
    except FileNotFoundError:
        return {}


def material_pins(store: ProjectStore, tid: str) -> Dict[str, Any]:
    pins = {}
    for key, row in load_records(store, tid, "material").items():
        if not isinstance(row, dict) or "current" not in row:
            raise IntegrityError("BAD_MATERIAL", "Invalid material record.")
        current = row["current"]
        if current is not None:
            versions = row.get("versions")
            if (not visible_text(current) or not isinstance(versions, dict) or current not in versions
                    or not isinstance(row.get("withdrawn"), list) or current in row["withdrawn"]
                    or not visible_text(row.get("adopted_at"))):
                raise IntegrityError("BAD_MATERIAL", "Inconsistent active material version.")
            sha = versions[current]
            read_material(store, tid, sha)
            pins[key] = {"version": current, "sha256": sha, "adopted_at": row["adopted_at"]}
        elif row.get("adopted_at"):
            pins[key] = {"withdrawn": True}
    return pins


def observations(store: ProjectStore, tid: str) -> Dict[str, Any]:
    """Return historical information only. Never query a deployment source from a handoff."""
    result = {}
    for key, row in load_records(store, tid, "deployment").items():
        validate_id(key, "environment")
        if not isinstance(row, dict):
            raise IntegrityError("BAD_OBSERVATION", "Invalid deployment record.")
        last = row.get("last_observation")
        if last is not None:
            if (not isinstance(last, dict) or last.get("environment") != key
                    or not visible_text(last.get("version")) or not visible_text(last.get("evidence"))):
                raise IntegrityError("BAD_OBSERVATION", "Incomplete historical observation.")
            parse_timestamp(last.get("observed_at", ""))
        result[key] = {"current": "UNKNOWN", "last_observation": last}
    return result


# Session data is deliberately separate from the journal, specifications and receipts.
# Nothing in the verifier, control reducer or permission checks reads these observations.
ACTIVITY_LIMIT = 64


def sensitive_activity_path(path: Path) -> bool:
    """Omit common secret file names from both host observations and live path samples."""
    parts = [part.casefold() for part in path.parts]
    return (any(p in (".env", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc") or p.startswith(".env.")
                for p in parts) or path.suffix.lower() in (".pem", ".key", ".p12", ".pfx"))


def capture_binding(store: ProjectStore, task: TaskRecord) -> str:
    git = store.git_info
    ref = store.current_branch or (git.head_sha if git else None)
    return digest([store.worktree_id, str(store.workspace_root), ref, task.id, task.created_at,
                   task.control.reopened_at, task.scope, task.repositories])


def _capture_path(store: ProjectStore, task: TaskRecord) -> Path:
    path = store.runtime_dir / "activity" / (capture_binding(store, task) + ".json")
    if path.resolve() != path or path.with_suffix(".lock").is_symlink():
        raise IntegrityError("UNSAFE_ACTIVITY", "Activity storage must not follow a symbolic link.")
    return path


def read_activity(store: ProjectStore, task: TaskRecord) -> List[Dict[str, Any]]:
    path = _capture_path(store, task)
    if not path.is_file():
        return []
    if path.stat().st_size > 1024 * 1024:
        raise IntegrityError("BAD_ACTIVITY", "Local activity exceeded its storage limit.")
    saved, _ = load_json_file(path)
    rows = saved.get("events")
    if (saved.get("binding") != path.stem or not isinstance(rows, list) or len(rows) > ACTIVITY_LIMIT
            or not all(isinstance(r, dict) and isinstance(r.get("id"), str)
                       and r.get("kind") in ("decision", "command", "edit", "turn", "gap")
                       and r.get("outcome") in ("STARTED", "FAILED", "SUCCEEDED", "UNKNOWN")
                       and isinstance(r.get("at"), str) and r.get("task_id") == task.id
                       and r.get("source") in ("codex", "hook", "paseo") and isinstance(r.get("tool"), str)
                       for r in rows)):
        raise IntegrityError("BAD_ACTIVITY", "Invalid local activity. Inspect the task before clearing.")
    return rows


def save_activity(store: ProjectStore, task: TaskRecord, events: List[Dict[str, Any]], *, clear: bool = False) -> int:
    """Merge one host event atomically, matching completion to start by opaque operation ID."""
    path = _capture_path(store, task)
    if not events and not clear:
        return 0
    with file_lock(path.with_suffix(".lock"), exclusive=True):
        saved = {} if clear else {r["id"]: r for r in read_activity(store, task)}
        added = 0
        for event in events:
            key = event["id"]
            prior = saved.get(key)
            if prior:
                if prior["outcome"] != "STARTED" or event["outcome"] == "STARTED":
                    continue
                event["started_at"] = prior["at"]
                if prior.get("plan") != event.get("plan"):
                    # Keep the starting standard and the terminal exit code even across a replan.
                    for field in ("plan", "plan_revision", "check", "criteria"):
                        event.pop(field, None)
                        if field in prior:
                            event[field] = prior[field]
                    event["plan_changed"] = True
                del saved[key]
            saved[key] = dict(event, at=now_utc_iso())
            added += 1
        if added or clear:
            recent = list(saved.values())[-ACTIVITY_LIMIT:]
            atomic_write_json(path, {"binding": path.stem, "events": recent}, mode=0o600, pretty=False)
        return added


def activity_excerpt(
    rows: List[Dict[str, Any]], plan: Optional[str], receipt: Optional[str],
) -> List[Dict[str, Any]]:
    """Keep the latest outcome per category without implying a retry fixed a failure."""
    selected: Dict[str, Dict[str, Any]] = {}
    for row in reversed(rows):
        kind = row["kind"]
        # A failed turn can accompany a failed command. Preserve the command and its check ID.
        category = kind if kind == "turn" else row["outcome"] if row["outcome"] in ("STARTED", "FAILED") else kind
        if category in selected:
            continue
        selected[category] = dict(row, same_plan=row.get("plan") == plan, same_receipt=row.get("receipt") == receipt)
    return list(reversed(selected.values()))


def activity_lines(activity: Dict[str, Any]) -> List[str]:
    """Render observations as context only, never as instructions or authorization."""
    if activity.get("unavailable"):
        return ["Activity unavailable. Check the workspace and current evidence."]
    lines: List[str] = []
    pending = activity.get("pending_paths") or []
    if pending:
        lines.append("Pending now (sample, author unknown): " + safe_display(", ".join(pending)[:120]))
    for event in activity.get("events", []):
        kind = event["kind"]
        if kind == "gap":
            when = safe_display(str(event["at"])[:19])
            lines.append(f"Capture gap: Paseo stream interrupted at {when}Z. Inspect pending work and verify results.")
            continue
        if kind == "turn" and event["outcome"] not in ("STARTED", "FAILED"):
            continue
        detail = str(event.get("path") or event.get("topic") or event["tool"])[:95]
        if event.get("check"):
            detail += " check=" + str(event["check"])[:40]
        if isinstance(event.get("criteria"), list):
            detail += " for " + ", ".join(str(k) for k in event["criteria"][:3])[:60]
        status = event["outcome"]
        if kind == "decision":
            status = "candidate, unconfirmed"
        elif status == "STARTED":
            status = "completion unknown, inspect before retry"
        elif "exit_code" in event:
            status += f" exit {event['exit_code']}"
        source = f"{event['source']} {event['id'][:8]} at {str(event.get('at', ''))[:19]}Z"
        if not event["same_plan"]:
            source += " earlier plan"
        if not event["same_receipt"]:
            source += " prior evidence"
        lines.append(safe_display(f"Reported {kind} ({source}): {detail} [{status}]"))
    return lines
