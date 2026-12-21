"""Atomic disk primitives, flock coordination, canonical JSON digests, and zoned timestamps."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import unicodedata
from typing import Any, Dict, Iterator, List, Tuple, Union

from .errors import IntegrityError, RetryableError, ValidationError

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TS_RE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$",
    re.ASCII,
)
_BIDI_CHARS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_INVISIBLE_PAD = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def visible_text(value: Any) -> bool:
    return isinstance(value, str) and any(
        not c.isspace()
        and unicodedata.category(c) not in ("Cf", "Cc", "Mn", "Me")
        and c not in _INVISIBLE_PAD
        for c in value
    )


def has_bidi_override(value: str) -> bool:
    return any(c in _BIDI_CHARS for c in value)


def safe_display(value: str) -> str:
    """Escape control or bidi-spoofing characters for single-line terminal output."""
    return "".join(
        ascii(c)[1:-1]
        if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") or c in _INVISIBLE_PAD
        else c
        for c in value
    )


def validate_id(value: str, label: str = "identifier") -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValidationError(
            "INVALID_IDENTIFIER",
            f"Invalid {label} '{value}': must match [A-Za-z0-9][A-Za-z0-9_.-]*.",
        )
    return value


def validate_sha256(value: str, label: str = "sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        raise ValidationError("INVALID_SHA256", f"Invalid {label}: expected 64 lowercase hex characters.")
    return value


def now_utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> Tuple[dt.datetime, str]:
    """Parse an ISO-8601 zoned timestamp into a comparable (UTC datetime, sub-second digits) key."""
    if not isinstance(value, str):
        raise ValidationError("INVALID_TIMESTAMP", "Timestamp must be an ISO-8601 string with timezone.")
    match = _TS_RE.match(value)
    if not match:
        raise ValidationError(
            "INVALID_TIMESTAMP",
            f"Invalid timestamp '{value}': expected YYYY-MM-DDTHH:MM:SS[.fff]Z or +/-HH:MM.",
        )
    whole, digits, zone = match.groups()
    try:
        instant = dt.datetime.fromisoformat(whole + ("+00:00" if zone == "Z" else zone)).astimezone(dt.timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValidationError("INVALID_TIMESTAMP", f"Invalid date or time '{value}'.") from exc
    return (instant, (digits or "").rstrip("0"))


def canonical_bytes(obj: Any) -> bytes:
    """Deterministic compact UTF-8 JSON bytes for hashing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(obj: Any) -> str:
    return sha256_bytes(canonical_bytes(obj))


def _unique_object_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise IntegrityError("DUPLICATE_JSON_KEY", "JSON object contains duplicate keys.")
    return result


def loads_strict(raw: Union[bytes, bytearray, str]) -> Any:
    try:
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
        return json.loads(text, object_pairs_hook=_unique_object_pairs)
    except IntegrityError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IntegrityError("INVALID_JSON", f"Malformed JSON data: {exc}") from exc


def load_json_file(path: Path) -> Tuple[Dict[str, Any], str]:
    raw = path.read_bytes()
    obj = loads_strict(raw)
    if not isinstance(obj, dict):
        raise IntegrityError("EXPECTED_JSON_OBJECT", f"Expected JSON object in {path}.")
    return obj, sha256_bytes(raw)


def clean_stale_pending(folder: Path, max_age_seconds: float = 300.0) -> int:
    """Clean up orphaned .pending-* temp files left by crashed writers."""
    if not folder.is_dir():
        return 0
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - max_age_seconds
    removed = 0
    for child in folder.iterdir():
        if child.name.startswith(".pending-"):
            try:
                st = child.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    child.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def fsync_dir(folder: Path) -> None:
    try:
        fd = os.open(str(folder), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    """Write bytes to a unique .pending-* sibling, fsync, atomic replace, and fsync directory."""
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValidationError("UNSAFE_DESTINATION", f"Refusing to overwrite non-regular file: {path}")
    tmp = folder / f".pending-{path.name}-{secrets.token_hex(8)}"
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(tmp), str(path))
        fsync_dir(folder)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj: Any, *, pretty: bool = True, mode: int = 0o644) -> str:
    """Atomically write deterministic JSON (git-diff friendly when pretty=True) and return its sha256."""
    if pretty:
        text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    else:
        text = json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    raw = text.encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode)
    return sha256_bytes(raw)


def append_jsonl_line(path: Path, obj: Any, *, mode: int = 0o600) -> bytes:
    """Append a single canonical JSON line and fsync immediately (caller must hold exclusive lock)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_bytes(obj) + b"\n"
    fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    fsync_dir(path.parent)
    return line


@contextmanager
def file_lock(lock_path: Path, *, exclusive: bool, read_only: bool = False) -> Iterator[None]:
    """Advisory flock on a dedicated lockfile, safe across concurrent processes and worktrees."""
    if read_only:
        if exclusive:
            raise ValueError("A read-only lock cannot be exclusive")
        try:
            fd = os.open(str(lock_path), os.O_RDONLY)
        except FileNotFoundError:
            # Fresh clone: a concurrent first writer must create the lock before
            # publishing data. Discard the read if it raced that creation.
            yield
            if lock_path.exists():
                raise RetryableError("CONCURRENT_WRITE", "A local writer started. Retry the handoff.")
            return
    else:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        clean_stale_pending(lock_path.parent)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
