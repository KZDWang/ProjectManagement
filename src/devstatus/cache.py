"""SQLite WAL state cache: racy-git-safe file stat SHA-256 cache + FTS5 historical event search."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_hashes (
    repo_key TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    mode INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY (repo_key, rel_path)
);

CREATE TABLE IF NOT EXISTS fts_indexed_events (
    task_id TEXT NOT NULL,
    event_n INTEGER NOT NULL,
    event_sha256 TEXT NOT NULL,
    PRIMARY KEY (task_id, event_n)
);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    task_id UNINDEXED,
    event_id UNINDEXED,
    event_n UNINDEXED,
    kind,
    object,
    outcome,
    text,
    evidence
);
"""


def _is_corruption_error(exc: sqlite3.DatabaseError) -> bool:
    """Distinguish genuine file corruption from transient lock/busy contention."""
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return False
    msg = str(exc).lower()
    return "malformed" in msg or "not a database" in msg or "corrupt" in msg or not isinstance(exc, sqlite3.OperationalError)


def _stream_file_sha256(path: Path) -> Tuple[os.stat_result, str]:
    """Hash a regular file or symlink target without following symlinks outside."""
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        target = os.readlink(str(path))
        digest = hashlib.sha256(f"symlink:{target}".encode("utf-8", errors="surrogateescape")).hexdigest()
        return st, digest
    if not stat.S_ISREG(st.st_mode):
        digest = hashlib.sha256(f"special:{stat.S_IFMT(st.st_mode)}".encode("ascii")).hexdigest()
        return st, digest

    h = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(131072)
            if not chunk:
                break
            h.update(chunk)
    after = path.lstat()
    if (after.st_ino, after.st_size, after.st_mtime_ns) != (st.st_ino, st.st_size, st.st_mtime_ns):
        # File mutated mid-read; re-read once
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(131072), b""):
                h.update(chunk)
        after = path.lstat()
    return after, h.hexdigest()


class StateCache:
    """Self-healing SQLite cache shared across worktrees via <git-common-dir>/devstatus/state.sqlite."""

    def __init__(self, db_path: Path, *, memory_only: bool = False) -> None:
        self.db_path = db_path
        if memory_only:
            self._conn = sqlite3.connect(":memory:")
            self._conn.executescript(_SCHEMA_SQL)
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open_or_reset()

    def _open_or_reset(self) -> sqlite3.Connection:
        for attempt in range(2):
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = sqlite3.connect(str(self.db_path), timeout=15.0)
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.executescript(_SCHEMA_SQL)
                return conn
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    conn.close()
                if attempt == 0 and _is_corruption_error(exc):
                    for suffix in ("", "-wal", "-shm"):
                        try:
                            Path(str(self.db_path) + suffix).unlink()
                        except OSError:
                            pass
                else:
                    conn = sqlite3.connect(":memory:")
                    conn.executescript(_SCHEMA_SQL)
                    return conn
        raise RuntimeError("unreachable")

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "StateCache":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def hash_files(self, repo_key: str, repo_root: Path, rel_paths: Iterable[str]) -> Dict[str, Tuple[int, str]]:
        """Return {rel_path: (imode, sha256)} using stat cache with read+write racy-git protection."""
        paths = sorted(set(rel_paths))
        if not paths:
            return {}

        cached: Dict[str, Tuple[int, int, int, int, int, int, str]] = {}
        try:
            rows = self._conn.execute(
                "SELECT rel_path, dev, ino, mode, size, mtime_ns, ctime_ns, sha256 FROM file_hashes WHERE repo_key = ?",
                (repo_key,),
            ).fetchall()
            for r in rows:
                cached[r[0]] = (r[1], r[2], r[3], r[4], r[5], r[6], r[7])
        except sqlite3.DatabaseError:
            cached = {}

        now_ns = time.time_ns()
        results: Dict[str, Tuple[int, str]] = {}
        updates: List[Tuple[Any, ...]] = []
        racy_evict: List[str] = []
        live_set = set(paths)

        for rel in paths:
            full = repo_root / rel
            try:
                st = full.lstat()
            except FileNotFoundError:
                continue

            imode = stat.S_IFMT(st.st_mode) | stat.S_IMODE(st.st_mode)
            row = cached.get(rel)
            # Racy-git guard: only trust stat cache if file timestamps are strictly older than 1s
            safe_age = (now_ns - st.st_mtime_ns > 1_000_000_000) and (now_ns - st.st_ctime_ns > 1_000_000_000)
            if (
                row is not None
                and safe_age
                and stat.S_ISREG(st.st_mode)
                and row[:6] == (st.st_dev, st.st_ino, imode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            ):
                results[rel] = (stat.S_IMODE(st.st_mode), row[6])
                continue

            try:
                after_st, digest = _stream_file_sha256(full)
            except FileNotFoundError:
                continue
            after_imode = stat.S_IFMT(after_st.st_mode) | stat.S_IMODE(after_st.st_mode)
            results[rel] = (stat.S_IMODE(after_st.st_mode), digest)

            if stat.S_ISREG(after_st.st_mode):
                write_safe = (
                    (time.time_ns() - after_st.st_mtime_ns > 1_000_000_000)
                    and (time.time_ns() - after_st.st_ctime_ns > 1_000_000_000)
                )
                if write_safe:
                    updates.append(
                        (
                            repo_key,
                            rel,
                            after_st.st_dev,
                            after_st.st_ino,
                            after_imode,
                            after_st.st_size,
                            after_st.st_mtime_ns,
                            after_st.st_ctime_ns,
                            digest,
                        )
                    )
                elif rel in cached:
                    # Evict any prior row so a sub-second in-place rewrite cannot serve a stale hash later
                    racy_evict.append(rel)

        stale_keys = [k for k in cached if k not in live_set] + racy_evict
        if updates or stale_keys:
            try:
                with self._conn:
                    if updates:
                        self._conn.executemany(
                            """
                            INSERT OR REPLACE INTO file_hashes
                            (repo_key, rel_path, dev, ino, mode, size, mtime_ns, ctime_ns, sha256)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            updates,
                        )
                    if stale_keys and len(stale_keys) < 10000:
                        self._conn.executemany(
                            "DELETE FROM file_hashes WHERE repo_key = ? AND rel_path = ?",
                            [(repo_key, k) for k in stale_keys],
                        )
            except sqlite3.DatabaseError:
                pass

        return results

    def sync_journal_events(self, task_id: str, events: List[Dict[str, Any]]) -> None:
        """Idempotently index new journal events into FTS5; rebuild task slice if prefix changed."""
        if not events:
            return
        try:
            indexed = [
                r[0]
                for r in self._conn.execute(
                    "SELECT event_sha256 FROM fts_indexed_events WHERE task_id = ? ORDER BY event_n",
                    (task_id,),
                ).fetchall()
            ]
            count = len(indexed)
            # Merged journals can insert events anywhere in the order, so compare the whole indexed prefix.
            rebuild = count > len(events) or indexed != [str(e.get("sha256", "")) for e in events[:count]]

            with self._conn:
                start_idx = count
                if rebuild:
                    self._conn.execute("DELETE FROM fts_indexed_events WHERE task_id = ?", (task_id,))
                    self._conn.execute("DELETE FROM events_fts WHERE task_id = ?", (task_id,))
                    start_idx = 0

                revoked_ids = {
                    e["item"].get("ref")
                    for e in events
                    if e.get("item", {}).get("kind") == "REVOKE"
                }
                if revoked_ids and start_idx > 0:
                    # Ensure revoked text is scrubbed from FTS5 immediately
                    self._conn.execute("DELETE FROM fts_indexed_events WHERE task_id = ?", (task_id,))
                    self._conn.execute("DELETE FROM events_fts WHERE task_id = ?", (task_id,))
                    start_idx = 0

                to_meta: List[Tuple[str, int, str]] = []
                to_fts: List[Tuple[str, str, str, str, str, str, str, str]] = []
                for ev in events[start_idx:]:
                    item = ev.get("item", {})
                    ev_id = str(item.get("id", ""))
                    redacted = ev_id in revoked_ids or item.get("ref") in revoked_ids
                    to_meta.append((task_id, int(ev["n"]), str(ev.get("sha256", ""))))
                    to_fts.append(
                        (
                            task_id,
                            ev_id,
                            str(ev["n"]),
                            str(item.get("kind", "")),
                            str(item.get("object", "")),
                            str(item.get("outcome", "")),
                            "" if redacted else str(item.get("text", "")),
                            "" if redacted else str(item.get("evidence", "")),
                        )
                    )
                if to_meta:
                    self._conn.executemany(
                        "INSERT INTO fts_indexed_events (task_id, event_n, event_sha256) VALUES (?, ?, ?)",
                        to_meta,
                    )
                    self._conn.executemany(
                        """
                        INSERT INTO events_fts (task_id, event_id, event_n, kind, object, outcome, text, evidence)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        to_fts,
                    )
        except sqlite3.DatabaseError:
            pass

    def search_events(
        self,
        query: str,
        *,
        task_id: Optional[str] = None,
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """Full-text search across journal decisions, failed attempts, and notes."""
        tokens = [t.strip('"') for t in query.split() if t.strip('"')]
        if not tokens:
            return []
        fts_query = " AND ".join(f'"{t}"*' for t in tokens)
        sql = """
            SELECT task_id, event_id, event_n, kind, object, outcome, text, evidence
            FROM events_fts
            WHERE events_fts MATCH ?
        """
        params: List[Any] = [fts_query]
        if task_id:
            sql += " AND task_id = ?"
            params.append(task_id)
        sql += " ORDER BY rank LIMIT ?"
        params.append(max(1, min(limit, 100)))
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.DatabaseError:
            return []
        return [
            {
                "task_id": r[0],
                "event_id": r[1],
                "n": int(r[2]),
                "kind": r[3],
                "object": r[4],
                "outcome": r[5] or None,
                "text": r[6],
                "evidence": r[7] or None,
            }
            for r in rows
        ]
