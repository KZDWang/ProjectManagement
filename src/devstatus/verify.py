"""Execute verification commands with before/after workspace hashing and evaluate receipt freshness."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import shlex
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence

from .atomic import atomic_write_bytes, atomic_write_json, load_json_file, now_utc_iso, sha256_bytes
from .errors import ValidationError
from .journal import TaskJournal
from .specs import inspect_specs
from .store import ProjectStore
from .workspace import WorkspaceSnapshot, capture_workspace, diff_against_manifest

RECEIPT_SCHEMA = "devstatus-receipt/2"


def _tail_lines(text: str, max_lines: int = 25, max_chars: int = 2048) -> str:
    lines = text.strip().splitlines()
    snippet = "\n".join(lines[-max_lines:])
    if len(snippet) > max_chars:
        snippet = "..." + snippet[-(max_chars - 3) :]
    return snippet


def run_verification(
    store: ProjectStore,
    task_id: str,
    command: Sequence[str],
    *,
    timeout_seconds: int = 600,
) -> Dict[str, Any]:
    """Hash workspace before & after running `command`, save full log locally, and emit Git-clean receipt.json."""
    task_path = store.task_file(task_id)
    if not task_path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    task_doc, _ = load_json_file(task_path)

    cmd_list = list(command)
    if cmd_list and cmd_list[0] == "--":
        cmd_list = cmd_list[1:]
    if not cmd_list:
        default_cmd = task_doc.get("verify_cmd")
        if default_cmd:
            cmd_list = shlex.split(default_cmd) if isinstance(default_cmd, str) else list(default_cmd)
    if not cmd_list:
        raise ValidationError(
            "MISSING_VERIFY_COMMAND",
            "Provide a verification command after `--`, e.g. `devstatus verify -- pytest`.",
        )

    scope_rules: List[str] = task_doc.get("scope") or []
    req_repos: Optional[List[str]] = task_doc.get("repositories")
    req_specs: List[str] = task_doc.get("required_specs") or []

    before = capture_workspace(store, scope_rules=scope_rules or None, required_repos=req_repos)
    spec_view = inspect_specs(store, task_id, required_purposes=req_specs)

    start_ns = time.monotonic_ns()
    tested_at = now_utc_iso()
    use_shell = len(cmd_list) == 1 and any(ch in cmd_list[0] for ch in " |&;<>()$`")
    try:
        proc = subprocess.run(
            cmd_list[0] if use_shell else cmd_list,
            shell=use_shell,
            cwd=str(store.workspace_root),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_seconds,
            env=dict(os.environ, DEVSTATUS_TASK=task_id),
        )
        exit_code = proc.returncode
        combined_out = (
            proc.stdout.decode("utf-8", errors="replace")
            + ("\n" if proc.stdout and proc.stderr else "")
            + proc.stderr.decode("utf-8", errors="replace")
        )
    except FileNotFoundError as exc:
        raise ValidationError("COMMAND_NOT_FOUND", f"Verification executable not found: {cmd_list[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        out_part = (exc.stdout or b"").decode("utf-8", errors="replace")
        err_part = (exc.stderr or b"").decode("utf-8", errors="replace")
        combined_out = f"{out_part}\n{err_part}\n[DevStatus] Command timed out after {timeout_seconds}s."

    duration_ms = int((time.monotonic_ns() - start_ns) // 1_000_000)
    after = capture_workspace(store, scope_rules=scope_rules or None, required_repos=req_repos)

    scope_mode = "task" if scope_rules else "workspace"
    start_sha = before.task_input_sha256 if scope_rules else before.workspace_sha256
    end_sha = after.task_input_sha256 if scope_rules else after.workspace_sha256
    recorded_files = after.scoped_files if scope_rules else after.all_files
    unstable = start_sha != end_sha

    log_bytes = combined_out.encode("utf-8")
    log_sha = sha256_bytes(log_bytes)
    safe_ts = tested_at.replace(":", "").replace(".", "")
    log_name = f"{safe_ts}-{secrets.token_hex(4)}.log"
    log_path = store.logs_dir(task_id) / log_name
    atomic_write_bytes(log_path, log_bytes, mode=0o600)

    verdict = "PASS" if (exit_code == 0 and not unstable) else "FAIL"
    cmd_display = cmd_list[0] if use_shell else shlex.join(cmd_list)

    receipt: Dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "task_id": task_id,
        "verdict": verdict,
        "exit_code": exit_code,
        "command": cmd_display,
        "tested_at": tested_at,
        "duration_ms": duration_ms,
        "scope_mode": scope_mode,
        "scope_rules": sorted(scope_rules),
        "input_sha256": start_sha,
        "end_input_sha256": end_sha,
        "unstable": unstable,
        "head_commits": {rid: info["head_sha"] for rid, info in after.repositories.items()},
        "spec_pins": spec_view["pins"],
        "files": recorded_files,
        "log_sha256": log_sha,
        "log_file": log_name,
        "failure_tail": _tail_lines(combined_out) if verdict != "PASS" else None,
    }
    atomic_write_json(store.receipt_file(task_id), receipt, pretty=True)

    # Record deterministic observation in the local task journal
    journal = TaskJournal(store, task_id)
    summary_text = (
        f"Verified `{cmd_display}` -> {verdict} (exit {exit_code}, {duration_ms}ms)"
        + ("; inputs mutated during run!" if unstable else "")
    )
    journal.append(
        {
            "kind": "CHECK",
            "object": "task",
            "actor": "verifier",
            "outcome": verdict,
            "text": summary_text,
            "evidence": _tail_lines(combined_out, max_lines=12, max_chars=1024) if verdict != "PASS" else f"log:{log_name}",
        },
        origin="TOOL",
        workspace_sha256=after.workspace_sha256,
    )

    return evaluate_receipt(store, task_doc, after, spec_view)


def evaluate_receipt(
    store: ProjectStore,
    task_doc: Dict[str, Any],
    snapshot: WorkspaceSnapshot,
    spec_view: Dict[str, Any],
) -> Dict[str, Any]:
    """Compare stored receipt.json against current workspace files and adopted specs."""
    task_id = task_doc["id"]
    receipt_path = store.receipt_file(task_id)
    if not receipt_path.is_file():
        return {
            "status": "MISSING",
            "verdict": "MISSING",
            "applicability": "NONE",
            "command": task_doc.get("verify_cmd"),
            "tested_at": None,
            "changed_files": {"added": [], "modified": [], "deleted": []},
            "spec_changes": [],
            "stale_reasons": ["No verification receipt recorded yet."],
            "receipt": None,
        }

    receipt, _ = load_json_file(receipt_path)
    scope_mode = receipt.get("scope_mode", "workspace")
    current_sha = snapshot.task_input_sha256 if (scope_mode == "task" and task_doc.get("scope")) else snapshot.workspace_sha256
    current_files = snapshot.scoped_files if (scope_mode == "task" and task_doc.get("scope")) else snapshot.all_files

    stale_reasons: List[str] = []
    changed_files = diff_against_manifest(current_files, receipt.get("files", {}))

    if receipt.get("unstable") or receipt.get("input_sha256") != receipt.get("end_input_sha256"):
        applicability = "UNSTABLE"
        stale_reasons.append("Files mutated while verification command was running.")
    elif receipt.get("input_sha256") != current_sha:
        applicability = "STALE"
        touched = changed_files["modified"] + changed_files["added"] + changed_files["deleted"]
        if touched:
            preview = ", ".join(touched[:5]) + (f" (+{len(touched) - 5} more)" if len(touched) > 5 else "")
            stale_reasons.append(f"Inputs changed since receipt: {preview}")
        else:
            stale_reasons.append("Repository HEAD or task scope rules changed since receipt.")
    else:
        applicability = "MATCH"

    # Cross-check adopted specifications against pins recorded when verification ran
    spec_changes: List[str] = []
    recorded_pins: Dict[str, Any] = receipt.get("spec_pins") or {}
    current_pins: Dict[str, Any] = spec_view.get("pins") or {}
    for purpose in sorted(set(recorded_pins) | set(current_pins)):
        old_p = recorded_pins.get(purpose)
        new_p = current_pins.get(purpose)
        if old_p != new_p:
            old_v = old_p["version"] if old_p else "none"
            new_v = new_p["version"] if new_p else "unadopted/drifted"
            msg = f"Spec '{purpose}' changed ({old_v} -> {new_v})"
            spec_changes.append(msg)
            stale_reasons.append(msg)
            if applicability == "MATCH":
                applicability = "STALE"

    verdict = receipt.get("verdict", "UNKNOWN")
    effective_status = "VALID_PASS" if (verdict == "PASS" and applicability == "MATCH") else (
        "STALE_PASS" if verdict == "PASS" else "FAILED"
    )

    return {
        "status": effective_status,
        "verdict": verdict,
        "applicability": applicability,
        "exit_code": receipt.get("exit_code"),
        "command": receipt.get("command"),
        "tested_at": receipt.get("tested_at"),
        "duration_ms": receipt.get("duration_ms"),
        "changed_files": changed_files,
        "spec_changes": spec_changes,
        "stale_reasons": stale_reasons,
        "failure_tail": receipt.get("failure_tail"),
        "log_file": str(store.logs_dir(task_id) / receipt["log_file"]) if receipt.get("log_file") else None,
        "receipt": receipt,
    }
