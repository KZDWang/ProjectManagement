"""Regression tests for the PR #1 review round: dependency propagation, effective-time choices, immutable
spec versions, over-budget handoffs, verification wording, fail-closed hooks, upcoming limits, failure dedupe."""
from __future__ import annotations

import gc
import json
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import warnings

from helpers import git_init_sample
from devstatus.cache import StateCache
from devstatus.errors import BlockedError, ValidationError
from devstatus.guard import check_write_guard
from devstatus.handoff import assemble_handoff, render_brief
from devstatus.hosts import _blocking, check_hook_command, install_claude_code_hooks
from devstatus.journal import TaskJournal
from devstatus.specs import inspect_specs, record_spec_decision
from devstatus.store import init_store, open_store
from devstatus.tasks import claim_task, create_task, list_tasks, release_task, set_task_control
from devstatus.verify import run_verification

OK_CMD = f"{sys.executable} -c pass"


class ReviewRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        git_init_sample(
            self.repo,
            {"a/x.txt": "a", "b/x.txt": "b", "c/x.txt": "c", "d/x.txt": "d", "docs/a.md": "# Spec\nA\n", "docs/b.md": "# Spec\nB\n"},
        )
        self.store, _ = init_store(self.repo)

    def brief(self, tid: str) -> str:
        return render_brief(assemble_handoff(open_store(self.repo), tid))

    # -- RISK-02 ------------------------------------------------------------------------------

    def _chain(self) -> None:
        create_task(self.store, "A", "Schema", scope=["a/**"], verify_cmd=OK_CMD)
        create_task(self.store, "D", "Other upstream", scope=["d/**"], verify_cmd=OK_CMD)
        create_task(self.store, "B", "API", scope=["b/**"], verify_cmd=OK_CMD, depends_on=["A", "D"])
        create_task(self.store, "C", "Frontend", scope=["c/**"], verify_cmd=OK_CMD, depends_on=["B"])
        for tid in ("A", "D", "B"):
            run_verification(self.store, tid, [])
            set_task_control(self.store, tid, "CLOSED", reason="done")
        run_verification(self.store, "C", [])

    def test_reopened_upstream_blocks_direct_and_indirect_downstream(self) -> None:
        self._chain()
        set_task_control(self.store, "A", "ACTIVE", reason="redo schema")

        # Indirect: C depends on closed B, whose upstream A reopened.
        self.assertFalse(assemble_handoff(self.store, "C")["can_continue"])
        with self.assertRaises(BlockedError):
            check_write_guard(self.store, "C", "c/x.txt")
        with self.assertRaises(BlockedError) as close_c:
            set_task_control(self.store, "C", "CLOSED", reason="done")
        self.assertEqual(close_c.exception.code, "CLOSE_DEPENDENCIES_UNMET")

        # Closed B is flagged for re-check everywhere a reader looks.
        rows = {r["id"]: r for r in list_tasks(self.store)}
        self.assertTrue(rows["B"]["needs_recheck"])
        self.assertIn("UPSTREAM_REOPENED_RECHECK", [b["code"] for b in assemble_handoff(self.store, "B")["blockers"]])

        # Direct: reopened B cannot close while A is open; multiple upstreams are all reported.
        set_task_control(self.store, "B", "ACTIVE", reason="follow schema")
        set_task_control(self.store, "D", "ACTIVE", reason="also redo")
        run_verification(self.store, "B", [])
        with self.assertRaises(BlockedError) as close_b:
            set_task_control(self.store, "B", "CLOSED", reason="done")
        self.assertEqual({d["task_id"] for d in close_b.exception.details["dependencies"]}, {"A", "D"})

        for tid in ("A", "D"):
            run_verification(self.store, tid, [])
            set_task_control(self.store, tid, "CLOSED", reason="done")
        self.assertEqual(set_task_control(self.store, "B", "CLOSED", reason="done").control.state, "CLOSED")

    # -- RISK-03 ------------------------------------------------------------------------------

    def test_backfilled_earlier_choice_does_not_displace_newer_one(self) -> None:
        create_task(self.store, "T", "Sorting")
        j = TaskJournal(self.store, "T")
        j.append({"kind": "CHOOSE", "object": "sort", "text": "number", "effective_at": "2026-12-19T02:00:00Z"})
        j.append({"kind": "CHOOSE", "object": "sort", "text": "date", "effective_at": "2026-12-19T01:00:00Z"})

        def current(as_of: str = "") -> str:
            st = TaskJournal(open_store(self.repo), "T").show(as_of=as_of or None)["state"]
            return {r["id"]: r for r in st["history"]}[st["choices"]["sort"]]["text"]

        self.assertEqual(
            [current("2026-12-19T01:30:00Z"), current("2026-12-19T02:30:00Z"), current()],
            ["date", "number", "number"],
        )
        # Same effective time: the later record wins.
        j.append({"kind": "CHOOSE", "object": "sort", "text": "id", "effective_at": "2026-12-19T02:00:00Z"})
        self.assertEqual(current(), "id")

    # -- EXTRA-01 -----------------------------------------------------------------------------

    def test_spec_version_names_one_content_forever(self) -> None:
        create_task(self.store, "T", "Spec")
        record_spec_decision(self.store, "T", source_file=self.repo / "docs/a.md", kind="ADOPT", version="v1")
        archive = self.store.specs_dir("T") / "spec-v1.md"
        before = archive.read_bytes()
        chain_before = self.store.decisions_file("T").read_bytes()

        with self.assertRaises(ValidationError) as err:
            record_spec_decision(self.store, "T", source_file=self.repo / "docs/b.md", kind="DRAFT", version="v1")
        self.assertEqual(err.exception.code, "SPEC_VERSION_EXISTS")
        self.assertEqual(archive.read_bytes(), before)

        again = record_spec_decision(self.store, "T", source_file=self.repo / "docs/a.md", kind="DRAFT", version="v1")
        self.assertEqual(again["write"], "ALREADY_RECORDED")
        self.assertEqual(self.store.decisions_file("T").read_bytes(), chain_before)
        self.assertEqual(inspect_specs(self.store, "T", required_purposes=["spec"])["status"], "OK")

        nxt = record_spec_decision(self.store, "T", source_file=self.repo / "docs/b.md", kind="DRAFT")
        self.assertEqual(nxt["version"], "v2")

    # -- EXTRA-02 / RISK-05 -------------------------------------------------------------------

    def test_over_budget_tasks_still_explain_why_they_stop_in_every_entry(self) -> None:
        create_task(self.store, "BIG", "One huge note")
        TaskJournal(self.store, "BIG").append({"kind": "CHOOSE", "object": "big", "text": "x" * 36000})
        create_task(self.store, "MANY", "Many notes")
        for i in range(34):
            TaskJournal(self.store, "MANY").append({"kind": "CHOOSE", "object": f"o{i}", "text": "y" * 1000})
        for tid in ("BIG", "MANY"):
            claim_task(self.store, tid)  # the hook resolves the task from this worktree's claim
            packet = assemble_handoff(open_store(self.repo), tid)
            self.assertFalse(packet["can_continue"])
            text = render_brief(packet)
            self.assertIn("CONTEXT_OVER_BUDGET", text)
            self.assertIn(f"devstatus handoff {tid} --unbounded", text)
            hook = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] / "devstatus"), "guard", "--cc-hook"],
                input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": f"s-{tid}", "cwd": str(self.repo)}),
                capture_output=True,
                text=True,
                cwd=self.repo,
                env={"PATH": "/usr/bin:/bin", "DEVSTATUS_TEST": "1"},
            )
            self.assertEqual(hook.returncode, 0, hook.stderr)
            self.assertIn("CONTEXT_OVER_BUDGET", hook.stdout)
            release_task(self.store, tid)

    def test_upcoming_limits_are_visible_before_they_apply(self) -> None:
        create_task(self.store, "T", "Limits")
        TaskJournal(self.store, "T").append(
            {"kind": "LIMIT", "action": "write", "text": "FUTUREMARK freeze", "effective_at": "2090-01-01T00:00:00Z"}
        )
        self.assertIn("FUTUREMARK freeze", self.brief("T"))
        self.assertEqual(assemble_handoff(self.store, "T")["upcoming"][0]["effective_at"], "2090-01-01T00:00:00Z")

    # -- EXTRA-04 -----------------------------------------------------------------------------

    def test_unverified_tasks_never_read_as_verified(self) -> None:
        create_task(self.store, "T", "No gate")
        brief = self.brief("T")
        self.assertIn("NOT CONFIGURED", brief)
        self.assertNotIn("match current inputs", brief)
        closed = set_task_control(self.store, "T", "CLOSED", reason="done")
        self.assertIn("[closed without verification]", closed.control.reason)

        create_task(self.store, "G", "Gate set", verify_cmd=OK_CMD)
        self.assertIn("NOT RUN", self.brief("G"))

    # -- RISK-09 ------------------------------------------------------------------------------

    def test_repeated_failure_is_one_reminder_with_count_but_full_history(self) -> None:
        create_task(self.store, "T", "Repeats")
        for _ in range(10):
            TaskJournal(self.store, "T").append(
                {"kind": "ATTEMPT", "outcome": "FAILED", "text": "sort by date breaks", "paths": ["a/x.txt"]}
            )
        brief = self.brief("T")
        self.assertEqual(brief.count("sort by date breaks"), 1)
        self.assertIn("(x10)", brief)
        self.assertEqual(len(TaskJournal(self.store, "T").show()["state"]["history"]), 10)

    # -- Hooks fail closed --------------------------------------------------------------------

    def test_hook_install_self_checks_and_guard_hooks_fail_closed(self) -> None:
        with patch("devstatus.hosts.shutil.which", return_value=None):
            install_claude_code_hooks(self.store)
        settings = json.loads((self.repo / ".claude/settings.json").read_text())
        pre = settings["hooks"]["PreToolUse"][-1]["hooks"][0]["command"]
        self.assertIn("PYTHONPATH=", pre)

        # The installed guard really blocks a forged-evidence edit.
        payload = json.dumps(
            {"hook_event_name": "PreToolUse", "tool_name": "Edit", "cwd": str(self.repo),
             "tool_input": {"file_path": ".devstatus/config.json"}}
        )
        proc = subprocess.run(["/bin/sh", "-c", pre], input=payload, capture_output=True, text=True, cwd=self.repo)
        self.assertEqual(proc.returncode, 2, proc.stderr)

        # A guard that cannot start becomes a block, not a silent pass.
        broken = subprocess.run(["/bin/sh", "-c", _blocking("(exit 127)")], capture_output=True, text=True)
        self.assertEqual(broken.returncode, 2)
        self.assertIn("could not run", broken.stderr)
        with self.assertRaises(ValidationError) as err:
            check_hook_command(self.store, "definitely-not-devstatus-xyz guard --cc-hook")
        self.assertEqual(err.exception.code, "HOOK_COMMAND_BROKEN")

    # -- F01 ----------------------------------------------------------------------------------

    def test_corrupt_cache_reset_does_not_leak_connections(self) -> None:
        db = self.store.cache_db
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b"not a sqlite database" * 100)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with StateCache(db):
                pass
            gc.collect()
        self.assertFalse([w for w in caught if issubclass(w.category, ResourceWarning)])


if __name__ == "__main__":
    unittest.main()
