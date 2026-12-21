"""Tests for `verify` receipt freshness, 32 KiB handoff bounding, 1,500-char brief, multi-worktree claims, and host hooks."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

from helpers import git_init_sample
from devstatus import EXIT_BLOCKED, EXIT_INVALID_ARGS, EXIT_OK
from devstatus.cli import entrypoint, run_cli
from devstatus.errors import BlockedError
from devstatus.git_ops import GIT_BIN
from devstatus.guard import check_stop_guard, check_write_guard
from devstatus.handoff import (
    AgentSlot,
    BRIEF_MAX_CHARS,
    HANDOFF_BUDGET_BYTES,
    assemble_handoff,
    render_brief,
)
from devstatus.journal import TaskJournal
from devstatus.specs import record_spec_decision
from devstatus.store import init_store, open_store
from devstatus.tasks import claim_task, create_task, set_task_control
from devstatus.verify import run_verification


class VerifyHandoffWorktreeAndHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.repo = self.base / "main-repo"
        git_init_sample(
            self.repo,
            {
                "docs/spec.md": "# CSV Export Spec\nMust handle commas inside quoted strings.\n",
                "src/export/csv_out.py": "import csv, io\ndef dump(row):\n    b = io.StringIO()\n    csv.writer(b).writerow(row)\n    return b.getvalue().strip()\n",
                "src/unrelated.py": "FLAG = True\n",
                "tests/check_csv.py": "import sys\nsys.path.insert(0, 'src')\nfrom export.csv_out import dump\nassert dump(['Cloud,South', '47']) == '\"Cloud,South\",47'\n",
            },
        )
        self.store, _ = init_store(self.repo)
        create_task(
            self.store,
            "T-01",
            "Quote-safe CSV export",
            scope=["src/export/**", "tests/**"],
            required_specs=["spec"],
            verify_cmd=f"{sys.executable} tests/check_csv.py",
        )
        record_spec_decision(self.store, "T-01", source_file=self.repo / "docs/spec.md", kind="ADOPT", version="v1")

    def test_verify_lifecycle_exact_stale_file_and_close_gate(self) -> None:
        # Before verify, closing is blocked!
        with self.assertRaises(BlockedError) as close_err:
            set_task_control(self.store, "T-01", "CLOSED", reason="Premature close")
        self.assertEqual(close_err.exception.code, "CLOSE_VERIFICATION_REQUIRED")

        # Run real verification command -> VALID_PASS
        ver = run_verification(self.store, "T-01", [sys.executable, "tests/check_csv.py"])
        self.assertEqual(ver.status, "VALID_PASS")
        self.assertEqual(ver.applicability, "MATCH")

        # Out-of-scope edit does NOT invalidate scoped receipt!
        (self.repo / "src/unrelated.py").write_text("FLAG = False\n")
        packet_ok = assemble_handoff(self.store, "T-01")
        self.assertEqual(packet_ok["verification"]["applicability"], "MATCH")
        self.assertEqual(check_stop_guard(self.store, "T-01")["allowed"], True)

        # In-scope edit immediately marks receipt STALE and names exact modified file!
        (self.repo / "src/export/csv_out.py").write_text("# comment added after test\n" + (self.repo / "src/export/csv_out.py").read_text())
        packet_stale = assemble_handoff(self.store, "T-01")
        self.assertEqual(packet_stale["verification"]["applicability"], "STALE")
        self.assertEqual(packet_stale["verification"]["changed_files"]["modified"], ["src/export/csv_out.py"])

        # Stop guard blocks premature completion when receipt is STALE!
        with self.assertRaises(BlockedError) as stop_err:
            check_stop_guard(self.store, "T-01")
        self.assertEqual(stop_err.exception.code, "VERIFICATION_REQUIRED_BEFORE_STOP")
        self.assertIn("src/export/csv_out.py", stop_err.exception.message)

        # Re-verifying restores VALID_PASS and permits task close
        run_verification(self.store, "T-01", [])
        closed = set_task_control(self.store, "T-01", "CLOSED", reason="Shipped and verified")
        self.assertEqual(closed.control.state, "CLOSED")

    def test_handoff_32kib_budget_brief_cap_and_agent_slot(self) -> None:
        journal = TaskJournal(self.store, "T-01")
        journal.append({"id": "fail-1", "kind": "ATTEMPT", "outcome": "FAILED", "text": "split(',') broke on Cloud,South"})
        for i in range(120):
            journal.append({"kind": "NOTE", "text": f"Verbose exploration note #{i}: " + ("detail " * 80)})

        packet = assemble_handoff(self.store, "T-01", bounded=True)
        encoded = json.dumps(packet, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        self.assertLessEqual(len(encoded), HANDOFF_BUDGET_BYTES)
        self.assertGreater(packet["context_budget"]["dropped_events"], 0)
        # Critical failed attempt MUST survive budget pruning!
        surviving_ids = {e["id"] for e in packet["events"]}
        self.assertIn("fail-1", surviving_ids)

        brief = render_brief(packet)
        self.assertLessEqual(len(brief), BRIEF_MAX_CHARS)
        self.assertIn("fail-1", brief)

        # AgentSlot unchanged digest suppression
        slot = AgentSlot()

        def poll(prev_sha: Optional[str]) -> Dict[str, Any]:
            p = assemble_handoff(self.store, "T-01")
            if prev_sha == p["state_sha256"]:
                return {"unchanged": True, "state_sha256": prev_sha}
            return p

        self.assertTrue(slot.refresh(poll))
        self.assertFalse(slot.refresh(poll))

    def test_multi_worktree_shared_claims_and_write_guard(self) -> None:
        subprocess.run([GIT_BIN, "add", ".devstatus"], cwd=self.repo, check=True)
        subprocess.run([GIT_BIN, "commit", "-qm", "Track T-01"], cwd=self.repo, check=True)

        wt2 = self.base / "wt-codex"
        subprocess.run([GIT_BIN, "worktree", "add", "-q", "-b", "feat/T-01-wt", str(wt2)], cwd=self.repo, check=True)
        self.addCleanup(lambda: subprocess.run([GIT_BIN, "worktree", "remove", "--force", str(wt2)], cwd=self.repo))

        wt2_store = open_store(wt2)
        # Both worktrees MUST share the exact same <git-common-dir>/devstatus runtime directory!
        self.assertEqual(self.store.runtime_dir, wt2_store.runtime_dir)

        # Claim T-01 in worktree 1 (Claude Code)
        claim_task(self.store, "T-01", owner="claude")

        # Worktree 2 (Codex) trying to claim T-01 or claim an overlapping-scope task T-02 is BLOCKED!
        with self.assertRaises(BlockedError) as c_err:
            claim_task(wt2_store, "T-01", owner="codex")
        self.assertEqual(c_err.exception.code, "ALREADY_CLAIMED")

        # Worktree 2 write guard blocks editing T-01's files!
        with self.assertRaises(BlockedError) as w_err:
            check_write_guard(wt2_store, "T-01", "src/export/csv_out.py")
        self.assertEqual(w_err.exception.code, "CLAIMED_BY_OTHER_WORKTREE")

        with self.assertRaises(BlockedError) as close_err:
            set_task_control(wt2_store, "T-01", "CLOSED", reason="done")
        self.assertEqual(close_err.exception.code, "CLAIMED_BY_OTHER_WORKTREE")
        self.assertEqual(assemble_handoff(self.store, "T-01")["claim"]["owner"], "claude")

        # Worktree 1 can write in-scope, CANNOT write out-of-scope, CANNOT forge receipt.json, and stops on PAUSED!
        self.assertTrue(check_write_guard(self.store, "T-01", "src/export/csv_out.py")["allowed"])
        with self.assertRaises(BlockedError) as scope_err:
            check_write_guard(self.store, "T-01", "src/unrelated.py")
        self.assertEqual(scope_err.exception.code, "OUT_OF_SCOPE_WRITE")

        with self.assertRaises(BlockedError) as forge_err:
            check_write_guard(self.store, "T-01", ".devstatus/tasks/T-01/receipt.json")
        self.assertEqual(forge_err.exception.code, "FORGED_EVIDENCE_BLOCKED")

        set_task_control(self.store, "T-01", "PAUSED", reason="Wait for product review")
        with self.assertRaises(BlockedError) as pause_err:
            check_write_guard(self.store, "T-01", "src/export/csv_out.py")
        self.assertEqual(pause_err.exception.code, "TASK_PAUSED")

    def test_cli_host_install_and_cc_hook_protocol_exit_codes(self) -> None:
        # Install all 3 hosts (Claude Code, Codex AGENTS.md, Hermes SKILL.md) twice to verify idempotency
        for _ in range(2):
            code = run_cli(["-C", str(self.repo), "init", "--team", "--host", "all"])
            self.assertEqual(code, EXIT_OK)

        cc_settings = json.loads((self.repo / ".claude/settings.json").read_text())
        self.assertEqual(len(cc_settings["hooks"]["PreToolUse"]), 1)
        self.assertIn("<!-- devstatus:begin -->", (self.repo / "AGENTS.md").read_text())
        self.assertTrue((self.repo / ".hermes/skills/devstatus/SKILL.md").is_file())

        # Simulate Claude Code SessionStart hook stdin
        out_buf = io.StringIO()
        with patch("sys.stdin", io.StringIO('{"hook_event_name":"SessionStart"}')), patch("sys.stdout", out_buf):
            self.assertEqual(run_cli(["-C", str(self.repo), "guard", "--cc-hook"]), EXIT_OK)
        self.assertIn("[DevStatus] Task T-01", out_buf.getvalue())

        # Simulate Claude Code PreToolUse blocking an out-of-scope Edit with exit code 2!
        cc_edit_payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.repo / "src/unrelated.py")},
            }
        )
        err_buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(cc_edit_payload)), patch("sys.stderr", err_buf):
            with self.assertRaises(SystemExit) as ex:
                entrypoint(["-C", str(self.repo), "guard", "--cc-hook"])
        self.assertEqual(ex.exception.code, EXIT_BLOCKED)  # Exit 2!
        self.assertIn("OUT_OF_SCOPE_WRITE", err_buf.getvalue())

        # Invalid CLI flag exits with EXIT_INVALID_ARGS (4), never 2!
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as bad_ex:
                entrypoint(["-C", str(self.repo), "--nonexistent-flag"])
        self.assertEqual(bad_ex.exception.code, EXIT_INVALID_ARGS)


if __name__ == "__main__":
    unittest.main()
