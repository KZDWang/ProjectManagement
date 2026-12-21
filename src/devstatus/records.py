"""Versioned local materials and attributed, historical deployment observations."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, Optional

from .atomic import (
    atomic_write_bytes, atomic_write_json, file_lock, load_json_file, loads_strict, now_utc_iso,
    parse_timestamp, sha256_bytes, validate_id, visible_text,
)
from .errors import BlockedError, ValidationError
from .evidence import load_records, read_material
from .policy import require_human
from .store import ProjectStore, infer_task_id, open_store, resolve_effective_control


def _read_source(store: ProjectStore, tid: str, name: Optional[str]) -> bytes:
    if not name:
        raise ValidationError("NO_SOURCE", "Provide --file relative to the workspace.")
    path = store.workspace_root / name
    resolved = path.resolve()
    store.require_task_source(tid, resolved)
    if (path != resolved or store.workspace_root not in resolved.parents
            or store.contract_dir in resolved.parents or ".git" in resolved.relative_to(store.workspace_root).parts):
        raise BlockedError("OUTSIDE_WORKSPACE_READ", "Choose a regular source inside this workspace.")
    if not path.is_file():
        raise ValidationError("NO_SOURCE", f"Source file is unavailable: {name}")
    return path.read_bytes()


def _material(
    store: ProjectStore, tid: str, row: Dict[str, Any], args: argparse.Namespace,
) -> Optional[bytes]:
    ver = validate_id(args.version or "", "version")
    if args.action == "add":
        data = _read_source(store, tid, args.file)
        try:
            if not visible_text(data.decode("utf-8")) or b"\x00" in data:
                raise ValidationError("INVALID_MATERIAL", "Use nonempty, reviewable text.")
        except UnicodeDecodeError as exc:
            raise ValidationError("INVALID_MATERIAL", "Materials must be UTF-8 text.") from exc
        sha = sha256_bytes(data)
        if ver in row["versions"]:
            raise ValidationError("VERSION_EXISTS", "Use a new version. Material archives are immutable.")
        path = store.task_dir(tid) / "materials" / sha
        if path.resolve() != path:
            raise BlockedError("UNSAFE_ARCHIVE", "A material archive cannot follow a link.")
        if not path.exists():
            atomic_write_bytes(path, data)
        read_material(store, tid, sha)
        row["versions"][ver] = sha
    else:
        if ver not in row["versions"] or ver in row["withdrawn"]:
            raise BlockedError("UNAVAILABLE_VERSION", "The named version is missing or withdrawn.")
        if args.action == "withdraw":
            row["withdrawn"].append(ver)
            if row["current"] == ver:
                row["current"] = None
        else:
            data = read_material(store, tid, row["versions"][ver])
            if args.action == "read":
                return data
            if args.action == "rollback" and not any(
                e["action"] == "adopt" and e["version"] == ver for e in row["history"]
            ):
                raise BlockedError("NEVER_ADOPTED", "Rollback requires a previously adopted version.")
            row.update(current=ver, adopted_at=now_utc_iso())
    row["history"].append({"action": args.action, "at": now_utc_iso(), "by": args.by,
                           "version": ver, "sha256": row["versions"][ver], "reason": args.reason})
    return None


def _observe(store: ProjectStore, tid: str, row: Dict[str, Any], args: argparse.Namespace) -> None:
    if args.action == "source":
        if not visible_text(args.reason):
            raise ValidationError("MISSING_AUTHORITY", "Document how the environment source was verified with --reason.")
        _read_source(store, tid, args.file)
        event = {"action": "source", "file": args.file, "by": args.by,
                 "at": now_utc_iso(), "reason": args.reason}
        row["source"] = event
    else:
        if not row.get("source"):
            raise BlockedError("NO_SOURCE", "Confirm a trusted source for this environment first.")
        source = row["source"]
        raw = _read_source(store, tid, source["file"])
        payload = loads_strict(raw)
        if (not isinstance(payload, dict) or payload.get("environment") != args.name
                or not visible_text(payload.get("version")) or not visible_text(payload.get("evidence"))):
            raise BlockedError("OBSERVATION_MISMATCH", "Expect the configured environment, version and evidence.")
        observed = parse_timestamp(payload.get("observed_at", ""))
        now = now_utc_iso()
        prior = row.get("last_observation")
        if observed > parse_timestamp(now) or (prior and observed <= parse_timestamp(prior["observed_at"])):
            raise BlockedError("OBSERVATION_TIME", "Observation must be newer than the last and cannot be future dated.")
        event = {"action": "observe", "source": source, "sha256": sha256_bytes(raw), "by": args.by, "at": now,
                 **{k: payload[k] for k in ("environment", "version", "observed_at", "evidence")}}
        row["last_observation"] = event
    row["history"].append(event)


def cmd_record(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    if not store.task_file(tid).is_file():
        raise ValidationError("UNKNOWN_TASK", "Select an existing task.")
    kind = args.subcommand
    name = validate_id(args.name)
    changing = args.action not in ("show", "read")
    if changing:
        require_human(f"{kind} {args.action}")
        validate_id(args.by, "owner")
    with file_lock(store.runtime_dir / "locks" / f"verify-{tid}.lock", exclusive=changing):
        records = load_records(store, tid, kind)
        default: Dict[str, Any] = {"history": [], "current": "UNKNOWN"}
        if kind == "material":
            default.update(current=None, versions={}, withdrawn=[])
        row = records.setdefault(name, default)
        if args.action != "show":
            if kind == "material":
                task = load_json_file(store.task_file(tid))[0]
                state = resolve_effective_control(store, tid, task["control"])["state"]
                if changing and state != "ACTIVE":
                    raise BlockedError("TASK_" + state, "Material changes require an active task.")
                data = _material(store, tid, row, args)
                if data is not None:
                    sys.stdout.buffer.write(data)
                    return 0
            else:
                _observe(store, tid, row, args)
            atomic_write_json(store.task_dir(tid) / (kind + ".json"), records)
        print(json.dumps(row, indent=2))
    return 0
