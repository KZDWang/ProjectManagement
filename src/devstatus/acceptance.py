"""Versioned criteria, independently reviewed executable checks and per-check evidence."""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .atomic import atomic_write_json, digest, file_lock, load_json_file, now_utc_iso, sha256_bytes, validate_id, visible_text
from .errors import BlockedError, IntegrityError, ValidationError
from .models import TaskRecord
from .policy import require_access, require_human
from .specs import inspect_specs
from .store import ProjectStore
from .workspace import selected_repos


def _path(store: ProjectStore, task: TaskRecord) -> Path:
    return store.task_dir(task.id) / "acceptance.json"


def history(store: ProjectStore, task: TaskRecord) -> List[Dict[str, Any]]:
    path = _path(store, task)
    if not path.exists():
        return []
    rows = load_json_file(path)[0].get("versions")
    if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) or r.get("task") != task.id for r in rows):
        raise IntegrityError("BAD_PLAN", "Malformed acceptance history.")
    return rows


def needs_plan(store: ProjectStore, task: TaskRecord, specs: Dict[str, Any]) -> bool:
    if _path(store, task).exists():
        return True
    # Existing first-version tasks can still report command evidence. Once a
    # requirement changes, the previous test mapping cannot establish coverage.
    for group in specs["purposes"].values():
        adopted = [r for r in group["history"] if r["kind"] == "ADOPT" and r["temporal_status"] != "PENDING"]
        if len(adopted) > 1:
            return True
    return False


def _test_pins(store: ProjectStore, task: TaskRecord, files: Sequence[str]) -> Dict[str, str]:
    pins = {}
    roots = [store.repositories[r] for r in selected_repos(store, task.scope, task.repositories)]
    for name in files:
        source = store.workspace_root / name
        path = source.resolve()
        require_access(path)
        if (source != path or not any(root in path.parents for root in roots)
                or store.contract_dir in path.parents or ".git" in path.relative_to(store.workspace_root).parts):
            raise BlockedError("OUTSIDE_TEST_SCOPE", "Test file must be inside an authorized repository.")
        pins[path.relative_to(store.workspace_root).as_posix()] = sha256_bytes(path.read_bytes()) if path.is_file() else "MISSING"
    return pins


def _sources(checks: Dict[str, str], declared: Sequence[str]) -> List[str]:
    """Pin direct script invocations even when the planner omitted --test-file."""
    names = set(declared)
    for command in checks.values():
        argv = shlex.split(command)
        executable = Path(argv[0]).name
        if "/" in argv[0] and not Path(argv[0]).is_absolute():
            names.add(argv[0])
        if executable == "test" and "/" not in argv[0]:
            # The expression itself is the reviewed assertion.
            continue
        if executable.startswith("python") or executable in ("node", "sh", "bash", "ruby", "perl"):
            args = [arg for arg in argv[1:] if arg not in ("-B", "-u", "-I", "-E", "-s")]
            if args and not args[0].startswith("-"):
                names.add(args[0])
                continue
        elif "/" in argv[0] and not Path(argv[0]).is_absolute():
            continue
        if not declared:
            raise BlockedError("TEST_SOURCE_REQUIRED", "Name the reviewed test sources with --test-file.")
    return sorted(names)


def _pairs(items: Sequence[str]) -> Dict[str, str]:
    pairs: Dict[str, str] = {}
    for item in items:
        key, _, value = item.partition("=")
        validate_id(key, "check or criterion")
        if not visible_text(value) or key in pairs:
            raise ValidationError("INVALID_ITEM", f"Expected a unique ID=value, received {key}.")
        pairs[key] = value.strip()
    if not pairs:
        raise ValidationError("EMPTY_PLAN", "At least one entry is required.")
    return pairs


def revise(
    store: ProjectStore, task: TaskRecord, action: str, by: str, entries: Sequence[str], files: Sequence[str],
) -> Dict[str, Any]:
    validate_id(by, "author")
    if action != "plan":
        require_human(f"acceptance {action}")
    with file_lock(store.runtime_dir / "locks" / f"verify-{task.id}.lock", exclusive=True):
        specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
        if specs["issues"]:
            raise BlockedError("SPEC_INCOMPLETE", "Adopt valid required specs first.")
        rows = history(store, task)
        row = dict(rows[-1]) if rows else {}
        if action == "define":
            criteria = _pairs(entries)
            if any("." in key for key in criteria):
                raise ValidationError("INVALID_CRITERION", "Reserve dots for check IDs.")
            row = {"task": task.id, "criteria": criteria, "owner": by, "checks": {}, "review": None}
        elif not row:
            raise BlockedError("NO_CRITERIA", "Define acceptance criteria before planning checks.")
        elif action == "plan":
            checks = _pairs(entries)
            seen_commands = set()
            for key, command in checks.items():
                if key.split(".", 1)[0] not in row["criteria"]:
                    raise ValidationError("UNKNOWN_CRITERION", "Each check ID must start with its criterion ID.")
                try:
                    argv = tuple(shlex.split(command))
                    if not argv:
                        raise ValueError()
                    if argv in seen_commands:
                        raise ValidationError("DUPLICATE_CHECK", "Map each check to a distinct invocation.")
                    seen_commands.add(argv)
                except ValueError as exc:
                    raise ValidationError("BAD_CHECK", f"Invalid command for {key}.") from exc
            if set(row["checks"]) - set(checks):
                raise BlockedError("CHECK_REMOVAL", "Only the owner can revise the standard to remove required checks.")
            pins = _test_pins(store, task, _sources(checks, files))
            if "MISSING" in pins.values():
                raise ValidationError("MISSING_TEST", "A named test file does not exist.")
            row.update(checks=checks, author=by, pins=specs["pins"], files=pins,
                       sources=sorted(set(files)), command=task.verify_cmd, verify_inputs=list(task.verify_inputs), review=None)
        elif action == "review":
            if not row["checks"] or set(row["criteria"]) - {key.split(".", 1)[0] for key in row["checks"]}:
                raise BlockedError("COVERAGE_GAP", "Every criterion needs at least one planned check.")
            if row["author"].casefold() == by.casefold():
                raise BlockedError("INDEPENDENT_REVIEW", "The reviewer must differ from the test planner.")
            if not _matches(store, task, specs, row):
                raise BlockedError("STALE_PLAN", "Update the check plan against the current inputs before review.")
            row["review"] = {"by": by, "at": now_utc_iso()}
        else:
            raise ValidationError("BAD_ACTION", "Unknown acceptance action.")
        row.update(revision=len(rows) + 1, at=now_utc_iso(), action=action)
        atomic_write_json(_path(store, task), {"versions": rows + [row]})
        return row


def _matches(store: ProjectStore, task: TaskRecord, specs: Dict[str, Any], row: Dict[str, Any]) -> bool:
    # An older unbound review cannot endorse whatever bytes are present today.
    try:
        names = _sources(row["checks"], row.get("sources", list(row.get("files", {}))))
        current = _test_pins(store, task, names)
    except BlockedError:
        return False
    return bool(
        row.get("pins") == specs["pins"] and not specs["issues"] and row.get("command") == task.verify_cmd
        and row.get("verify_inputs", []) == list(task.verify_inputs)
        and "MISSING" not in current.values() and row.get("files") == current
    )


def coverage(store: ProjectStore, task: TaskRecord, specs: Dict[str, Any]) -> Dict[str, Any]:
    rows = history(store, task)
    row = rows[-1] if rows else {}
    required = needs_plan(store, task, specs)
    reviewed = bool(row.get("review") and _matches(store, task, specs, row))
    return {"required": required, "reviewed": reviewed, "version": digest(row) if row else None,
            "checks": row.get("checks", {}), "criteria": row.get("criteria", {}), "review": row.get("review")}


def reconcile(plan: Dict[str, Any], receipt: Optional[Dict[str, Any]], fresh: bool) -> Dict[str, Any]:
    rec = receipt or {}
    results = rec.get("checks", [])
    if not isinstance(results, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), str)
                                                and "input" in r and type(r.get("exit_code")) is int for r in results):
        raise IntegrityError("BAD_CHECK_RESULTS", "Malformed per-check evidence.")
    items: Dict[str, str] = {}
    for key in plan["checks"]:
        hits = [r for r in results if r["id"] == key]
        status = "MISSING"
        if len(hits) > 1:
            status = "DUPLICATE"
        elif hits:
            result = hits[0]
            if (not fresh or not plan["reviewed"] or plan["version"] != rec.get("plan")
                    or result["input"] != rec.get("input_sha256")):
                status = "STALE"
            elif result["exit_code"] != 0:
                status = "FAILED"
            else:
                status = "PASS"
        items[key] = status
    passed = sum(v == "PASS" for v in items.values())
    ok = bool(plan["reviewed"] and items and passed == len(items) == len(results) and rec.get("verdict") == "PASS")
    return {"items": items, "passed": passed, "required": len(items), "accepted": ok,
            "coverage_required": bool(plan.get("required")),
            "review": "REVIEWED" if plan["reviewed"] else "NOT_REVIEWED",
            "acceptance": "ACCEPTED" if ok else "NOT_ACCEPTED"}
