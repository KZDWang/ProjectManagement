"""Regression tests covering all 8 P0 & P1 findings from the independent Agent Architect audit."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import ROOT, git_init_sample
from devstatus import EXIT_BLOCKED, EXIT_OK
from devstatus.cache import StateCache
from devstatus.cli import entrypoint, run_cli
from devstatus.errors import BlockedError, ValidationError
from devstatus.git_ops import GIT_BIN
from devstatus.guard import check_stop_guard, check_write_guard
from devstatus.handoff import assemble_handoff
from devstatus.journal import SNAPSHOT_INTERVAL, TaskJournal
from devstatus.store import init_store, open_store
from devstatus.tasks import claim_task, create_task, set_task_control
from devstatus.verify import run_verification
from devstatus.workspace import path_matches_rule


class ArchitectAuditRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        git_init_sample(
            self.repo,
            {
                ".github/workflows/ci.yml": "name: CI\n",
                "src/core/calc.py": "def add(a, b): return a + b\n",
                "src/other/view.py": "VIEW = 1\n",
                "tests/test_calc.py": "import sys\nsys.path.insert(0, 'src')\nfrom core.calc import add\nassert add(2, 3) == 5\n",
            },
        )
        self.store, _ = init_store(self.repo)

    def test_p0_1_git_add_and_commit_do_not_invalidate_valid_receipt(self) -> None:
        create_task(
            self.store,
            "CALC-1",
            "Add helper",
            scope=["src/core/**", "tests/**"],
            verify_cmd=f"{sys.executable} tests/test_calc.py",
        )
        # Modify tracked file AND create a new untracked file BEFORE running verify
        (self.repo / "src/core/calc.py").write_text("def add(a, b): return a + b\n# verified edit\n")
        (self.repo / "src/core/extra.py").write_text("BONUS = 10\n")

        ver = run_verification(self.store, "CALC-1", [])
        self.assertEqual(ver.status, "VALID_PASS")

        # Now run `git add` -> receipt MUST remain VALID_PASS!
        subprocess.run([GIT_BIN, "add", "src/core/calc.py", "src/core/extra.py"], cwd=self.repo, check=True)
        after_stage = assemble_handoff(self.store, "CALC-1")
        self.assertEqual(after_stage["verification"]["status"], "VALID_PASS")
        self.assertEqual(after_stage["verification"]["applicability"], "MATCH")

        # Now run `git commit` -> receipt MUST STILL remain VALID_PASS and allow `task close`!
        subprocess.run([GIT_BIN, "commit", "-qm", "Commit verified work"], cwd=self.repo, check=True)
        after_commit = assemble_handoff(self.store, "CALC-1")
        self.assertEqual(after_commit["verification"]["status"], "VALID_PASS")
        closed = set_task_control(self.store, "CALC-1", "CLOSED", reason="Clean commit after verify")
        self.assertEqual(closed.control.state, "CLOSED")

    def test_p0_2_dummy_verify_command_blocked_and_positional_task_cli_works(self) -> None:
        create_task(
            self.store,
            "CALC-2",
            "Strict verify cmd",
            scope=["src/core/**"],
            verify_cmd=f"{sys.executable} tests/test_calc.py",
        )
        # Agent tries to forge a passing receipt by running `python3 -c "pass"` instead of verify_cmd!
        forged = run_verification(self.store, "CALC-2", [sys.executable, "-c", "pass"])
        self.assertEqual(forged.verdict, "PASS")
        self.assertEqual(forged.applicability, "COMMAND_MISMATCH")
        self.assertEqual(forged.status, "STALE_PASS")

        with self.assertRaises(BlockedError) as stop_blk:
            check_stop_guard(self.store, "CALC-2")
        self.assertEqual(stop_blk.exception.code, "VERIFICATION_REQUIRED_BEFORE_STOP")
        self.assertIn("Command mismatch", stop_blk.exception.message)

        with self.assertRaises(BlockedError):
            set_task_control(self.store, "CALC-2", "CLOSED", reason="Try close with dummy cmd")

        # Positional task ID on CLI (`verify CALC-2 -- ...`, `verify CALC-2`, and `log CALC-2 --failed ...`) works!
        self.assertEqual(run_cli(["-C", str(self.repo), "log", "CALC-2", "--failed", "Tried dummy cmd"]), EXIT_OK)
        self.assertEqual(
            run_cli(["-C", str(self.repo), "verify", "CALC-2", "--", sys.executable, "tests/test_calc.py"]),
            EXIT_OK,
        )
        self.assertEqual(run_cli(["-C", str(self.repo), "verify", "CALC-2"]), EXIT_OK)
        self.assertTrue(check_stop_guard(self.store, "CALC-2")["allowed"])

    def test_p0_3_and_p0_4_cross_worktree_instant_pause_and_unclaimed_guard(self) -> None:
        create_task(self.store, "T-10", "Core work", scope=["src/core/**"])
        create_task(self.store, "T-20", "View work", scope=["src/other/**"])
        subprocess.run([GIT_BIN, "add", ".devstatus"], cwd=self.repo, check=True)
        subprocess.run([GIT_BIN, "commit", "-qm", "Add two tasks"], cwd=self.repo, check=True)

        wt2 = self.base / "wt-sibling"
        subprocess.run([GIT_BIN, "worktree", "add", "-q", "-b", "feat/sibling", str(wt2)], cwd=self.repo, check=True)
        self.addCleanup(lambda: subprocess.run([GIT_BIN, "worktree", "remove", "--force", str(wt2)], cwd=self.repo))

        wt2_store = open_store(wt2)

        # P0-4a: Main worktree claims T-10 (`src/core/**`). Sibling worktree has NO claimed task (`task_id = None`),
        # yet trying to edit `src/core/calc.py` from wt2 MUST be blocked!
        claim_task(self.store, "T-10", owner="claude")
        with self.assertRaises(BlockedError) as claim_blk:
            check_write_guard(wt2_store, None, "src/core/calc.py")
        self.assertEqual(claim_blk.exception.code, "CLAIMED_BY_OTHER_WORKTREE")

        # P0-4b: Direct edits to task.json, config.json, and .claude/settings.json are ALWAYS blocked!
        for protected in (".devstatus/tasks/T-10/task.json", ".devstatus/config.json", ".claude/settings.json"):
            with self.assertRaises(BlockedError):
                check_write_guard(wt2_store, None, protected)

        # P0-3: Sibling worktree claims T-20. Human pauses T-20 from MAIN worktree WITHOUT git commit!
        claim_task(wt2_store, "T-20", owner="codex")
        self.assertTrue(check_write_guard(wt2_store, "T-20", "src/other/view.py")["allowed"])

        set_task_control(self.store, "T-20", "PAUSED", reason="Immediate emergency stop from main terminal")

        # Sibling worktree immediately sees PAUSED in 0ms!
        wt2_handoff = assemble_handoff(wt2_store, "T-20")
        self.assertEqual(wt2_handoff["control"]["state"], "PAUSED")
        with self.assertRaises(BlockedError) as pause_blk:
            check_write_guard(wt2_store, "T-20", "src/other/view.py")
        self.assertEqual(pause_blk.exception.code, "TASK_PAUSED")

        # Resuming from main terminal immediately unblocks sibling worktree!
        set_task_control(self.store, "T-20", "ACTIVE", reason="Cleared to proceed")
        self.assertTrue(check_write_guard(wt2_store, "T-20", "src/other/view.py")["allowed"])

    def test_p1_1_glob_hidden_dirs_and_nested_wildcards(self) -> None:
        self.assertTrue(path_matches_rule(".github/workflows/ci.yml", ".github/workflows/**"))
        self.assertTrue(path_matches_rule(".github/workflows/ci.yml", "./.github/workflows/**"))
        self.assertTrue(path_matches_rule("src/top.py", "src/**/*.py"))
        self.assertTrue(path_matches_rule("src/a/b/deep.py", "src/**/*.py"))
        self.assertTrue(path_matches_rule("src/top.py", "src/*.py"))
        self.assertFalse(path_matches_rule("src/a/deep.py", "src/*.py"))

    def test_p1_2_racy_git_write_time_skip_and_lock_error_preserves_db(self) -> None:
        fresh_file = self.repo / "src/core/racy.py"
        fresh_file.write_text("V = 100\n")  # mtime is right now (<1s old)

        with StateCache(self.store.cache_db) as cache:
            res1 = cache.hash_files(str(self.repo), self.repo, ["src/core/racy.py"])
            self.assertIn("src/core/racy.py", res1)
            # Must NOT have been inserted into file_hashes during the 1-second racy window!
            rows = cache._conn.execute(
                "SELECT sha256 FROM file_hashes WHERE rel_path = 'src/core/racy.py'"
            ).fetchall()
            self.assertEqual(rows, [])

        # Simulate transient OperationalError("database is locked") -> must NOT delete state.sqlite!
        self.assertTrue(self.store.cache_db.is_file())
        with patch("sqlite3.connect", side_effect=[sqlite3.OperationalError("database is locked"), sqlite3.connect(":memory:")]):
            with StateCache(self.store.cache_db):
                pass
        self.assertTrue(self.store.cache_db.is_file())

    def test_p1_3_revoke_unlocks_pending_start_and_permanent_limit_protected(self) -> None:
        create_task(self.store, "J-1", "Journal edge cases")
        journal = TaskJournal(self.store, "J-1")

        # Permanent limit cannot be overwritten by a temporary expiring limit without WITHDRAW
        journal.append({"id": "lim-perm", "kind": "LIMIT", "object": "task", "action": "publish", "text": "Never publish"})
        with self.assertRaises(ValidationError) as lim_err:
            journal.append(
                {
                    "id": "lim-temp",
                    "kind": "LIMIT",
                    "object": "task",
                    "action": "publish",
                    "text": "Short limit",
                    "until": "2099-01-01T00:00:00Z",
                }
            )
        self.assertEqual(lim_err.exception.code, "ACTIVE_LIMIT_EXISTS")

        # Unresolved START revoked by REVOKE must unlock future START on same object
        journal.append({"id": "s-1", "kind": "START", "object": "worker", "text": "Sensitive input"})
        journal.append({"id": "rev-s1", "kind": "REVOKE", "object": "worker", "ref": "s-1", "text": "Scrub leaked input"})
        res = journal.append({"id": "s-2", "kind": "START", "object": "worker", "text": "Clean retry"})
        self.assertEqual(res["state"]["pending"], ["s-2"])

        # Future-effective NOTE before snapshot boundary is preserved when queried after effective_at
        journal.append(
            {
                "id": "future-note",
                "kind": "NOTE",
                "text": "Scheduled cutover reminder",
                "effective_at": "2099-05-01T00:00:00Z",
            }
        )
        for i in range(SNAPSHOT_INTERVAL + 2):
            journal.append({"kind": "NOTE", "text": f"pad {i}"})
        self.assertTrue(journal.snapshot_path.is_file())
        snap_doc = json.loads(journal.snapshot_path.read_text())
        self.assertTrue(snap_doc["has_scheduled"])
        future_view = TaskJournal(self.store, "J-1").show(as_of="2099-06-01T00:00:00Z")
        self.assertTrue(any(r["id"] == "future-note" for r in future_view["state"]["history"]))

    def test_p1_4_cc_hook_works_from_subdirectory_with_relative_path(self) -> None:
        create_task(self.store, "SUB-1", "Subdir edit", scope=["src/core/**"])
        # Vendored local launcher so _claude_hook_command uses "$CLAUDE_PROJECT_DIR"/devstatus.
        # `init` now runs the hook command once, so the launcher must really start.
        launcher = self.repo / "devstatus"
        launcher.write_text(
            "#!/usr/bin/env python3\nimport sys\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            "from devstatus.cli import entrypoint\nentrypoint()\n"
        )
        launcher.chmod(0o755)
        run_cli(["-C", str(self.repo), "init", "--team", "--host", "cc"])
        settings = json.loads((self.repo / ".claude/settings.json").read_text())
        cmd_str = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("$CLAUDE_PROJECT_DIR", cmd_str)

        # Simulate Claude Code running PreToolUse while cd'd into `repo/src` editing relative `other/view.py`
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "cwd": str(self.repo / "src"),
                "tool_name": "Edit",
                "tool_input": {"file_path": "other/view.py"},
            }
        )
        err_buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(payload)), patch("sys.stderr", err_buf):
            with self.assertRaises(SystemExit) as ex:
                entrypoint(["guard", "--cc-hook"])
        self.assertEqual(ex.exception.code, EXIT_BLOCKED)
        self.assertIn("OUT_OF_SCOPE_WRITE", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
