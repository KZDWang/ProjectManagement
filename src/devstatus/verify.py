"""Execute verification commands with before/after workspace hashing, command pinning, and receipt freshness checks."""
from __future__ import annotations

import os
import secrets
import shlex
import signal
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .acceptance import coverage, history, reconcile
from .atomic import digest, atomic_write_bytes, atomic_write_json, file_lock, load_json_file, now_utc_iso, sha256_bytes
from .policy import running_in_agent_session
from .errors import BlockedError, DevStatusError, ValidationError
from .journal import TaskJournal
from .models import TaskRecord, VerificationEval
from .evidence import material_pins
from .snapshots import green_warning, record_green
from .specs import inspect_specs
from .store import ProjectStore
from .workspace import WorkspaceSnapshot, capture_workspace, changed_paths_in_scope, diff_against_manifest, verification_manifest

RECEIPT_SCHEMA = "devstatus-receipt/3"
_SHELL_META = frozenset(" |&;<>()$`\"'\\\n\t")


def _tail_lines(text: str, max_lines: int = 25, max_chars: int = 2048) -> str:
    lines = text.strip().splitlines()
    snippet = "\n".join(lines[-max_lines:])
    if len(snippet) > max_chars:
        snippet = "..." + snippet[-(max_chars - 3) :]
    return snippet


def _canonical_cmd_tokens(raw_cmd: Any) -> Tuple[str, ...]:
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
    return a_tok == r_tok


def _resolve_command(task: TaskRecord, command: Sequence[str]) -> Tuple[List[str], bool]:
    """Turn CLI args (or the task's verify_cmd) into an argv list plus a shell flag."""
    cmd_list = list(command)
    if cmd_list and cmd_list[0] == "--":
        cmd_list = cmd_list[1:]
    use_shell = False
    if not cmd_list and task.verify_cmd:
        if any(ch in task.verify_cmd for ch in "|&;<>()$`"):
            cmd_list = [task.verify_cmd]
            use_shell = True
        else:
            cmd_list = shlex.split(task.verify_cmd)
    if not cmd_list:
        raise ValidationError(
            "MISSING_VERIFY_COMMAND",
            "Provide a verification command after `--`, e.g. `devstatus verify -- pytest`.",
        )
    if not use_shell and len(cmd_list) == 1 and any(ch in cmd_list[0] for ch in _SHELL_META):
        use_shell = True
    return cmd_list, use_shell


def _execute(
    store: ProjectStore,
    task: TaskRecord,
    cmd_list: List[str],
    use_shell: bool,
    timeout_seconds: int,
) -> Dict[str, Any]:
    """Run the command between two workspace captures; caller must hold the per-task verify lock."""
    before = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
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
            env=dict(os.environ, DEVSTATUS_TASK=task.id, **({"PYTHONDONTWRITEBYTECODE": "1"} if store.personal else {})),
        )
        try:
            out_b, err_b = proc.communicate(timeout=timeout_seconds)
            exit_code = proc.returncode
            suffix = ""
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            out_b, err_b = proc.communicate()
            exit_code = 124
            suffix = f"\n[DevStatus] Command timed out after {timeout_seconds}s."
    except FileNotFoundError as exc:
        raise ValidationError("COMMAND_NOT_FOUND", f"Verification executable not found: {cmd_list[0]}") from exc

    combined_out = (
        out_b.decode("utf-8", errors="replace")
        + ("\n" if out_b and err_b else "")
        + err_b.decode("utf-8", errors="replace")
        + suffix
    )
    duration_ms = int((time.monotonic_ns() - start_ns) // 1_000_000)
    after = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
    start_sha, _, missing_before = verification_manifest(store, task, before)
    end_sha, files, missing_after = verification_manifest(store, task, after)
    return {
        "before": before,
        "after": after,
        "start_sha": start_sha,
        "end_sha": end_sha,
        "unstable": start_sha != end_sha or missing_before != missing_after,
        "files": files,
        "exit_code": exit_code,
        "output": combined_out,
        "tested_at": tested_at,
        "duration_ms": duration_ms,
        "display": cmd_list[0] if use_shell else shlex.join(cmd_list),
        "argv": list(cmd_list),
        "shell": use_shell,
    }


def _execute_plan(
    store: ProjectStore, task: TaskRecord, cmd_list: List[str], use_shell: bool,
    timeout: int, specs: Dict[str, Any],
) -> Dict[str, Any]:
    plan = coverage(store, task, specs)
    materials = material_pins(store, task.id)
    # These are observations at start, not attribution of pre-existing edits to a caller.
    pending = changed_paths_in_scope(store, task, limit=41, include_last_commit=False)
    run = _execute(store, task, cmd_list, use_shell, timeout)
    run["observed"] = {"agent_session": running_in_agent_session(), "pending_paths": pending[:40],
                       "truncated": len(pending) > 40}
    run["materials"] = materials
    run["plan"] = plan["version"]
    run["checks"] = []
    if not plan["reviewed"] or run["unstable"] or run["exit_code"] or not commands_equivalent(run["display"], task.verify_cmd):
        return run
    for key, command in plan["checks"].items():
        check = _execute(store, task, shlex.split(command), False, timeout)
        run["checks"].append({"id": key, "input": check["start_sha"], "exit_code": check["exit_code"],
                              "output_sha256": sha256_bytes(check["output"].encode())})
        run["duration_ms"] += check["duration_ms"]
        run["output"] += f"\n[{key}] exit {check['exit_code']}\n" + check["output"]
        run["after"] = check["after"]
        run["files"] = check["files"]
        run["end_sha"] = check["end_sha"]
        if check["unstable"] or run["start_sha"] != check["start_sha"]:
            run["unstable"] = True
            break
    return run


def _pin_last_green(
    store: ProjectStore, task: TaskRecord, receipt: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    def stable() -> bool:
        recheck = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
        specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
        return _assess(task, recheck, specs, receipt, store).status == "VALID_PASS"

    try:
        return record_green(store, task, stable), None
    except DevStatusError as exc:
        return None, exc.message
    except OSError as exc:
        return None, exc.strerror or str(exc) or type(exc).__name__


def run_verification(
    store: ProjectStore,
    task_id: str,
    command: Sequence[str],
    *,
    timeout_seconds: int = 600,
) -> VerificationEval:
    """Hash workspace before & after running `command` under task lock, save log locally, and emit Git-clean receipt.json."""
    task_path = store.task_file(task_id)
    if not task_path.is_file():
        raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
    raw_task, _ = load_json_file(task_path)
    task = TaskRecord.from_dict(raw_task, expected_id=task_id)
    cmd_list, use_shell = _resolve_command(task, command)
    if running_in_agent_session() and (not task.verify_cmd or (cmd_list, use_shell) != _resolve_command(task, [])):
        raise BlockedError("VERIFY_NOT_AUTHORIZED", "The agent may only execute the task's pinned command.")

    verify_lock = store.runtime_dir / "locks" / f"verify-{task_id}.lock"
    with file_lock(verify_lock, exclusive=True):
        spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
        run = _execute_plan(store, task, cmd_list, use_shell, timeout_seconds, spec_view)
        after: WorkspaceSnapshot = run["after"]
        exit_code = run["exit_code"]
        combined_out = run["output"]
        tested_at = run["tested_at"]
        cmd_display = run["display"]

        log_bytes = combined_out.encode("utf-8")
        safe_ts = tested_at.replace(":", "").replace(".", "")
        log_name = f"{safe_ts}-{secrets.token_hex(4)}.log"
        atomic_write_bytes(store.logs_dir(task_id) / log_name, log_bytes, mode=0o600)

        verdict = "PASS" if (exit_code == 0 and not run["unstable"]) else "FAIL"

        prior: Dict[str, Any] = {}
        if store.receipt_file(task_id).is_file():
            try:
                prior, _ = load_json_file(store.receipt_file(task_id))
            except DevStatusError:
                prior = {}
        last_green = prior.get("last_green")
        green_error: Optional[str] = prior.get("green_error")
        receipt: Dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "plan": run["plan"],
            "observed": run["observed"],
            "materials": run["materials"],
            "checks": run["checks"],
            "task_id": task_id,
            "verdict": verdict,
            "exit_code": exit_code,
            "command": cmd_display,
            "argv": run["argv"],
            "shell": run["shell"],
            "tested_at": tested_at,
            "duration_ms": run["duration_ms"],
            "scope_mode": "task" if task.scope else "workspace",
            "scope_rules": sorted(task.scope),
            "input_sha256": run["start_sha"],
            "end_input_sha256": run["end_sha"],
            "unstable": run["unstable"],
            "head_commits": {rid: info["head_sha"] for rid, info in after.repositories.items()},
            "spec_pins": spec_view["pins"],
            "files": run["files"],
            "verify_inputs": list(task.verify_inputs),
            "log_sha256": sha256_bytes(log_bytes),
            "log_file": log_name,
            "failure_tail": _tail_lines(combined_out) if verdict != "PASS" else None,
            "last_green": last_green,
        }
        if store.personal:
            receipt.update(mode="personal", binding=store.config["binding"], last_green=None, snapshot_policy="disabled")
            green_error = None
        final_specs = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
        if spec_view["issues"] or final_specs["issues"] or final_specs["pins"] != spec_view["pins"]:
            receipt["spec_invalid"] = True
        assessment = _assess(task, after, final_specs, receipt, store)
        failed_checks = [key for key, value in assessment.acceptance["items"].items() if value == "FAILED"]
        outcome = "PASS" if assessment.status == "VALID_PASS" else ("FAIL" if verdict == "FAIL" or failed_checks else "BLOCKED")
        receipt["verification_outcome"] = outcome
        # Preserve the evaluation made against this exact plan. Never use this summary
        # to judge current validity: _assess always reconciles the underlying evidence.
        if run["plan"]:
            receipt["evaluation"] = {
                "acceptance": assessment.acceptance["acceptance"],
                "criteria": {key: {"revision": item["revision"], "status": item["status"]}
                             for key, item in assessment.acceptance.get("criteria", {}).items()},
            }
        if failed_checks:
            receipt["failure_tail"] = _tail_lines("Failed required checks: " + ", ".join(failed_checks) + "\n" + combined_out)
        if assessment.status == "VALID_PASS" and not store.personal:
            fresh_green, green_error = _pin_last_green(store, task, receipt)
            receipt["last_green"] = fresh_green or last_green
        if green_error:
            receipt["green_error"] = green_error
        if prior:
            archive = store.task_dir(task_id) / "runs" / (digest(prior) + ".json")
            if not archive.exists():
                atomic_write_json(archive, prior)
        atomic_write_json(store.receipt_file(task_id), receipt, pretty=True)

        summary_text = (
            f"Verified `{cmd_display}` -> {outcome} (base exit {exit_code}, {run['duration_ms']}ms)"
            + (f" Failed checks: {', '.join(failed_checks)}." if failed_checks else "")
            + (f" {assessment.applicability}." if outcome == "BLOCKED" else "")
            + ("; inputs mutated during run!" if run["unstable"] else "")
        )
        event: Dict[str, Any] = {
            "kind": "CHECK",
            "object": "task",
            "actor": "verifier",
            "outcome": outcome,
            "text": summary_text,
            "evidence": _tail_lines(combined_out, max_lines=12, max_chars=1024) if outcome == "FAIL" else f"log:{log_name}",
        }
        if outcome != "PASS":
            event["paths"] = changed_paths_in_scope(store, task)
        TaskJournal(store, task_id).append(event, origin="TOOL", workspace_sha256=after.workspace_sha256)

        current = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
        return evaluate_receipt(store, task, current, inspect_specs(store, task_id, required_purposes=list(task.required_specs)))


def acceptance_report(store: ProjectStore, task: TaskRecord) -> Dict[str, Any]:
    """Show current applicability separately from the as-recorded results of earlier runs."""
    snapshot = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
    specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
    current = evaluate_receipt(store, task, snapshot, specs)
    versions = history(store, task)
    return {"versions": versions, "status": current.acceptance, "applicability": current.applicability,
            "reasons": current.stale_reasons, "evaluations": _evaluation_history(store, task, versions)}


def _evaluation_history(
    store: ProjectStore, task: TaskRecord, versions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Read only on explicit inspection. Historical claims cannot grant permission or satisfy a gate."""
    plans = {digest(row): row.get("revision") for row in versions}
    archive = store.task_dir(task.id) / "runs"
    current = store.receipt_file(task.id)
    reports: List[Dict[str, Any]] = []
    if archive.resolve() != archive:
        raise BlockedError("UNSAFE_ARCHIVE", "Run history cannot follow a symbolic link.")
    seen = set()
    for path in [current, *sorted(archive.glob("*.json"))]:
        if path.is_symlink():
            raise BlockedError("UNSAFE_ARCHIVE", "Run receipts cannot follow symbolic links.")
        if not path.is_file():
            continue
        row, _ = load_json_file(path)
        identifier = digest(row)
        if (path != current and identifier != path.stem) or row.get("task_id") != task.id:
            raise ValidationError("BAD_RUN", "Saved run does not match its archive ID or task.")
        if identifier in seen:
            continue
        seen.add(identifier)
        version = plans.get(str(row.get("plan")))
        report = {k: row.get(k) for k in ("tested_at", "command", "exit_code", "input_sha256", "plan",
                                         "observed", "checks", "verification_outcome", "log_sha256")}
        report.update(receipt_id=identifier, plan_revision=version,
                      recorded_evaluation=row.get("evaluation") if version is not None else None)
        reports.append(report)
    return sorted(reports, key=lambda r: str(r["tested_at"]), reverse=True)


def _replay_command(task: TaskRecord, receipt: Dict[str, Any]) -> Tuple[List[str], bool]:
    """Re-create exactly how the receipt's command was executed (argv vs. shell)."""
    if task.verify_cmd:
        return _resolve_command(task, [])
    argv = receipt.get("argv")
    if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
        return list(argv), bool(receipt.get("shell"))
    # Older receipts only kept the display string: run it through the shell as written.
    return [str(receipt.get("command") or "")], True


def replay_receipt(
    store: ProjectStore,
    task_id: str,
    *,
    run: bool = True,
    timeout_seconds: int = 600,
    allow_unpinned: bool = False,
) -> Dict[str, Any]:
    """CI-side proof: the committed receipt must match this checkout, and (optionally) its command must pass again.

    Writes nothing to the working tree or `.devstatus/` (only local caches and locks under the Git dir).
    A local receipt is treated as a claim that CI re-checks, not as proof.
    """
    report: Dict[str, Any] = {
        "task_id": task_id,
        "receipt_status": "UNKNOWN",
        "applicability": None,
        "reasons": [],
        "warnings": [],
        "rerun": None,
        "ok": False,
    }
    try:
        task_path = store.task_file(task_id)
        if not task_path.is_file():
            raise ValidationError("UNKNOWN_TASK", f"Task '{task_id}' does not exist.")
        raw_task, _ = load_json_file(task_path)
        task = TaskRecord.from_dict(raw_task, expected_id=task_id)
        snap = capture_workspace(store, scope_rules=task.scope or None, required_repos=task.repositories)
        spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
        ev = evaluate_receipt(store, task, snap, spec_view)
        report.update(receipt_status=ev.status, applicability=ev.applicability, reasons=list(ev.stale_reasons))
        report["ok"] = ev.status == "VALID_PASS"
        if ev.snapshot_warning:
            report["warnings"].append(ev.snapshot_warning)
        if not task.verify_cmd:
            note = "Task has no pinned verify_cmd, so the receipt's own command is re-run (set `--verify-cmd`)."
            if allow_unpinned:
                report["warnings"].append(note)
            else:
                report["ok"] = False
                report["reasons"].append(note)
        if not report["ok"] or not run:
            return report

        cmd_list, use_shell = _replay_command(task, ev.receipt or {})
        verify_lock = store.runtime_dir / "locks" / f"verify-{task_id}.lock"
        with file_lock(verify_lock, exclusive=True):
            rerun = _execute_plan(store, task, cmd_list, use_shell, timeout_seconds, spec_view)
    except DevStatusError as exc:
        report["ok"] = False
        report["reasons"].append(f"{exc.code}: {exc.message}")
        return report

    replay = dict(ev.receipt or {}, checks=rerun["checks"], plan=rerun["plan"])
    specs_after = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
    rerun_ok = (
        rerun["exit_code"] == 0 and not rerun["unstable"] and rerun["plan"] == (ev.receipt or {}).get("plan")
        and _assess(task, rerun["after"], specs_after, replay, store).status == "VALID_PASS"
    )
    report["rerun"] = {
        "command": rerun["display"],
        "checks": rerun["checks"],
        "exit_code": rerun["exit_code"],
        "duration_ms": rerun["duration_ms"],
        "unstable": rerun["unstable"],
        "failure_tail": None if rerun_ok else _tail_lines(rerun["output"]),
    }
    if not rerun_ok:
        report["ok"] = False
        report["reasons"].append(f"Re-run of `{rerun['display']}` failed (exit {rerun['exit_code']}).")
    return report


def evaluate_receipt(
    store: ProjectStore,
    task: Union[TaskRecord, Dict[str, Any]],
    snapshot: WorkspaceSnapshot,
    spec_view: Dict[str, Any],
) -> VerificationEval:
    """Compare stored receipt.json against current workspace files, adopted specs, and required verify_cmd."""
    rec_task = TaskRecord.from_dict(task) if isinstance(task, dict) else task
    receipt_path = store.receipt_file(rec_task.id)
    if not receipt_path.is_file():
        return VerificationEval(
            status="MISSING",
            acceptance=reconcile(coverage(store, rec_task, spec_view), None, False),
            verdict="MISSING",
            applicability="NONE",
            exit_code=None,
            command=rec_task.verify_cmd,
            required_command=rec_task.verify_cmd,
            tested_at=None,
            duration_ms=None,
            stale_reasons=["No verification receipt recorded yet."],
        )

    receipt, _ = load_json_file(receipt_path)
    return _assess(rec_task, snapshot, spec_view, receipt, store)


def _assess(
    rec_task: TaskRecord,
    snapshot: WorkspaceSnapshot,
    spec_view: Dict[str, Any],
    receipt: Dict[str, Any],
    store: ProjectStore,
) -> VerificationEval:
    current_sha, current_files, missing = verification_manifest(store, rec_task, snapshot)
    stale_reasons: List[str] = []
    changed_files = diff_against_manifest(current_files, receipt.get("files", {}))
    rec_cmd = receipt.get("command")

    if (receipt.get("mode", "team") != store.mode or
            (store.personal and receipt.get("binding") != store.config["binding"])):
        applicability = "INVALID"
        stale_reasons.append("Receipt belongs to a different storage mode or checkout.")
    elif receipt.get("unstable") or receipt.get("input_sha256") != receipt.get("end_input_sha256"):
        applicability = "UNSTABLE"
        stale_reasons.append("Files mutated while verification command was running.")
    elif rec_task.verify_cmd and not commands_equivalent(rec_cmd, rec_task.verify_cmd):
        applicability = "COMMAND_MISMATCH"
        stale_reasons.append(f"Command mismatch: receipt ran `{rec_cmd}`, task requires `{rec_task.verify_cmd}`.")
    elif missing:
        applicability = "STALE"
        stale_reasons.append("Missing required verification inputs: " + ", ".join(missing))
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

    if receipt.get("spec_invalid") or spec_view.get("issues") or set(rec_task.required_specs) - set(current_pins):
        stale_reasons.append("Required or adopted specifications are incomplete or changed during verification.")
        if applicability == "MATCH":
            applicability = "STALE"
    if receipt.get("task_id") != rec_task.id or (receipt.get("verdict") == "PASS" and receipt.get("exit_code") != 0):
        applicability = "INVALID"
        stale_reasons.append("Receipt task or exit code is inconsistent.")

    materials = material_pins(store, rec_task.id)
    if receipt.get("materials", {}) != materials or any(m.get("withdrawn") for m in materials.values()):
        applicability = "STALE"
        stale_reasons.append("Adopted materials changed or were withdrawn.")
    plan = coverage(store, rec_task, spec_view)
    acceptance = reconcile(plan, receipt, applicability == "MATCH")
    if (plan["required"] or receipt.get("plan")) and not acceptance["accepted"]:
        if receipt.get("plan") != plan["version"]:
            stale_reasons.append(f"Acceptance plan changed. Check the previous run with devstatus acceptance show {rec_task.id}.")
        else:
            stale_reasons.append("Coverage review or required checks are incomplete.")
        if applicability == "MATCH":
            applicability = "COVERAGE_REQUIRED"
    verdict = str(receipt.get("verdict", "UNKNOWN"))
    effective_status = (
        "VALID_PASS"
        if (verdict == "PASS" and applicability == "MATCH")
        else ("STALE_PASS" if verdict == "PASS" else "FAILED")
    )

    return VerificationEval(
        status=effective_status,
        acceptance=acceptance,
        verdict=verdict,
        applicability=applicability,
        exit_code=receipt.get("exit_code"),
        command=str(rec_cmd) if rec_cmd is not None else None,
        required_command=rec_task.verify_cmd,
        tested_at=receipt.get("tested_at"),
        duration_ms=receipt.get("duration_ms"),
        changed_files=changed_files,
        spec_changes=spec_changes,
        stale_reasons=stale_reasons,
        snapshot_warning=green_warning(receipt),
        failure_tail=receipt.get("failure_tail"),
        log_file=str(store.logs_dir(rec_task.id) / receipt["log_file"]) if receipt.get("log_file") else None,
        receipt=receipt,
    )


def retest_closed(store: ProjectStore, task: TaskRecord, timeout: int) -> Dict[str, Any]:
    """Exercise an impacted feature on current code without rewriting its historical receipt."""
    report: Dict[str, Any] = {"task_id": task.id, "ok": False, "receipt_status": "RETEST",
                              "reasons": [], "warnings": [], "rerun": None}
    try:
        if not task.verify_cmd:
            report["reasons"].append("Affected feature has no pinned check. Coverage is unknown.")
            return report
        specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
        plan = coverage(store, task, specs)
        if specs["issues"] or (plan["required"] and not plan["reviewed"]):
            report["reasons"].append("Specs or coverage review incomplete.")
            return report
        cmd, shell = _resolve_command(task, [])
        before = capture_workspace(store)
        with file_lock(store.runtime_dir / "locks" / f"verify-{task.id}.lock", exclusive=True):
            run = _execute_plan(store, task, cmd, shell, timeout, specs)
        after = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
        ok = (not run["exit_code"] and not run["unstable"] and not after["issues"] and after["pins"] == specs["pins"]
              and not verification_manifest(store, task, run["after"])[2]
              and run["materials"] == material_pins(store, task.id)
              and not any(m.get("withdrawn") for m in run["materials"].values())
              and coverage(store, task, after) == plan
              and [r["id"] for r in run["checks"]] == list(plan["checks"])
              and all(r["exit_code"] == 0 for r in run["checks"])
              and before.workspace_sha256 == capture_workspace(store).workspace_sha256)
        report.update(ok=ok, rerun={"command": run["display"], "exit_code": run["exit_code"], "checks": run["checks"]})
        if not ok:
            report["reasons"].append("Impacted check failed or inputs changed.")
    except DevStatusError as exc:
        report["reasons"].append(exc.message)
    return report
