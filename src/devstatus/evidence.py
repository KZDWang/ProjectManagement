"""Read task inputs and optional observations without importing record management commands."""
from __future__ import annotations

from typing import Any, Dict

from .atomic import load_json_file, parse_timestamp, sha256_bytes, validate_id, visible_text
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
