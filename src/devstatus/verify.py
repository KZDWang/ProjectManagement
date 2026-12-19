"""Execute verification commands with before/after workspace hashing, command pinning, and receipt freshness checks."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import shlex
import signal
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .atomic import atomic_write_bytes, atomic_write_json, file_lock, load_json_file, now_utc_iso, sha256_bytes
from .errors import ValidationError
from .journal import TaskJournal
from .specs import inspect_specs
from .store import ProjectStore
from .workspace import WorkspaceSnapshot, capture_workspace, diff_against_manifest

RECEIPT_SCHEMA = "devstatus-receipt/2"
_SHELL_META = frozenset(" |&;<>()$`\"'\\\n\t")


def _tail_lines(text: str, max_lines: int = 25, max_chars: int = 2048) -> str:
    lines = text.strip().splitlines()
    snippet = "\n".join(lines[-max_lines:])
    if len(snippet) > max_chars:
        snippet = "..." + snippet[-(max_chars - 3) :]
    return snippet


def _canonical_cmd_tokens(raw_cmd: Any) -> Tuple[str, ...]:
    """Normalize a command string or argv list into comparable tokens."""
    if not raw_cmd:
        return ()
    if isinstance(raw_cmd, str):
        s = raw_cmd.strip()
        try:
            return tuple(shlex.split(s))
        except ValueError:
            return (s,)
    tokens = [str(x) for x in raw_cmd]
    if len(tokens) == 1:
        try:
            return tuple(shlex.split(tokens[0]))
        except ValueError:
            return (tokens[0].strip(),)
    return tuple(tokens)


def commands_equivalent(actual_cmd: Any, required_cmd: Any) -> bool:
    if not required_cmd:
        return True
    a_tok = _canonical_cmd_tokens(actual_cmd)
    r_tok = _canonical_cmd_tokens(required_cmd)
    if a_tok == r_tok:
        return True
    # Also accept matching basename when python executable path differs (e.g. `python3 tests/x.py` vs `/usr/bin/python3 tests/x.py`)
    if len(a_tok) == len(r_tok) and len(a_tok) >= 1:
        if Path(a_tok[0]).name == Path(r_tok[0]).name and a_tok[1:] == r_tok[1:]:
            return True
    return str(actual_cmd).strip() == str(required_cmd).strip()


def run_verification(
    store: ProjectStore,
    task_id: str,
    command: Sequence[str],
    *,
    timeout_seconds: int = 600,
) -> Dict[str, Any]:
    """Hash workspace before & after running `command` under task lock, save log locally, and emit Git-clean receipt.json."""
    task_path = store.task_file(task_id)
    if not task_path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    task_doc, _ = load_json_file(task_path)

    cmd_list = list(command)
    if cmd_list and cmd_list[0] == "--":
        cmd_list = cmd_list[1:]
    use_shell = False
    if not cmd_list:
        default_cmd = task_doc.get("verify_cmd")
        if default_cmd:
            if isinstance(default_cmd, str):
                if any(ch in default_cmd for ch in "|&;<>()$`"):
                    cmd_list = [default_cmd]
                    use_shell = True
                else:
                    cmd_list = shlex.split(default_cmd)
            else:
                cmd_list = list(default_cmd)
    if not cmd_list:
        raise ValidationError(
            "MISSING_VERIFY_COMMAND",
            "Provide a verification command after `--`, e.g. `devstatus verify -- pytest`.",
        )

    if not use_shell and len(cmd_list) == 1 and any(ch in cmd_list[0] for ch in _SHELL_META):
        use_shell = True

    scope_rules: List[str] = task_doc.get("scope") or []
    req_repos: Optional[List[str]] = task_doc.get("repositories")
    req_specs: List[str] = task_doc.get("required_specs") or []

    verify_lock = store.runtime_dir / "locks" / f"verify-{task_id}.lock"
    with file_lock(verify_lock, exclusive=True):
        before = capture_workspace(store, scope_rules=scope_rules or None, required_repos=req_repos)
        spec_view = inspect_specs(store, task_id, required_purposes=req_specs)

        start_ns = time.monotonic_ns()
        tested_at = now_utc_iso()
        try:
            proc = subprocess.Popen(
                cmd_list[0] if use_shell else cmd_list,
                shell=use_shell,
                cwd=str(store.workspace_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=dict(os.environ, DEVSTATUS_TASK=task_id),
            )
            try:
                out_b, err_b = proc.communicate(timeout=timeout_seconds)
                exit_code = proc.returncode
                combined_out = (
                    out_b.decode("utf-8", errors="replace")
                    + ("\n" if out_b and err_b else "")
                    + err_b.decode("utf-8", errors="replace")
                )
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                out_b, err_b = proc.communicate()
                exit_code = 124
                combined_out = (
                    out_b.decode("utf-8", errors="replace")
                    + "\n"
                    + err_b.decode("utf-8", errors="replace")
                    + f"\n[DevStatus] Command timed out after {timeout_seconds}s."
                )
        except FileNotFoundError as exc:
            raise ValidationError("COMMAND_NOT_FOUND", f"Verification executable not found: {cmd_list[0]}") from exc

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
    """Compare stored receipt.json against current workspace files, adopted specs, and required verify_cmd."""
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

    required_cmd = task_doc.get("verify_cmd")
    rec_cmd = receipt.get("command")

    if receipt.get("unstable") or receipt.get("input_sha256") != receipt.get("end_input_sha256"):
        applicability = "UNSTABLE"
        stale_reasons.append("Files mutated while verification command was running.")
    elif required_cmd and not commands_equivalent(rec_cmd, required_cmd):
        applicability = "COMMAND_MISMATCH"
        stale_reasons.append(f"Command mismatch: receipt ran `{rec_cmd}`, task requires `{required_cmd}`.")
    elif receipt.get("input_sha256") != current_sha:
        applicability = "STALE"
        touched = changed_files["modified"] + changed_files["added"] + changed_files["deleted"]
        if touched:
            preview = ", ".join(touched[:5]) + (f" (+{len(touched) - 5} more)" if len(touched) > 5 else "")
            stale_reasons.append(f"Inputs changed since receipt: {preview}")
        else:
            stale_reasons.append("Task scope rules or merge conflict state changed since receipt.")
    else:
        applicability = "MATCH"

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
        "command": rec_cmd,
        "required_command": required_cmd,
        "tested_at": receipt.get("tested_at"),
        "duration_ms": receipt.get("duration_ms"),
        "changed_files": changed_files,
        "spec_changes": spec_changes,
        "stale_reasons": stale_reasons,
        "failure_tail": receipt.get("failure_tail"),
        "log_file": str(store.logs_dir(task_id) / receipt["log_file"]) if receipt.get("log_file") else None,
        "receipt": receipt,
    }
