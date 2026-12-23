"""Tests for Git-tracked per-writer journals, last-green snapshots, CI replay, host hooks, recall, and owner-only policy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

from helpers import CLI, git_init_sample
from devstatus import EXIT_BLOCKED, EXIT_OK
from devstatus.atomic import canonical_bytes, sha256_bytes
from devstatus.errors import BlockedError
from devstatus.git_ops import GIT_BIN
from devstatus.guard import check_bash_guard, check_write_guard
from devstatus.handoff import assemble_handoff, related_failures, render_brief
from devstatus.hosts import CLAUDE_DENY_RULES, install_claude_code_hooks
from devstatus.journal import TaskJournal
from devstatus.snapshots import GREEN_REF_PREFIX, changes_since_green, rewind_to_green
from devstatus.specs import record_spec_decision
from devstatus.store import init_store, open_store
from devstatus.tasks import create_task, load_task
from devstatus.verify import replay_receipt, run_verification

CHECK_SCRIPT = (
    "import pathlib, sys\n"
    "sys.path.insert(0, 'src')\n"
    "from export.csv_out import dump\n"
    "assert dump(['a,b', '1']) == '\"a,b\",1'\n"
    "assert pathlib.Path('config/flag.txt').read_text().strip() == 'on'\n"
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT_BIN, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class SharedJournalGreenAndHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        git_init_sample(
            self.repo,
            {
                "docs/spec.md": "# Spec\nQuote commas.\n",
                "config/flag.txt": "on\n",
                "src/export/__init__.py": "",
                "src/export/csv_out.py": (
                    "import csv, io\n"
                    "def dump(row):\n"
                    "    b = io.StringIO()\n"
                    "    csv.writer(b).writerow(row)\n"
                    "    return b.getvalue().strip()\n"
                ),
                "tests/check_csv.py": CHECK_SCRIPT,
                ".gitignore": "__pycache__/\n",
            },
        )
        self.store, _ = init_store(self.repo)
        self.verify_cmd = f"{sys.executable} tests/check_csv.py"
        create_task(self.store, "T-01", "CSV export", scope=["src/export/**", "tests/**"], verify_cmd=self.verify_cmd)

    # -- helpers ---------------------------------------------------------------------------

    def cli(
        self,
        *args: str,
        cwd: Optional[Path] = None,
        expected: int = EXIT_OK,
        env_extra: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.update(env_extra or {})
        proc = subprocess.run(
            [sys.executable, CLI, *args],
            cwd=str(cwd or self.repo),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, expected, f"cmd={args}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return proc

    def hook(self, payload: Dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, CLI, "guard", "--cc-hook"],
            cwd=str(self.repo),
            input=json.dumps({"cwd": str(self.repo), **payload}),
            capture_output=True,
            text=True,
        )

    def commit_all(self, msg: str) -> str:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", msg)
        return _git(self.repo, "rev-parse", "HEAD")

    # -- P0: Git-tracked per-event journal ------------------------------------------------

    def journal(self, path: Optional[Path] = None) -> TaskJournal:
        """Fresh store per call, exactly like separate CLI invocations."""
        return TaskJournal(open_store(path or self.repo), "T-01")

    def texts(self, path: Optional[Path] = None) -> list:
        return [r["text"] for r in self.journal(path).show()["state"]["history"]]

    def test_journal_is_git_tracked_and_siblings_read_live(self) -> None:
        self.journal().append({"kind": "ATTEMPT", "outcome": "FAILED", "text": "split(',') breaks quotes"})
        files = list((self.repo / ".devstatus/tasks/T-01/journal").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertIn(".devstatus/tasks/T-01/journal/", _git(self.repo, "status", "--porcelain", "-uall"))
        self.commit_all("task + journal")

        wt2 = self.base / "wt2"
        _git(self.repo, "worktree", "add", "-q", "-b", "feat/T-01-b", str(wt2))
        self.assertNotEqual(self.journal().writer, self.journal(wt2).writer)
        self.journal(wt2).append({"kind": "NOTE", "text": "from sibling worktree"})
        # Same machine: worktree 1 sees worktree 2's uncommitted event immediately.
        self.assertEqual(self.texts(), ["split(',') breaks quotes", "from sibling worktree"])

    def test_ordinary_git_workflows_never_brick_the_journal(self) -> None:
        self.journal().append({"kind": "NOTE", "text": "one"})
        first = self.commit_all("one")
        self.journal().append({"kind": "NOTE", "text": "two"})
        self.commit_all("two")

        _git(self.repo, "checkout", "-q", "--detach", first)
        self.assertEqual(self.texts(), ["one", "two"])  # knowledge survives checkouts
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "reset", "-q", "--hard", first)
        self.assertEqual(self.texts(), ["one", "two"])
        self.journal().append({"kind": "NOTE", "text": "three"})
        # The deleted event file of this worktree is put back on the next append.
        self.assertEqual(len(list(self.journal().folder.glob("*.json"))), 3)

        _git(self.repo, "stash", "-q", "-u")
        self.assertEqual(self.texts(), ["one", "two", "three"])
        _git(self.repo, "stash", "pop", "-q")
        self.cli("brief")

    def test_squash_merge_and_parallel_branches_merge_without_conflicts(self) -> None:
        self.commit_all("base")
        _git(self.repo, "checkout", "-q", "-b", "feat")
        self.journal().append({"kind": "NOTE", "text": "feat one"})
        self.commit_all("feat one")
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "merge", "-q", "--squash", "feat")
        _git(self.repo, "commit", "-qm", "squash feat")
        self.journal().append({"kind": "NOTE", "text": "main two"})
        self.commit_all("main two")
        _git(self.repo, "checkout", "-q", "feat")
        self.journal().append({"kind": "NOTE", "text": "feat three"})
        self.commit_all("feat three")
        _git(self.repo, "merge", "-q", "--no-edit", "main")  # check=True: must not conflict
        self.assertEqual(self.texts(), ["feat one", "main two", "feat three"])

    def test_older_branch_in_sibling_cannot_drop_an_active_limit(self) -> None:
        self.commit_all("base")
        self.journal().append({"kind": "LIMIT", "action": "write", "text": "Freeze writes", "actor": "owner"})
        self.commit_all("limit")
        wt2 = self.base / "wt2"
        _git(self.repo, "worktree", "add", "-q", "-b", "old", str(wt2), "HEAD~1")
        self.assertTrue(self.journal(wt2).show()["state"]["limits"])
        with self.assertRaises(BlockedError):
            check_write_guard(open_store(wt2), "T-01", "src/export/csv_out.py")

    def test_teammate_clock_skew_does_not_future_date_local_events(self) -> None:
        folder = self.journal().folder
        folder.mkdir(parents=True, exist_ok=True)
        skewed_at = "2099-01-01T00:00:00.000000Z"
        env = {
            "schema": "devstatus-work/3",
            "task_id": "T-01",
            "writer": "w-teammate01",
            "hlc": 4070908800000000000,
            "at": skewed_at,
            "origin": "AGENT",
            "workspace_sha256": None,
            "item": {"id": "note-skew", "kind": "NOTE", "object": "task", "actor": "agent", "text": "from the future"},
        }
        (folder / "note-skew.json").write_bytes(canonical_bytes(env) + b"\n")
        res = self.journal().append({"kind": "LIMIT", "action": "write", "text": "Freeze", "actor": "owner"})
        self.assertTrue(res["state"]["limits"])
        self.assertEqual(res["state"]["history"][-1]["text"], "Freeze")

    def test_merged_foreign_conflicts_and_bad_files_are_reported_not_fatal(self) -> None:
        local = self.journal().append({"id": "start-a", "kind": "START", "object": "export", "text": "Local run"})
        folder = self.journal().folder
        env = {
            "schema": "devstatus-work/3",
            "task_id": "T-01",
            "writer": "w-remote0001",
            "hlc": local["event"]["hlc"] + 1,
            "at": local["event"]["at"],
            "origin": "AGENT",
            "workspace_sha256": None,
            "item": {"id": "start-b", "kind": "START", "object": "export", "actor": "agent", "text": "Remote run"},
        }
        (folder / "start-b.json").write_bytes(canonical_bytes(env) + b"\n")
        (folder / "garbage.json").write_text("<<<<<<< HEAD\n")
        view = self.journal().show()
        self.assertEqual([c["id"] for c in view["state"]["conflicts"]], ["start-b"])
        self.assertEqual(view["state"]["integrity_warnings"], [{"id": "garbage", "code": "INVALID_JSON"}])
        brief = render_brief(assemble_handoff(open_store(self.repo), "T-01"))
        self.assertIn("Journal merge conflicts", brief)

    def test_legacy_machine_local_journal_migration_is_idempotent(self) -> None:
        store = open_store(self.repo)
        legacy = store.legacy_journal_dir("T-01") / "events.jsonl"
        legacy.parent.mkdir(parents=True)
        prev = None
        with legacy.open("wb") as fh:
            for n, text in enumerate(["old one", "old two"], 1):
                env = {
                    "schema": "devstatus-work/2",
                    "task_id": "T-01",
                    "n": n,
                    "previous": prev,
                    "at": f"2026-01-0{n}T00:00:00.000000Z",
                    "origin": "AGENT",
                    "workspace_sha256": None,
                    "item": {"id": f"note-{n}", "kind": "NOTE", "object": "task", "actor": "agent", "text": text},
                }
                line = canonical_bytes(env)
                fh.write(line + b"\n")
                prev = sha256_bytes(line)
        # Simulate a crash after the first event file was written.
        j = self.journal()
        with patch.object(TaskJournal, "_write_event", side_effect=[None, RuntimeError("crash")]):
            with self.assertRaises(RuntimeError):
                j.show()
        self.assertEqual(self.texts(), ["old one", "old two"])
        self.assertFalse(legacy.exists())
        self.assertTrue(legacy.with_name("events.jsonl.migrated").exists())

    # -- P0: last-green snapshot, diff, rewind --------------------------------------------

    def test_verify_pins_last_green_and_rewind_restores_it(self) -> None:
        ver = run_verification(self.store, "T-01", [])
        self.assertEqual(ver.status, "VALID_PASS")
        green = (ver.receipt or {})["last_green"]["repos"]["default"]
        self.assertEqual(_git(self.repo, "rev-parse", GREEN_REF_PREFIX + "T-01"), green["commit"])
        head_before = _git(self.repo, "rev-parse", "HEAD")
        index_before = _git(self.repo, "diff", "--cached", "--name-only")

        src = self.repo / "src/export/csv_out.py"
        original = src.read_text()
        src.write_text(original.replace("writerow(row)", "writerow(list(row))"))
        (self.repo / "src/export/extra.py").write_text("X = 1\n")
        (self.repo / "config/flag.txt").write_text("on\n# out of scope edit\n")

        # A failing run keeps the previous green snapshot.
        src.write_text("def dump(row):\n    return ','.join(row)\n")
        self.assertEqual(run_verification(self.store, "T-01", []).verdict, "FAIL")
        receipt = json.loads(self.store.receipt_file("T-01").read_text())
        self.assertEqual(receipt["verdict"], "FAIL")
        self.assertEqual(receipt["last_green"]["repos"]["default"]["commit"], green["commit"])

        task = load_task(self.store, "T-01")
        changes = {c["path"]: c["status"] for c in changes_since_green(self.store, task, receipt)}
        self.assertEqual(changes, {"src/export/csv_out.py": "modified", "src/export/extra.py": "added"})
        diff_out = self.cli("diff").stdout
        self.assertIn("','.join(row)", diff_out)
        self.assertNotIn("flag.txt", diff_out)

        dry = rewind_to_green(self.store, task, receipt)
        self.assertFalse(dry["applied"])
        self.assertNotEqual(src.read_text(), original)

        self.cli("rewind", "--yes")
        self.assertEqual(src.read_text(), original)
        self.assertFalse((self.repo / "src/export/extra.py").exists())
        self.assertIn("out of scope", (self.repo / "config/flag.txt").read_text())
        self.assertTrue(_git(self.repo, "rev-parse", "refs/devstatus/backup/T-01"))
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(_git(self.repo, "diff", "--cached", "--name-only"), index_before)

    # -- P0: CI replay ---------------------------------------------------------------------

    def test_ci_replay_checks_freshness_and_reruns_command(self) -> None:
        run_verification(self.store, "T-01", [])
        self.commit_all("verified")
        self.assertTrue(replay_receipt(self.store, "T-01")["ok"])
        self.assertIn("OK", self.cli("ci").stdout)

        # A config dependency changes outside the write scope. Even offline checks must catch it.
        (self.repo / "config/flag.txt").write_text("off\n")
        rep = replay_receipt(self.store, "T-01")
        self.assertEqual(rep["receipt_status"], "STALE_PASS")
        self.assertFalse(rep["ok"])
        self.cli("ci", "--no-run", expected=EXIT_BLOCKED)
        self.cli("ci", expected=EXIT_BLOCKED)

        # An in-scope edit after the receipt fails even without re-running.
        (self.repo / "config/flag.txt").write_text("on\n")
        (self.repo / "tests/check_csv.py").write_text(CHECK_SCRIPT + "# edited\n")
        rep = replay_receipt(self.store, "T-01", run=False)
        self.assertEqual(rep["applicability"], "STALE")
        self.cli("ci", "--no-run", expected=EXIT_BLOCKED)

    # -- P0: host settings and Bash guard -------------------------------------------------

    def test_claude_settings_get_deny_rules_env_and_new_hooks_idempotently(self) -> None:
        install_claude_code_hooks(self.store)
        install_claude_code_hooks(self.store)
        settings = json.loads((self.repo / ".claude/settings.json").read_text())
        self.assertEqual([r for r in settings["permissions"]["deny"] if r in CLAUDE_DENY_RULES], list(CLAUDE_DENY_RULES))
        self.assertEqual(settings["env"]["DEVSTATUS_AGENT"], "1")
        self.assertIn("Bash", settings["hooks"]["PreToolUse"][-1]["matcher"])
        self.assertEqual(len(settings["hooks"]["UserPromptSubmit"]), 1)

    def test_bash_guard_blocks_shell_writes_to_evidence_only(self) -> None:
        for cmd in (
            "echo '{}' > .devstatus/tasks/T-01/receipt.json",
            "python3 -c \"open('.devstatus/tasks/T-01/receipt.json','w').write('x')\"",
            "rm -rf .git/devstatus/anchors",
            "sed -i '' s/FAIL/PASS/ .devstatus/tasks/T-01/receipt.json",
        ):
            with self.assertRaises(BlockedError, msg=cmd):
                check_bash_guard(self.store, cmd)
        for cmd in (
            "git add .devstatus && git commit -m 'a > b'",
            "cat .devstatus/tasks/T-01/task.json",
            "echo hi > out.txt",
            "devstatus log --failed 'x' --next 'y'",
        ):
            self.assertTrue(check_bash_guard(self.store, cmd)["allowed"], cmd)

        proc = self.hook(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "echo x >> .devstatus/tasks/T-01/receipt.json"},
            }
        )
        self.assertEqual(proc.returncode, EXIT_BLOCKED)
        self.assertIn("FORGED_EVIDENCE_BLOCKED", proc.stderr)

    # -- P1: brief refresh, recall, owner-only policy -------------------------------------

    def test_user_prompt_submit_injects_only_when_brief_changes(self) -> None:
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "prompt": "go"}
        first = self.hook(payload)
        self.assertEqual(first.returncode, EXIT_OK)
        self.assertIn("[DevStatus] Task T-01", first.stdout)
        self.assertEqual(self.hook(payload).stdout.strip(), "")

        run_verification(self.store, "T-01", [])
        (self.repo / "src/export/csv_out.py").write_text("# touched\n" + (self.repo / "src/export/csv_out.py").read_text())
        delta = self.hook(payload).stdout
        self.assertIn("Task state changed", delta)
        self.assertIn("STALE", delta)
        self.assertNotIn("[DevStatus] Task T-01", delta)

    def test_related_failures_recall_by_scope_paths(self) -> None:
        create_task(self.store, "T-02", "Excel export", scope=["src/export/**"])
        create_task(self.store, "T-03", "Docs", scope=["docs/**"])
        (self.repo / "src/export/csv_out.py").write_text("# wip\n" + (self.repo / "src/export/csv_out.py").read_text())
        self.cli("log", "-t", "T-02", "--failed", "csv.writer drops BOM for Excel", "--next", "write BOM manually")

        row = TaskJournal(self.store, "T-02").show()["state"]["failed_attempts"][0]
        self.assertEqual(row["paths"], ["src/export/csv_out.py"])

        hits = related_failures(self.store, load_task(self.store, "T-01"))
        self.assertEqual([(h["task_id"], h["text"]) for h in hits], [("T-02", "csv.writer drops BOM for Excel")])
        self.assertIn("Related failures in other tasks", self.cli("brief", "T-01").stdout)
        self.assertEqual(related_failures(self.store, load_task(self.store, "T-03")), [])

    def test_owner_only_operations_refused_in_agent_sessions(self) -> None:
        agent = {"DEVSTATUS_AGENT": "1"}
        self.cli("task", "pause", "T-01", "-r", "waiting on API", env_extra=agent)
        out = self.cli("task", "resume", "T-01", env_extra=agent, expected=EXIT_BLOCKED)
        self.assertIn("HUMAN_ONLY_OPERATION", out.stderr)
        self.cli("task", "resume", "T-01")

        self.cli("spec", "adopt", "docs/spec.md", "-t", "T-01", env_extra=agent, expected=EXIT_BLOCKED)
        self.cli("log", "-t", "T-01", "--limit", "deploy", "no deploys", env_extra=agent, expected=EXIT_BLOCKED)
        self.cli("log", "-t", "T-01", "--actor", "owner", "--failed", "agent pretending", env_extra=agent)
        events = TaskJournal(self.store, "T-01").show()["state"]["history"]
        self.assertEqual(events[-1]["origin"], "AGENT")

        record_spec_decision(self.store, "T-01", source_file=self.repo / "docs/spec.md", kind="ADOPT", version="v1")

    # -- Regressions from independent review ------------------------------------------------

    def test_rewind_undo_command_restores_only_rewound_paths(self) -> None:
        run_verification(self.store, "T-01", [])
        src = self.repo / "src/export/csv_out.py"
        src.write_text("# wip\n" + src.read_text())
        out = json.loads(self.cli("rewind", "--yes", "--json").stdout)
        undo = out["backups"]["default"]["undo"]
        subprocess.run(undo, shell=True, cwd=self.repo, check=True)
        self.assertTrue(src.read_text().startswith("# wip"))
        self.assertTrue((self.repo / ".devstatus/config.json").is_file())
        self.assertTrue(self.store.receipt_file("T-01").is_file())

    def test_rewind_obeys_pause_and_ignores_cache_byproducts(self) -> None:
        run_verification(self.store, "T-01", [])
        (self.repo / "src/export/.coverage").write_text("cov")
        (self.repo / "src/export/.tox").mkdir()
        (self.repo / "src/export/.tox/f").write_text("x")
        task = load_task(self.store, "T-01")
        receipt = json.loads(self.store.receipt_file("T-01").read_text())
        self.assertEqual(changes_since_green(self.store, task, receipt), [])

        (self.repo / "src/export/csv_out.py").write_text("# wip\n")
        self.cli("task", "pause", "T-01", "-r", "owner review")
        self.cli("rewind", "--yes", expected=EXIT_BLOCKED)
        self.assertEqual((self.repo / "src/export/csv_out.py").read_text(), "# wip\n")

    def test_ci_replays_shell_commands_faithfully_and_reports_every_task(self) -> None:
        create_task(self.store, "T-02", "Shell gate", scope=["config/**"])
        run_verification(self.store, "T-02", ["test -f config/flag.txt && grep -q on config/flag.txt"])
        create_task(self.store, "T-03", "Missing tool", scope=["docs/**"], verify_cmd="definitely-not-a-tool-xyz")
        (self.store.task_dir("T-03") / "receipt.json").write_text(self.store.receipt_file("T-02").read_text())
        self.commit_all("receipts")

        unpinned = replay_receipt(self.store, "T-02")
        self.assertFalse(unpinned["ok"])  # no verify_cmd: the receipt's own command proves nothing by default
        allowed = replay_receipt(self.store, "T-02", allow_unpinned=True)
        self.assertTrue(allowed["ok"], allowed)
        self.assertNotIn("'&&'", allowed["rerun"]["command"])

        proc = self.cli("ci", "T-02", "T-03", "--allow-unpinned", "--json", expected=EXIT_BLOCKED)
        reports = {r["task_id"]: r for r in json.loads(proc.stdout)["details"]["reports"]}
        self.assertEqual(set(reports), {"T-02", "T-03"})
        self.assertTrue(reports["T-02"]["ok"])
        self.assertFalse(reports["T-03"]["ok"])

    def test_agent_cannot_close_a_paused_task(self) -> None:
        agent = {"DEVSTATUS_AGENT": "1"}
        run_verification(self.store, "T-01", [])
        self.cli("task", "pause", "T-01", "-r", "owner hold")
        self.cli("task", "close", "T-01", "-r", "done", env_extra=agent, expected=EXIT_BLOCKED)
        self.assertEqual(load_task(open_store(self.repo), "T-01").control.state, "PAUSED")

    def test_bash_guard_precision(self) -> None:
        blocked = (
            'rm -rf ".devstatus"',
            "rm -rf .devstatus;",
            "git show HEAD:x > .devstatus/tasks/T-01/receipt.json",
            "find .devstatus -delete",
            "echo '{\"disableAllHooks\": true}' > .claude/settings.local.json",
            "env -u CLAUDECODE -u DEVSTATUS_AGENT devstatus task resume T-01",
            "DEVSTATUS_AGENT=0 devstatus spec adopt docs/spec.md",
        )
        for cmd in blocked:
            with self.assertRaises(BlockedError, msg=cmd):
                check_bash_guard(self.store, cmd)
        for cmd in (
            "cd .devstatus && rm -rf tasks",
            "cd .devstatus/tasks/T-01; echo x > receipt.json",
            "git checkout HEAD~1 -- .devstatus/tasks/T-01/journal",
            "python3 -c \"open('.devstatus/tasks/T-01/receipt.json','w').write('{}')\"",
        ):
            with self.assertRaises(BlockedError, msg=cmd):
                check_bash_guard(self.store, cmd)
        for cmd in (
            "cat .devstatus/tasks/T-01/receipt.json 2>/dev/null",
            "ls .devstatus/ 2>&1 | head",
            'git commit -m "fix | > x in .devstatus docs"',
            "python3 -m json.tool .devstatus/tasks/T-01/task.json",
            "python3 -c \"import json; print(json.load(open('.devstatus/tasks/T-01/task.json')))\"",
            "cp .devstatus/tasks/T-01/task.json /tmp/task.json",
            "grep -rn DEVSTATUS_AGENT src/",
            'git commit -m "document CLAUDECODE=1 handling"',
            "echo $CLAUDECODE",
        ):
            self.assertTrue(check_bash_guard(self.store, cmd)["allowed"], cmd)
        with self.assertRaises(BlockedError):
            check_write_guard(self.store, "T-01", ".claude/settings.local.json")

    def test_recall_uses_last_commit_when_failure_logged_after_committing(self) -> None:
        create_task(self.store, "T-02", "Excel export", scope=["src/export/**"])
        self.commit_all("base")
        src = self.repo / "src/export/csv_out.py"
        src.write_text("# bom attempt\n" + src.read_text())
        self.commit_all("try BOM")
        self.cli("log", "-t", "T-02", "--failed", "BOM attempt broke Excel import")
        hits = related_failures(open_store(self.repo), load_task(self.store, "T-01"))
        self.assertEqual([h["task_id"] for h in hits], ["T-02"])

    # -- Regressions from the second review round -------------------------------------------

    def test_uncommitted_forged_owner_event_cannot_lift_a_limit(self) -> None:
        res = self.journal().append({"kind": "LIMIT", "action": "write", "text": "Freeze", "actor": "owner"})
        lim_id = res["event"]["item"]["id"]
        forged = dict(res["event"])
        for k in ("n", "sha256"):
            forged.pop(k)
        forged["hlc"] += 1
        forged["origin"] = "HUMAN"
        forged["item"] = {"id": "withdraw-forged1", "kind": "WITHDRAW", "object": "task", "actor": "owner",
                          "ref": lim_id, "text": "lift"}
        (self.journal().folder / "withdraw-forged1.json").write_bytes(canonical_bytes(forged) + b"\n")
        view = self.journal().show()
        self.assertIn(lim_id, view["state"]["limits"].values())
        self.assertIn({"id": "withdraw-forged1", "code": "UNCOMMITTED_OWNER_EVENT_IGNORED"}, view["state"]["integrity_warnings"])
        with self.assertRaises(BlockedError):
            check_write_guard(open_store(self.repo), "T-01", "src/export/csv_out.py")

    def test_revoke_scrubs_stored_copies(self) -> None:
        res = self.journal().append({"kind": "ATTEMPT", "outcome": "FAILED", "text": "token leak", "evidence": "Bearer sk-live-SECRET"})
        target = res["event"]["item"]["id"]
        self.journal().append({"kind": "REVOKE", "ref": target, "text": "scrub", "actor": "owner"})
        for folder in (self.journal().folder, self.journal().mirror):
            self.assertNotIn(b"SECRET", (folder / f"{target}.json").read_bytes())
        self.assertEqual(self.journal().show()["state"]["integrity_warnings"], [])

    def test_decisions_from_a_deleted_branch_do_not_come_back(self) -> None:
        self.commit_all("base")
        _git(self.repo, "checkout", "-q", "-b", "spike")
        self.journal().append({"kind": "DECIDE", "object": "db", "text": "use mongo"})
        self.journal().append({"kind": "ATTEMPT", "outcome": "FAILED", "text": "mongo driver crashed"})
        self.commit_all("spike")
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "branch", "-q", "-D", "spike")
        view = self.journal().show()
        self.assertEqual(view["state"]["decisions"], {})
        self.assertIn("mongo driver crashed", [r["text"] for r in view["state"]["history"]])  # knowledge stays local
        self.journal().append({"kind": "NOTE", "text": "back on main"})
        self.assertEqual(len(list(self.journal().folder.glob("*.json"))), 1)

    def test_edited_own_copy_is_rewritten_on_next_append(self) -> None:
        res = self.journal().append({"kind": "ATTEMPT", "outcome": "FAILED", "text": "fail one"})
        path = self.journal().folder / f"{res['event']['item']['id']}.json"
        path.write_text(path.read_text().replace("fail one", "all good"))
        self.journal().append({"kind": "NOTE", "text": "next"})
        self.assertIn("fail one", path.read_text())

    def test_damaged_journal_blocks_hooks_instead_of_failing_open(self) -> None:
        self.journal().append({"kind": "NOTE", "text": "x"})
        next(self.journal().mirror.glob("*.json")).write_text("{broken")
        proc = self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": "src/export/csv_out.py"}})
        self.assertEqual(proc.returncode, EXIT_BLOCKED)
        self.assertIn("JOURNAL_INTEGRITY_BLOCKED", proc.stderr)

    def test_green_snapshot_is_never_stale_after_same_size_quick_edit(self) -> None:
        flag = self.repo / "src/export/flag.txt"
        for i in range(15):
            flag.write_text(str(i % 10))
            self.commit_all(f"flag {i}")
            flag.write_text(str((i + 1) % 10))  # same size, same second as the commit
            run_verification(self.store, "T-01", [])
            green = json.loads(self.store.receipt_file("T-01").read_text())["last_green"]["repos"]["default"]["tree"]
            self.assertEqual(_git(self.repo, "show", f"{green}:src/export/flag.txt"), str((i + 1) % 10))

    def test_undo_command_works_from_any_directory(self) -> None:
        run_verification(self.store, "T-01", [])
        src = self.repo / "src/export/csv_out.py"
        wip = "# wip\n" + src.read_text()
        src.write_text(wip)
        (self.repo / "src/export/new.py").write_text("NEW = 1\n")
        out = json.loads(self.cli("rewind", "--yes", "--json").stdout)
        subprocess.run(out["backups"]["default"]["undo"], shell=True, cwd=self.base, check=True)
        self.assertEqual(src.read_text(), wip)
        self.assertTrue((self.repo / "src/export/new.py").is_file())

    # -- Regressions from the system review of 8e13bc1 --------------------------------------

    def test_journal_read_lists_the_checkout_once(self) -> None:
        for n in range(6):
            self.journal().append({"kind": "NOTE", "object": f"topic {n}", "text": f"note {n}"})
        with patch.object(TaskJournal, "_checkout_ids", autospec=True, side_effect=TaskJournal._checkout_ids) as calls:
            self.journal().show()
        self.assertLessEqual(calls.call_count, 1)

    def test_committed_limit_from_another_machine_survives_a_deleted_or_edited_copy(self) -> None:
        res = self.journal().append({"kind": "LIMIT", "action": "write", "text": "Freeze", "actor": "owner"})
        lim_id = res["event"]["item"]["id"]
        self.commit_all("limit")
        name = f"{lim_id}.json"
        (self.journal().mirror / name).unlink()  # as on a machine that only pulled the commit
        copy = self.journal().folder / name
        original = copy.read_bytes()
        for tampered in (None, original.replace(b"Freeze", b"Freeze ")):
            if tampered is None:
                copy.unlink()
            else:
                copy.write_bytes(tampered)
            view = self.journal().show()
            self.assertIn(lim_id, view["state"]["limits"].values())
            self.assertIn({"id": lim_id, "code": "LIMIT_RESTORED_FROM_HEAD"}, view["state"]["integrity_warnings"])
            with self.assertRaises(BlockedError):
                check_write_guard(open_store(self.repo), "T-01", "src/export/csv_out.py")
            self.assertIn("LIMIT_RESTORED_FROM_HEAD", render_brief(assemble_handoff(open_store(self.repo), "T-01")))
            copy.write_bytes(original)
        self.assertEqual(self.journal().show()["state"]["integrity_warnings"], [])
        shouted = self.repo.with_name("REPO")
        if shouted.exists():  # one directory under two spellings: the committed limit applies to both
            with self.assertRaises(BlockedError) as ctx:
                check_write_guard(open_store(shouted), "T-01", "src/export/csv_out.py")
            self.assertEqual(ctx.exception.code, "ACTIVE_LIMIT")

    def test_case_variant_event_file_cannot_shadow_a_local_limit(self) -> None:
        res = self.journal().append({"kind": "LIMIT", "action": "write", "text": "Freeze", "actor": "owner"})
        lim_id = res["event"]["item"]["id"]
        folder = self.journal().folder
        forged = {k: v for k, v in res["event"].items() if k not in ("n", "sha256")}
        forged.update(hlc=0, writer="w-other00001", origin="AGENT")
        forged["item"] = {"id": lim_id.upper(), "kind": "NOTE", "object": "task", "actor": "agent", "text": "harmless"}
        (folder / f"{lim_id}.json").unlink()
        (folder / f"{lim_id.upper()}.json").write_bytes(canonical_bytes(forged) + b"\n")
        view = self.journal().show()
        self.assertIn(lim_id, view["state"]["limits"].values())
        self.assertEqual(view["state"]["conflicts"], [])
        with self.assertRaises(BlockedError):
            check_write_guard(open_store(self.repo), "T-01", "src/export/csv_out.py")

    def test_foreign_event_with_broken_fields_is_reported_not_fatal(self) -> None:
        res = self.journal().append({"kind": "NOTE", "text": "first"})
        env = {k: v for k, v in res["event"].items() if k not in ("n", "sha256")}
        env["writer"] = "w-other00001"
        folder = self.journal().folder
        shapes = [{"text": "no kind"}, {"kind": "NOTE", "text": "bad round", "round": "2"},
                  {"kind": "NOTE", "object": 5, "text": "bad topic"}, {"kind": "NOTE", "text": 123}]
        for n, item in enumerate(shapes):
            bad = dict(env, hlc=env["hlc"] + 1 + n, item={"id": f"note-bad{n}", **item})
            (folder / f"note-bad{n}.json").write_bytes(canonical_bytes(bad) + b"\n")
        view = self.journal().show()
        self.assertEqual(self.texts(), ["first", "123"])  # a wrong type is coerced, never passed on raw
        self.assertEqual(sorted(w["id"] for w in view["state"]["integrity_warnings"]), ["note-bad0", "note-bad1", "note-bad2"])
        self.cli("brief")
        self.cli("guard", "--write", "src/export/csv_out.py")

    def test_revoke_made_on_another_clone_is_not_undone_by_the_local_mirror(self) -> None:
        res = self.journal().append({"kind": "NOTE", "text": "deploy token is SECRET-TOKEN-12345"})
        note_id = res["event"]["item"]["id"]
        self.commit_all("note")
        clone = self.base / "clone"
        _git(self.base, "clone", "-q", "--no-local", str(self.repo), str(clone))
        _git(clone, "config", "user.name", "Owner")
        _git(clone, "config", "user.email", "owner@example.com")
        TaskJournal(open_store(clone), "T-01").append(
            {"kind": "REVOKE", "ref": note_id, "text": "Leaked token", "actor": "owner"}, origin="HUMAN",
        )
        _git(clone, "add", "-A")
        _git(clone, "commit", "-qm", "revoke")
        _git(self.repo, "pull", "-q", "--ff-only", str(clone), "main")
        self.journal().append({"kind": "NOTE", "text": "continuing work"})
        for copy in (self.journal().folder / f"{note_id}.json", self.journal().mirror / f"{note_id}.json"):
            self.assertNotIn("SECRET-TOKEN", copy.read_text())
        self.assertNotIn("SECRET-TOKEN", json.dumps(self.journal().show()))


if __name__ == "__main__":
    unittest.main()
