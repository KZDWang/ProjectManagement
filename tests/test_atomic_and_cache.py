"""Unit tests for atomic disk primitives, SQLite stat hash cache, racy-git safety, and FTS5 search."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devstatus.atomic import (
    atomic_write_json,
    clean_stale_pending,
    digest,
    load_json_file,
    loads_strict,
    parse_timestamp,
    validate_id,
)
from devstatus.cache import StateCache
from devstatus.errors import IntegrityError, ValidationError


class AtomicAndCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_duplicate_json_keys_and_invalid_ids_rejected(self) -> None:
        with self.assertRaises(IntegrityError):
            loads_strict('{"a": 1, "a": 2}')
        with self.assertRaises(ValidationError):
            validate_id("../escape")
        with self.assertRaises(ValidationError):
            validate_id("")
        self.assertEqual(validate_id("T-01_alpha.2"), "T-01_alpha.2")

    def test_timestamp_zoned_subsecond_ordering(self) -> None:
        t1 = parse_timestamp("2026-05-01T12:00:00.100Z")
        t2 = parse_timestamp("2026-05-01T12:00:00.1Z")
        t3 = parse_timestamp("2026-05-01T20:00:00.2+08:00")
        self.assertEqual(t1, t2)
        self.assertLess(t1, t3)
        with self.assertRaises(ValidationError):
            parse_timestamp("2026-05-01 12:00:00")  # missing zone

    def test_atomic_write_and_stale_pending_cleanup(self) -> None:
        target = self.base / "nested" / "state.json"
        sha = atomic_write_json(target, {"b": 2, "a": 1})
        loaded, actual_sha = load_json_file(target)
        self.assertEqual(loaded, {"a": 1, "b": 2})
        self.assertEqual(sha, actual_sha)

        orphan = target.parent / ".pending-state.json-deadbeef"
        orphan.write_text("partial")
        old_time = time.time() - 600
        os.utime(orphan, (old_time, old_time))
        self.assertEqual(clean_stale_pending(target.parent, max_age_seconds=60), 1)
        self.assertFalse(orphan.exists())

    def test_sqlite_stat_cache_racy_git_and_symlinks(self) -> None:
        repo = self.base / "repo"
        repo.mkdir()
        f1 = repo / "a.py"
        f1.write_text("x = 1\n")
        # Set mtime 10s in the past so second pass hits stat cache
        past = time.time() - 10
        os.utime(f1, (past, past))

        link = repo / "shortcut"
        link.symlink_to("../outside-not-followed")

        db = self.base / "state.sqlite"
        with StateCache(db) as cache:
            first = cache.hash_files("default", repo, ["a.py", "shortcut", "missing.py"])
            self.assertIn("a.py", first)
            self.assertIn("shortcut", first)
            self.assertNotIn("missing.py", first)

            # Same stat -> cache hit returns identical digest
            second = cache.hash_files("default", repo, ["a.py", "shortcut"])
            self.assertEqual(first, second)

            # Same-size overwrite within same second (racy-git): must re-read bytes and detect change!
            f1.write_text("x = 2\n")
            third = cache.hash_files("default", repo, ["a.py"])
            self.assertNotEqual(first["a.py"][1], third["a.py"][1])

    def test_corrupted_sqlite_self_heals_and_fts5_searches(self) -> None:
        db = self.base / "corrupt.sqlite"
        db.write_bytes(b"not a valid sqlite database header")
        with StateCache(db) as cache:
            events = [
                {
                    "n": 1,
                    "sha256": digest("e1"),
                    "item": {
                        "id": "att-1",
                        "kind": "ATTEMPT",
                        "object": "csv",
                        "outcome": "FAILED",
                        "text": "Naive comma split broke on quoted titles",
                        "evidence": "Expected 2 columns, got 3",
                    },
                },
                {
                    "n": 2,
                    "sha256": digest("e2"),
                    "item": {
                        "id": "dec-1",
                        "kind": "DECIDE",
                        "object": "csv",
                        "text": "Switch to Python standard csv.reader",
                    },
                },
            ]
            cache.sync_journal_events("T-01", events)
            hits = cache.search_events("comma quoted")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["event_id"], "att-1")

            # REVOKE must scrub redacted text from FTS5 index!
            events.append(
                {
                    "n": 3,
                    "sha256": digest("e3"),
                    "item": {"id": "rev-1", "kind": "REVOKE", "object": "csv", "ref": "att-1", "text": "scrub"},
                }
            )
            cache.sync_journal_events("T-01", events)
            self.assertEqual(cache.search_events("comma quoted"), [])
            self.assertEqual(len(cache.search_events("csv.reader")), 1)


if __name__ == "__main__":
    unittest.main()
