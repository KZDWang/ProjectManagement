"""Change registration based on committed paths. Git rename pairs count as delete plus add."""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .acceptance import history
from .atomic import atomic_write_json, digest, file_lock, load_json_file, loads_strict, now_utc_iso, validate_id, visible_text
from .evidence import material_pins
from .errors import BlockedError, ValidationError
from .policy import require_human
from .specs import inspect_specs
from .git_ops import run_git
from .models import TaskRecord
from .store import ProjectStore
from .tasks import load_task
from .workspace import capture_workspace, extra_input_rules, matches_task_scope, path_matches_rule, selected_repos


def _changes(root: Path, base: Optional[str]) -> Tuple[str, Dict[str, str]]:
    if not run_git(root, "rev-parse", "--verify", "--quiet", "HEAD", allow_missing=True):
        if base:
            raise ValidationError("NO_HEAD", "Cannot audit a base without a committed HEAD.")
        return "", {}
    if base:
        if base.startswith("-") or not base.strip():
            raise ValidationError("INVALID_BASE", "Supply a Git revision.")
        common = run_git(root, "merge-base", base, "HEAD", allow_missing=True)
        if not common:
            raise BlockedError("BASE_UNAVAILABLE", "Cannot establish the merge base. Fetch the base and full history.")
        ancestor = common.decode().strip()
    else:
        if run_git(root, "rev-parse", "--is-shallow-repository") == b"true\n":
            raise BlockedError("BASE_UNAVAILABLE", "Full history is required for registration checks.")
        parent = run_git(root, "rev-parse", "--quiet", "--verify", "HEAD^", allow_missing=True)
        ancestor = parent.decode().strip() if parent else ""
    args = ["diff", ancestor, "HEAD"] if ancestor else ["diff-tree", "--root", "-r", "--no-commit-id", "HEAD"]
    out = run_git(root, *args, "--raw", "--no-abbrev", "--no-renames", "-z", "--") or b""
    fields = out.split(b"\0")
    # The raw header includes both modes, both object IDs and the change type.
    return ancestor, {os.fsdecode(path): meta.decode("ascii") for meta, path in zip(fields[::2], fields[1::2])}


def scope_from_commits(store: ProjectStore, base: str) -> List[str]:
    """Let an owner adopt an already reviewed branch diff as one task's scope."""
    if store.repositories != {"default": store.workspace_root}:
        raise ValidationError("SINGLE_REPO_REQUIRED", "For portfolios, specify qualified scope rules.")
    _, changes = _changes(store.workspace_root, base)
    paths = sorted(path for path in changes if not path.startswith(".devstatus/"))
    if not paths:
        raise ValidationError("EMPTY_CHANGE", "No committed project changes against this base.")
    for path in paths:
        if path.strip() != path or any(c in path for c in "*?[]:\n\r") or not path.isprintable():
            raise ValidationError("UNSAFE_SCOPE", "A changed path cannot be represented as a literal scope. Review manually.")
    return paths


def _binding(task: TaskRecord, ancestor: str, path: str, change: str) -> str:
    return digest([task.id, task.control.reopened_at, task.scope, task.repositories, ancestor, path, change])


def register_changes(store: ProjectStore, task: TaskRecord, base: Optional[str]) -> Dict[str, Any]:
    """Attribute a committed change to an already authorized task. This grants no new permissions."""
    if not base:
        raise ValidationError("MISSING_BASE", "Use the same --base as the PR check.")
    path = store.task_dir(task.id) / "changes.json"
    registered: Dict[str, str] = {}
    with file_lock(store.runtime_dir / "locks" / f"task-{task.id}.lock", exclusive=True):
        task = load_task(store, task.id)
        if task.control.state != "ACTIVE":
            raise BlockedError("TASK_NOT_ACTIVE", "Register a change before closing the task.")
        for rid in selected_repos(store, task.scope, task.repositories):
            ancestor, changes = _changes(store.repositories[rid], base)
            for name, change in changes.items():
                if name.startswith(".devstatus/") or not covers(store, task, rid, name):
                    continue
                key = name if list(store.repositories) == ["default"] else f"{rid}:{name}"
                registered[key] = _binding(task, ancestor, key, change)
        if not registered:
            raise BlockedError("NO_SCOPED_CHANGES", "No committed changes match this task.")
        record = {"task": task.id, "paths": registered}
        atomic_write_json(path, record)
        return record


def _committed(root: Path, revision: str, path: str) -> Optional[Dict[str, Any]]:
    if not revision:
        return None
    raw = run_git(root, "show", f"{revision}:{path}", allow_missing=True)
    if raw is None:
        return None
    value = loads_strict(raw)
    if not isinstance(value, dict):
        raise ValidationError("INVALID_CONTRACT", f"Malformed contract at {path}.")
    return value


def covers(store: ProjectStore, task: TaskRecord, rid: str, path: str) -> bool:
    repos = store.repositories
    default = "default" if "default" in repos else sorted(repos)[0]
    return rid in selected_repos(store, task.scope, task.repositories) and matches_task_scope(
        rid, path, task.scope, default_repo=default, known_repos=repos,
    )


def audit_changes(store: ProjectStore, base: Optional[str]) -> Dict[str, Any]:
    base = base or os.environ.get("DEVSTATUS_BASE") or os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA")
    if not base and os.environ.get("GITHUB_BASE_REF"):
        base = "refs/remotes/origin/" + os.environ["GITHUB_BASE_REF"]
    tasks = [load_task(store, tid) for tid in store.list_task_ids()]
    paths: Dict[str, List[str]] = {}
    policy = rules(store)
    triggered: Dict[str, List[str]] = {}
    missing_docs: List[Dict[str, Any]] = []
    exceptions = []
    unregistered: List[str] = []
    closed: set[str] = set()
    completed: set[str] = set()
    registration: Dict[str, List[str]] = {}
    deps = {t.id: extra_input_rules(store, t) for t in tasks if t.control.state == "CLOSED"}
    for rid, root in store.repositories.items():
        ancestor, changes = _changes(root, base)
        introduced: set[str] = set()
        records: Dict[str, Dict[str, str]] = {}
        for t in tasks:
            prefix = f".devstatus/tasks/{t.id}/"
            contract = prefix + "task.json"
            binding = prefix + "changes.json"
            if root == store.workspace_root:
                if contract in changes:
                    old = _committed(root, ancestor, contract)
                    committed = _committed(root, "HEAD", contract)
                    if committed and committed == load_json_file(store.task_file(t.id))[0]:
                        if old is None:
                            introduced.add(t.id)
                        if t.control.state == "CLOSED" and (old is None or old["control"]["state"] != "CLOSED"
                                or len(t.control.reopened_at) > len(old["control"].get("reopened_at", []))):
                            completed.add(t.id)
                record = _committed(root, "HEAD", binding) if binding in changes else None
            else:
                # A portfolio's task directory is outside its member Git roots.
                local = store.task_dir(t.id) / "changes.json"
                record = load_json_file(local)[0] if local.is_file() else None
            if record and record.get("task") == t.id:
                records[t.id] = record["paths"]
        for path in sorted(changes):
            if path.startswith(".devstatus/"):
                continue
            key = path if list(store.repositories) == ["default"] else f"{rid}:{path}"
            matches = [t for t in tasks if covers(store, t, rid, path)]
            paths[key] = [t.id for t in matches]
            # New contracts can enumerate this PR's exact files. Existing or
            # wildcard scopes require an explicit, content-bound registration.
            registration[key] = [
                t.id for t in matches
                if (t.control.state == "ACTIVE" or t.id in completed)
                and ((t.id in introduced and (path in t.scope or f"{rid}:{path}" in t.scope))
                     or records.get(t.id, {}).get(key) == _binding(t, ancestor, key, changes[path]))
            ]
            if not registration[key]:
                unregistered.append(key)
            for t in tasks:
                if t.control.state != "CLOSED" or t.id in completed:
                    continue
                watch = policy["tasks"].get(t.id, {}).get("watch", [])
                default = "default" if "default" in store.repositories else sorted(store.repositories)[0]
                dependency = (deps[t.id] and rid in selected_repos(store, t.scope, t.repositories)
                              and matches_task_scope(rid, path, deps[t.id], default_repo=default, known_repos=store.repositories))
                if t in matches or dependency or any(path_matches_rule(key, pat) for pat in watch):
                    closed.add(t.id)
                    triggered.setdefault(t.id, []).append(key)
    for task in tasks:
        settings = policy["tasks"].get(task.id, {})
        docs = settings.get("document")
        relevant = [p for p, ids in paths.items() if task.id in ids and p != docs]
        if docs and docs in paths:
            doc_rid, doc_name = ("default", docs) if list(store.repositories) == ["default"] else docs.split(":", 1)
            entry = run_git(store.repositories[doc_rid], "--literal-pathspecs", "ls-tree", "-z", "HEAD", "--", doc_name)
            if not entry or not entry.startswith((b"100644 blob ", b"100755 blob ")):
                missing_docs.append({"task": task.id, "document": docs, "changes": relevant,
                                     "reason": "DOCUMENT_REMOVED"})
        elif docs and relevant:
            current = _condition(store, task, settings, relevant, base)
            grants = settings.get("exceptions", [])
            valid = next((g for g in reversed(grants) if g["condition"] == current), None)
            if valid:
                exceptions.append(valid)
            else:
                missing_docs.append({"task": task.id, "document": docs, "changes": relevant,
                                     "reason": "EXPIRED_EXCEPTION" if grants else "DOCUMENT_REQUIRED"})
    return {"base": base or "first parent", "paths": paths, "unregistered": unregistered,
            "registration": registration, "completed": sorted(completed),
            "affected_closed": sorted(closed), "triggers": triggered, "missing_docs": missing_docs,
            "exceptions": exceptions, "baseline": list(policy["baseline"]),
            "unknown": ["Indirect effects outside registered task scopes and watch paths are unassessed."] if paths else []}


def rules(store: ProjectStore) -> Dict[str, Any]:
    path = store.contract_dir / "impact.json"
    if path.exists():
        return load_json_file(path)[0]
    return {"tasks": {}, "baseline": {}}


def _condition(
    store: ProjectStore, task: TaskRecord, settings: Dict[str, Any], paths: List[str], base: Optional[str],
) -> str:
    """Bind the grant to both ends of the relevant diff, the approved scope and requirements."""
    observed = []
    repos = store.repositories
    for path in sorted(paths):
        rid, rel = ("default", path) if list(repos) == ["default"] else path.split(":", 1)
        root = repos[rid]
        ancestor = run_git(root, "merge-base", base, "HEAD") if base else run_git(
            root, "rev-parse", "--verify", "--quiet", "HEAD^", allow_missing=True,
        )
        refs = ([ancestor.decode().strip()] if ancestor else []) + ["HEAD"]
        observed.append([path, [(run_git(root, "--literal-pathspecs", "ls-tree", "-z", ref, "--", rel) or b"").hex()
                                for ref in refs]])
    specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
    return digest([task.id, task.scope, task.repositories, task.verify_cmd, task.control.reopened_at,
                   settings["document"], settings.get("watch"), specs["pins"], task.required_specs, task.verify_inputs,
                   history(store, task), material_pins(store, task.id), observed])


def update_rules(
    store: ProjectStore, action: str, tid: Optional[str], value: Optional[str], by: str, reason: str, base: Optional[str],
) -> Dict[str, Any]:
    require_human(f"impact {action}")
    validate_id(by, "owner")
    path = store.contract_dir / "impact.json"
    with file_lock(store.runtime_dir / "locks" / "impact.lock", exclusive=True):
        policy = rules(store)
        if action == "baseline":
            check, _, command = (value or "").partition("=")
            validate_id(check, "check")
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                raise ValidationError("INVALID_CHECK", "Check quoting is invalid.") from exc
            if not argv:
                raise ValidationError("INVALID_CHECK", "Supply ID=command.")
            policy["baseline"][check] = argv
        else:
            task = load_task(store, tid or "")
            settings = policy["tasks"].setdefault(task.id, {})
            if action in ("document", "watch"):
                if not value or value.startswith("/") or ".." in Path(value).parts:
                    raise ValidationError("INVALID_PATH", "Use a repository-relative path or watch glob.")
                if action == "watch":
                    settings["watch"] = sorted(set(settings.get("watch", [])) | {value})
                else:
                    settings["document"] = value
            elif action == "exempt":
                if not base or not visible_text(reason):
                    raise ValidationError("MISSING_JUSTIFICATION", "Provide --base and --reason for the exception.")
                report = audit_changes(store, base)
                match = next((r for r in report["missing_docs"] if r["task"] == task.id), None)
                if not match or match["reason"] == "DOCUMENT_REMOVED":
                    raise BlockedError("NO_EXCEPTION_NEEDED", "No pending document requirement for this change.")
                settings.setdefault("exceptions", []).append({
                    **match, "by": by, "at": now_utc_iso(), "reason": reason, "base": base,
                    "heads": {rid: (run_git(root, "rev-parse", "HEAD") or b"").decode().strip()
                              for rid, root in store.repositories.items()},
                    "condition": _condition(store, task, settings, match["changes"], base),
                })
        atomic_write_json(path, policy)
        return policy


def run_baseline(store: ProjectStore, timeout: int) -> List[Dict[str, Any]]:
    reports: List[Dict[str, Any]] = []
    for name, argv in rules(store)["baseline"].items():
        before = capture_workspace(store)
        reasons = []
        try:
            proc = subprocess.run(argv, cwd=store.workspace_root, capture_output=True,
                                  timeout=timeout, stdin=subprocess.DEVNULL)
            if proc.returncode:
                reasons.append(f"Exit {proc.returncode}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            reasons.append(str(exc))
        if capture_workspace(store).workspace_sha256 != before.workspace_sha256:
            reasons.append("Workspace changed during mandatory check.")
        reports.append({"task_id": "baseline/" + name, "ok": not reasons, "reasons": reasons,
                        "receipt_status": "REQUIRED", "rerun": {"command": shlex.join(argv)}, "warnings": []})
    return reports
