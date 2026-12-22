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


def _revisions(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Count text and membership changes, including retirement, across legacy snapshots too."""
    revisions: Dict[str, int] = {}
    previous: Dict[str, str] = {}
    for row in rows:
        current = row.get("criteria")
        if not isinstance(current, dict) or not current or not all(visible_text(v) for v in current.values()):
            raise IntegrityError("BAD_PLAN", "Expected nonempty acceptance criteria.")
        for key in previous.keys() | current.keys():
            if previous.get(key) != current.get(key):
                revisions[key] = revisions.get(key, 0) + 1
        previous = current
    return revisions


def _mapping(row: Dict[str, Any]) -> Dict[str, List[str]]:
    """Read legacy prefix links without changing the row bound to the receipt."""
    checks = row.get("checks", {})
    if "mapping" not in row:
        return {key: [key.split(".", 1)[0]] for key in checks}
    links = row["mapping"]
    if not isinstance(links, dict) or links.keys() != checks.keys():
        raise IntegrityError("BAD_PLAN", "Every check needs a mapping.")
    for targets in links.values():
        if (not isinstance(targets, list) or not targets
                or not all(isinstance(k, str) and k in row["criteria"] for k in targets)
                or len(set(targets)) != len(targets)):
            raise IntegrityError("BAD_PLAN", "Invalid criterion mapping.")
    return links


def _standard(
    row: Dict[str, Any], action: str, by: str, entries: Sequence[str], remove: Sequence[str],
) -> Dict[str, Any]:
    if row and row.get("owner") != by:
        raise BlockedError("OWNER_REQUIRED", "Only the recorded owner can change acceptance criteria.")
    if action == "update" and len(entries) + len(remove) != 1:
        raise ValidationError("INVALID_UPDATE", "Provide one --criterion ID=TEXT or --remove ID.")
    criteria = dict(row["criteria"]) if action == "update" and row else {}
    if remove:
        key = validate_id(remove[0], "criterion")
        if key not in criteria:
            raise ValidationError("UNKNOWN_CRITERION", f"No active criterion named {key}.")
        if len(criteria) == 1:
            raise BlockedError("EMPTY_PLAN", "Keep at least one required criterion.")
        del criteria[key]
    else:
        criteria.update(_pairs(entries))
        if any("." in key for key in criteria):
            raise ValidationError("INVALID_CRITERION", "Reserve dots for check IDs.")
    if action == "define" or not row:
        return {"owner": by, "criteria": criteria, "checks": {}, "mapping": {}, "review": None}

    # Retiring a criterion releases only its own obligations, including any orphan checks.
    links = {key: [k for k in targets if k in criteria] for key, targets in _mapping(row).items()}
    checks = {key: cmd for key, cmd in row["checks"].items() if links[key]}
    return dict(row, criteria=criteria, checks=checks, mapping={k: links[k] for k in checks}, review=None)


def _plan_links(
    row: Dict[str, Any], checks: Dict[str, str], mappings: Sequence[str],
) -> Dict[str, List[str]]:
    explicit = _pairs(mappings) if mappings else {}
    if explicit.keys() - checks.keys():
        raise ValidationError("UNKNOWN_CHECK", "Only map checks included in this plan.")
    links: Dict[str, List[str]] = {}
    seen_commands = set()
    for key, command in checks.items():
        targets = [k.strip() for k in explicit.get(key, key.split(".", 1)[0]).split(",")]
        if any(k not in row["criteria"] for k in targets):
            raise ValidationError("UNKNOWN_CRITERION", f"Map {key} to active criteria with --map.")
        if len(set(targets)) != len(targets):
            raise ValidationError("INVALID_MAPPING", f"Duplicate criterion for {key}.")
        links[key] = sorted(targets)
        try:
            argv = tuple(shlex.split(command))
        except ValueError as exc:
            raise ValidationError("BAD_CHECK", f"Invalid command for {key}.") from exc
        if not argv or not argv[0]:
            raise ValidationError("BAD_CHECK", f"Invalid command for {key}.")
        if argv in seen_commands:
            raise ValidationError("DUPLICATE_CHECK", "Use --map to share a single invocation.")
        seen_commands.add(argv)
    for key, required in _mapping(row).items():
        if set(required) - set(links.get(key, [])):
            raise BlockedError("CHECK_REMOVAL", f"Only the owner can redefine required coverage for {key}.")
    return links


def _complete(row: Dict[str, Any], links: Dict[str, List[str]]) -> bool:
    return bool(links) and {k for targets in links.values() for k in targets} == set(row["criteria"])


def revise(
    store: ProjectStore, task: TaskRecord, action: str, by: str, entries: Sequence[str], files: Sequence[str],
    *, mappings: Sequence[str] = (), remove: Sequence[str] = (),
) -> Dict[str, Any]:
    validate_id(by, "author")
    if action != "plan":
        require_human(f"acceptance {action}")
    if (remove and action != "update") or (mappings and action != "plan"):
        raise ValidationError("INVALID_ITEM", "Only update can retire criteria and only plan can map checks.")
    with file_lock(store.runtime_dir / "locks" / f"verify-{task.id}.lock", exclusive=True):
        specs = inspect_specs(store, task.id, required_purposes=list(task.required_specs))
        if specs["issues"]:
            raise BlockedError("SPEC_INCOMPLETE", "Adopt valid required specs first.")
        rows = history(store, task)
        row = dict(rows[-1]) if rows else {}
        if action in ("define", "update"):
            row = _standard(row, action, by, entries, remove)
        elif not row:
            raise BlockedError("NO_CRITERIA", "Define acceptance criteria before planning checks.")
        elif action == "plan":
            checks = _pairs(entries)
            links = _plan_links(row, checks, mappings)
            pins = _test_pins(store, task, _sources(checks, files))
            if "MISSING" in pins.values():
                raise ValidationError("MISSING_TEST", "A named test file does not exist.")
            row.update(checks=checks, mapping=links, author=by, pins=specs["pins"], files=pins,
                       sources=sorted(set(files)), command=task.verify_cmd, verify_inputs=list(task.verify_inputs), review=None)
        elif action == "review":
            if not _complete(row, _mapping(row)):
                raise BlockedError("COVERAGE_GAP", "Every criterion needs at least one planned check.")
            if row["author"].casefold() == by.casefold():
                raise BlockedError("INDEPENDENT_REVIEW", "The reviewer must differ from the test planner.")
            if not _matches(store, task, specs, row):
                raise BlockedError("STALE_PLAN", "Update the check plan against the current inputs before review.")
            row["review"] = {"by": by, "at": now_utc_iso()}
        else:
            raise ValidationError("BAD_ACTION", "Unknown acceptance action.")
        row.update(task=task.id, revision=len(rows) + 1, at=now_utc_iso(), action=action,
                   criterion_revisions=_revisions(rows + [row]))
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
    links = _mapping(row)
    review = row.get("review")
    reviewer = review.get("by") if isinstance(review, dict) else None
    author = row.get("author")
    reviewed = bool(
        isinstance(reviewer, str) and isinstance(author, str) and visible_text(reviewer) and visible_text(author)
        and reviewer.casefold() != author.casefold()
        and _complete(row, links) and _matches(store, task, specs, row)
    )
    return {"required": required, "reviewed": reviewed, "version": digest(row) if row else None,
            "checks": row.get("checks", {}), "criteria": row.get("criteria", {}), "review": review,
            "mapping": links, "criterion_revisions": _revisions(rows)}


def _criterion_status(plan: Dict[str, Any], statuses: List[str]) -> str:
    if not statuses:
        return "MISSING"
    if not plan["reviewed"]:
        return "STALE" if plan.get("review") or "STALE" in statuses else "UNREVIEWED"
    for status in ("FAILED", "DUPLICATE", "STALE", "MISSING"):
        if status in statuses:
            return status
    return "PASS"


def reconcile(plan: Dict[str, Any], receipt: Optional[Dict[str, Any]], fresh: bool) -> Dict[str, Any]:
    rec = receipt or {}
    results = rec.get("checks", [])
    if not isinstance(results, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), str)
                                                and "input" in r and type(r.get("exit_code")) is int for r in results):
        raise IntegrityError("BAD_CHECK_RESULTS", "Malformed per-check evidence.")
    evidence: Dict[str, List[Dict[str, Any]]] = {}
    for result in results:
        evidence.setdefault(result["id"], []).append(result)
    items: Dict[str, str] = {}
    for key in plan["checks"]:
        hits = evidence.get(key, [])
        status = "MISSING"
        if len(hits) > 1:
            status = "DUPLICATE"
        elif hits:
            result = hits[0]
            if (not fresh or not plan["reviewed"] or not plan.get("version") or plan["version"] != rec.get("plan")
                    or not rec.get("input_sha256") or result["input"] != rec["input_sha256"]):
                status = "STALE"
            elif result["exit_code"] != 0:
                status = "FAILED"
            else:
                status = "PASS"
        items[key] = status

    links = _mapping(plan)
    linked: Dict[str, List[str]] = {}
    for key, targets in links.items():
        for target in targets:
            linked.setdefault(target, []).append(key)
    criteria = {}
    for key, text in plan.get("criteria", {}).items():
        checks = linked.get(key, [])
        criteria[key] = {"text": text, "revision": plan.get("criterion_revisions", {}).get(key, 1),
                         "checks": checks, "status": _criterion_status(plan, [items[c] for c in checks])}
    gaps = {k: value["status"] for k, value in criteria.items() if value["status"] != "PASS"}
    passed = sum(v == "PASS" for v in items.values())
    ok = bool(plan["reviewed"] and criteria and not gaps and _complete(plan, links)
              and passed == len(items) == len(results) and rec.get("verdict") == "PASS")
    return {"items": items, "passed": passed, "required": len(items), "accepted": ok,
            "criteria": criteria, "gaps": gaps, "coverage_required": bool(plan.get("required")),
            "review": "REVIEWED" if plan["reviewed"] else "NOT_REVIEWED",
            "acceptance": "ACCEPTED" if ok else "NOT_ACCEPTED"}
