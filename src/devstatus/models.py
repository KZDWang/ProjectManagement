"""Typed, immutable domain models serialized to deterministic JSON at storage boundaries."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .errors import ValidationError

TASK_SCHEMA = "devstatus-task/2"
CLAIMS_SCHEMA = "devstatus-claims/2"
HANDOFF_SCHEMA = "devstatus-handoff/2"
CONTROL_STATES = frozenset({"ACTIVE", "PAUSED", "CLOSED"})


@dataclass(frozen=True)
class TaskControl:
    state: str
    reason: str
    by: str
    updated_at: str
    reopened_at: Tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TaskControl":
        state = str(raw.get("state", "ACTIVE"))
        if state not in CONTROL_STATES:
            raise ValidationError("INVALID_CONTROL_STATE", f"Unsupported control state '{state}'.")
        return cls(
            state=state,
            reason=str(raw.get("reason", "")),
            by=str(raw.get("by", "owner")),
            updated_at=str(raw.get("updated_at", "")),
            reopened_at=tuple(raw.get("reopened_at") or []),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "by": self.by,
            "updated_at": self.updated_at,
            "reopened_at": list(self.reopened_at),
        }


@dataclass(frozen=True)
class TaskRecord:
    id: str
    title: str
    description: str
    scope: Tuple[str, ...]
    repositories: Optional[Tuple[str, ...]]
    depends_on: Tuple[str, ...]
    required_specs: Tuple[str, ...]
    verify_cmd: Optional[str]
    control: TaskControl
    created_at: str
    verify_inputs: Tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], *, expected_id: Optional[str] = None) -> "TaskRecord":
        if raw.get("schema") != TASK_SCHEMA:
            raise ValidationError("INVALID_TASK_SCHEMA", f"Unsupported task schema: {raw.get('schema')}")
        tid = str(raw.get("id", ""))
        if expected_id is not None and tid != expected_id:
            raise ValidationError("INVALID_TASK_FILE", f"Task ID mismatch: expected '{expected_id}', found '{tid}'.")
        repos_raw = raw.get("repositories")
        repos = tuple(str(r) for r in repos_raw) if isinstance(repos_raw, list) else None
        v_cmd = raw.get("verify_cmd")
        return cls(
            id=tid,
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            scope=tuple(str(s) for s in (raw.get("scope") or [])),
            repositories=repos,
            depends_on=tuple(str(d) for d in (raw.get("depends_on") or [])),
            required_specs=tuple(str(s) for s in (raw.get("required_specs") or [])),
            verify_cmd=str(v_cmd) if isinstance(v_cmd, str) and v_cmd.strip() else None,
            control=TaskControl.from_dict(raw.get("control") or {}),
            created_at=str(raw.get("created_at", "")),
            verify_inputs=tuple(raw.get("verify_inputs") or ()),
        )

    def with_control(self, control: TaskControl) -> "TaskRecord":
        return TaskRecord(
            id=self.id,
            title=self.title,
            description=self.description,
            scope=self.scope,
            repositories=self.repositories,
            depends_on=self.depends_on,
            required_specs=self.required_specs,
            verify_cmd=self.verify_cmd,
            control=control,
            created_at=self.created_at,
            verify_inputs=self.verify_inputs,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": TASK_SCHEMA,
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "scope": list(self.scope),
            "repositories": list(self.repositories) if self.repositories is not None else None,
            "depends_on": list(self.depends_on),
            "required_specs": list(self.required_specs),
            "verify_cmd": self.verify_cmd,
            "control": self.control.to_dict(),
            "created_at": self.created_at,
            **({"verify_inputs": list(self.verify_inputs)} if self.verify_inputs else {}),
        }


@dataclass(frozen=True)
class WorktreeClaim:
    task_id: str
    worktree: str
    branch: Optional[str]
    owner: str
    scope: Tuple[str, ...]
    claimed_at: str

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "WorktreeClaim":
        br = raw.get("branch")
        return cls(
            task_id=str(raw.get("task_id", "")),
            worktree=str(raw.get("worktree", "")),
            branch=str(br) if isinstance(br, str) else None,
            owner=str(raw.get("owner", "agent")),
            scope=tuple(str(s) for s in (raw.get("scope") or [])),
            claimed_at=str(raw.get("claimed_at", "")),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "worktree": self.worktree,
            "branch": self.branch,
            "owner": self.owner,
            "scope": list(self.scope),
            "claimed_at": self.claimed_at,
        }


@dataclass(frozen=True)
class VerificationEval:
    status: str
    verdict: str
    applicability: str
    exit_code: Optional[int]
    command: Optional[str]
    required_command: Optional[str]
    tested_at: Optional[str]
    duration_ms: Optional[int]
    changed_files: Dict[str, List[str]] = field(
        default_factory=lambda: {"added": [], "modified": [], "deleted": []}
    )
    spec_changes: List[str] = field(default_factory=list)
    stale_reasons: List[str] = field(default_factory=list)
    failure_tail: Optional[str] = None
    log_file: Optional[str] = None
    receipt: Optional[Dict[str, Any]] = None
    acceptance: Dict[str, Any] = field(default_factory=dict)
    snapshot_warning: Optional[str] = None

    def to_dict(self, *, include_receipt: bool = True) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "status": self.status,
            "verdict": self.verdict,
            "acceptance": self.acceptance,
            "applicability": self.applicability,
            "exit_code": self.exit_code,
            "command": self.command,
            "required_command": self.required_command,
            "tested_at": self.tested_at,
            "duration_ms": self.duration_ms,
            "changed_files": self.changed_files,
            "spec_changes": list(self.spec_changes),
            "stale_reasons": list(self.stale_reasons),
            "snapshot_warning": self.snapshot_warning,
            "failure_tail": self.failure_tail,
            "log_file": self.log_file,
        }
        if include_receipt:
            data["receipt"] = self.receipt
        return data
