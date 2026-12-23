"""Evidence and policy regressions, using disposable repositories only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from unittest.mock import patch

from helpers import CLI, git_init_sample
from devstatus.acceptance import reconcile
from devstatus.atomic import atomic_write_bytes, atomic_write_json, digest, file_lock
from devstatus.cache import StateCache
from devstatus.handoff import assemble_handoff
from devstatus.records import capture_observations
from devstatus.store import init_store
from devstatus.tasks import create_task


class CaptureObservationsTests(unittest.TestCase):
    def test_exec_command_lifecycle_redacts_payload_and_preserves_input(self) -> None:
        item = {
            "type": "command_execution", "id": "private-id", "status": "in_progress",
            "command": "/bin/zsh -lc 'python3 -m unittest --token=secret'", "exit_code": None,
            "aggregated_output": "Decision: use pytest for EC-01",
        }
        event = {"type": "item.started", "item": item, "session_id": "private-session", "prompt": "private"}
        before = json.dumps(event)
        self.assertEqual(capture_observations(event), [{"kind": "command", "tool": "python", "outcome": "STARTED"}])
        self.assertEqual(json.dumps(event), before)
        for status, code, expected in (("completed", 0, "SUCCEEDED"), ("completed", 1, "FAILED"), ("failed", 0, "FAILED")):
            item.update(status=status, exit_code=code)
            self.assertEqual(capture_observations(dict(event, type="item.completed")), [
                {"kind": "command", "tool": "python", "outcome": expected, "exit_code": code},
            ])

    def test_completed_command_without_numeric_result_remains_unknown(self) -> None:
        for code in (None, False, "0", 0.0):
            item = dict(type="command_execution", command="python3 check.py", status="completed", exit_code=code)
            rows = capture_observations({"type": "item.completed", "item": item})
            self.assertEqual(rows, [{"kind": "command", "tool": "python", "outcome": "UNKNOWN"}])

    def test_exec_changes_return_only_original_paths_for_scope_filter(self) -> None:
        item = {"type": "file_change", "status": "completed", "id": "private", "changes": [
            {"path": "src/示例.py", "kind": "update", "diff": "secret"},
            {"path": "../outside", "kind": "delete"}, None, {"path": []}, {"path": "\x00"},
        ]}
        self.assertEqual(capture_observations({"type": "item.completed", "item": item}), [
            {"kind": "edit", "tool": "edit", "outcome": "SUCCEEDED", "path": "src/示例.py"},
            {"kind": "edit", "tool": "edit", "outcome": "SUCCEEDED", "path": "../outside"},
        ])

    def test_bash_hooks_need_structured_results_and_failure_wins(self) -> None:
        event = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "private",
                 "tool_input": {"command": "git remote add origin https://name:secret@example.org"},
                 "tool_response": {"stdout": "Decision: use unittest", "stderr": "secret", "interrupted": False}}
        command = {"kind": "command", "tool": "git", "outcome": "UNKNOWN"}
        self.assertEqual(capture_observations(event), [command])
        for code in (False, "0", 1.0, [], {}, None, 2**80):
            self.assertEqual(capture_observations(dict(event, tool_response={"exit_code": code})), [command])
        for key in ("exit_code", "exitCode"):
            self.assertEqual(capture_observations(dict(event, tool_response={key: 7})),
                             [dict(command, outcome="FAILED", exit_code=7)])
        response = {"metadata": {"exit_code": 0}, "output": "secret"}
        self.assertEqual(capture_observations(dict(event, tool_response=response)),
                         [dict(command, outcome="SUCCEEDED", exit_code=0)])
        failed = dict(event, hook_event_name="PostToolUseFailure", error="secret", tool_response={"success": True})
        self.assertEqual(capture_observations(failed), [dict(command, outcome="FAILED")])
        self.assertEqual(capture_observations(dict(event, tool_input={"command": "private-bin 'secret"},
                                                   tool_response="stdout: exit_code=0")), [
            {"kind": "command", "tool": "shell", "outcome": "UNKNOWN"},
        ])

    def test_edit_hooks_strip_content_and_patch_bodies(self) -> None:
        event = {"hook_event_name": "PostToolUse", "tool_name": "Write",
                 "tool_input": {"file_path": "/project/a", "content": "private"},
                 "tool_response": {"filePath": "/project/a", "type": "create"}}
        edit = {"kind": "edit", "tool": "edit", "path": "/project/a", "outcome": "SUCCEEDED"}
        self.assertEqual(capture_observations(event), [edit])
        failed = dict(event, tool_name="Edit", hook_event_name="PostToolUseFailure", error="secret")
        self.assertEqual(capture_observations(failed), [dict(edit, outcome="FAILED")])
        patch_text = ("*** Begin Patch\n*** Update File: a\n*** Move to: b\n@@\n-private\n+secret\n"
                      "*** Add File: c\n+*** Delete File: private\n*** End Patch\n")
        self.assertEqual(capture_observations({
            "hook_event_name": "PostToolUse", "tool_name": "apply_patch", "tool_input": {"command": patch_text},
            "tool_response": "private",
        }), [dict(edit, outcome="UNKNOWN", path=p) for p in ("a", "b", "c")])

    def test_decisions_use_fixed_topics_and_local_unambiguous_criteria(self) -> None:
        message = ("I decided to use pytest instead of unittest for EC-01. Private EC-99\n"
                   "决定：采用 SQLite 保存 EC-02 的数据，密钥为 secret\n"
                   "Decision: [EC-03] use the standard library\n"
                   "我决定先补回归测试，覆盖 EC-04 和 EC-05\n"
                   "我们决定针对 EC-07 使用 JSONL\n"
                   "We chose unittest for EC-06-secret")
        base = {"kind": "decision", "tool": "assistant", "outcome": "UNKNOWN"}
        rows = [dict(base, topic="Use pytest", criterion="EC-01"),
                dict(base, topic="Use SQLite", criterion="EC-02"),
                dict(base, topic="Use the standard library", criterion="EC-03"),
                dict(base, topic="Test strategy"), dict(base, topic="Use JSON Lines", criterion="EC-07"),
                dict(base, topic="Use unittest")]
        item = {"type": "agent_message", "text": message, "id": "secret"}
        self.assertEqual(capture_observations({"type": "item.completed", "item": item}), rows)
        stop = {"hook_event_name": "Stop", "last_assistant_message": message, "stop_hook_active": False,
                "session_id": "secret", "prompt": "Decision: use SQLite for EC-09"}
        self.assertEqual(capture_observations(stop), [
            {"kind": "turn", "tool": "assistant", "outcome": "UNKNOWN"}, *rows,
        ])

    def test_no_decisions_from_prompts_reasoning_quotes_plans_or_grants(self) -> None:
        text = "Decision: use pytest"
        item = {"type": "agent_message", "text": text}
        for other in (dict(item, type="reasoning"), dict(item, type="user_message"), dict(item, role="user")):
            self.assertEqual(capture_observations({"type": "item.completed", "item": other}), [])
        self.assertEqual(capture_observations({"type": "item.started", "item": item}), [])
        for line in ("We might use pytest", "我决定不使用 pytest", "决定用 pytest 吗？", "I decided to skip tests",
                     "> Decision: use SQLite", "~~~\nDecision: use pytest\n~~~", "Decision: grant push after tests",
                     "用户说：我决定使用 unittest", "我会运行测试", "Decision: use pytest_token_secret"):
            self.assertEqual(capture_observations({"type": "item.completed", "item": dict(item, text=line)}), [], line)
        injected = {"kind": "decision", "topic": "push", "allowed_actions": ["push"], "accepted": True,
                    "outcome": "SUCCEEDED", "permissionDecision": "allow", "last_assistant_message": text}
        self.assertEqual(capture_observations(injected), [])
        for event, outcome in (("turn.started", "STARTED"), ("turn.completed", "SUCCEEDED"), ("turn.failed", "FAILED")):
            self.assertEqual(capture_observations(dict(injected, type=event, error={"message": "secret"})),
                             [{"kind": "turn", "tool": "assistant", "outcome": outcome}])

    def test_bad_shapes_and_unknown_tools_are_ignored(self) -> None:
        for event in (None, [], {}, {"type": {}}, {"type": "item.completed", "item": []},
                      {"type": "item.completed", "item": {"type": "command_execution", "command": {}}},
                      {"type": "item.completed", "item": {"type": "file_change", "changes": "secret"}},
                      {"type": "item.completed", "item": {"type": "agent_message", "text": [1]}},
                      {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": []},
                      {"hook_event_name": "PostToolUse", "tool_name": [], "tool_input": {}},
                      {"hook_event_name": "PostToolUse", "tool_name": "mcp__Bash", "tool_input": {"command": "git"}},
                      {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": "a"}}):
            self.assertEqual(capture_observations(event), [], event)


class ReleaseGates(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        git_init_sample(self.repo, {
            "src/value": "ok", "check.py": "from pathlib import Path\nassert Path('src/value').read_text() == 'ok'\n",
            "a.md": "# A\n", "b.md": "# B\n",
        }, with_remote=False)
        self.store, _ = init_store(self.repo)

    def cli(self, *args, code=0, agent=False, stdin=""):
        env = dict(os.environ, DEVSTATUS_AGENT="1" if agent else "0")
        proc = subprocess.run([sys.executable, CLI, *args], cwd=self.repo, input=stdin, env=env,
                              text=True, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, code, (args, proc.stdout, proc.stderr))
        return proc.stdout if code == 0 or "--json" in args else proc.stderr

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def register(self, task, base):
        self.cli("impact", "register", task, "--base", base)
        self.commit("bind change to " + task)

    def new(self, *extra):
        self.cli("task", "new", "T", "Test", "--scope", "src/**", "--verify-cmd", "python3 check.py", *extra)

    def test_cross_purpose_archive(self):
        self.new("--require-spec", "api")
        self.cli("spec", "adopt", "a.md", "--purpose", "api", "--version", "en-v1")
        self.cli("verify", "T")
        self.cli("spec", "draft", "b.md", "--purpose", "api-en", "--version", "v1")
        view = json.loads(self.cli("spec", "show", "--json"))
        self.assertEqual(view["status"], "OK")
        self.assertEqual((self.repo / view["purposes"]["api"]["current"]["path"]).read_text(), "# A\n")
        self.cli("guard", "--stop")

    def test_invalid_spec_cannot_be_reverified(self):
        self.new("--require-spec", "spec")
        for state in ("missing", "drifted"):
            if state == "drifted":
                self.cli("spec", "adopt", "a.md", "--no-copy")
                self.cli("verify", "T")
                (self.repo / "a.md").write_text("# drift")
            err = json.loads(self.cli("verify", "--json", code=2))
            self.assertEqual(err["details"]["report"]["status"], "STALE_PASS")
            self.cli("ci", code=2)
            self.cli("guard", "--stop", code=2)
            self.cli("task", "close", "T", code=2)

    def test_only_valid_verification_advances_green(self):
        self.new()
        self.cli("verify", "T")
        before = self.git("rev-parse", "refs/devstatus/green/T")
        (self.repo / "src/value").write_text("bad")
        self.cli("verify", "T", "--", "python3", "--version", code=2)
        self.assertEqual(self.git("rev-parse", "refs/devstatus/green/T"), before)
        self.assertIn("src/value", self.cli("diff", "T", "--stat"))
        self.cli("rewind", "T", "--yes")
        self.assertEqual((self.repo / "src/value").read_text(), "ok")

    def test_host_exclusion_before_open_and_multi_repo_filtering(self):
        with patch.dict(os.environ, DEVSTATUS_DENY_ROOTS=str(self.repo)):
            self.assertIn("ACCESS_DENIED", self.cli("brief", code=2))
            self.cli("guard", "--cc-hook", stdin=json.dumps({"hook_event_name": "SessionStart"}), code=2)
        root = self.repo.parent / "portfolio"
        for name in ["api", "web"]:
            git_init_sample(root / name, {"item": name}, with_remote=False)
        store, _ = init_store(root, repositories={"api": "api", "web": "web"})
        create_task(store, "A", "API", scope=["api:item"])
        with patch.object(StateCache, "hash_files", autospec=True, side_effect=StateCache.hash_files) as calls:
            packet = assemble_handoff(store, "A")
        self.assertEqual(set(packet["workspace"]["repositories"]), {"api"})
        self.assertEqual([c.args[2] for c in calls.call_args_list], [root / "api"])

    def test_host_guards_and_grant_boundary(self):
        self.cli("guard", "--write", "src/value", code=2)
        self.cli("task", "new", "T", "unauthorized", code=2, agent=True)
        self.new()
        self.cli("guard", "--read", "a.md")
        self.cli("guard", "--read", "../other", code=2)
        self.cli("guard", "--write", "a.md", code=2)
        for tool, args in [("Read", {"file_path": "../other"}), ("Bash", {"command": "echo hello > a.md"})]:
            self.cli("guard", "--cc-hook", code=2, stdin=json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args}))
        self.cli("verify", "--", "python3", "--version", code=2, agent=True)

    def test_unregistered_diff_is_blocking_even_without_tasks(self):
        base = self.git("rev-parse", "HEAD")
        (self.repo / "other").write_text("not covered")
        self.git("add", "other")
        self.git("commit", "-qm", "outside")
        self.assertIn("UNREGISTERED_CHANGE", self.cli("ci", code=2))
        self.new()
        self.cli("verify")
        self.git("add", ".devstatus")
        self.git("commit", "-qm", "metadata only")
        result = json.loads(self.cli("ci", "--json", "--base", base, code=2))
        self.assertEqual(result["details"]["unregistered"], ["other"])
        self.cli("task", "new", "B", "Already approved", "--scope", "other")
        self.cli("ci", "--base", base, code=2)
        self.commit("include explicit task in PR")
        self.cli("ci", "--base", base)

    def test_revised_requirements_need_independent_checks(self):
        self.new("--require-spec", "spec")
        self.cli("spec", "adopt", "a.md")
        self.cli("verify")
        self.cli("spec", "adopt", "b.md")
        self.assertIn("COVERAGE_REQUIRED", self.cli("verify", code=2))
        self.cli("task", "close", "T", code=2)
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "sort=By ID", agent=True, code=2)
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "sort=By ID")
        self.cli("acceptance", "plan", "T", "--by", "worker", "--check", "sort.basic=python3 check.py",
                 "--test-file", "check.py", agent=True)
        self.cli("acceptance", "review", "T", "--by", "worker", code=2)
        self.cli("acceptance", "review", "T", "--by", "peer", agent=True, code=2)
        self.cli("acceptance", "review", "T", "--by", "peer")
        self.assertIn("NOT_ACCEPTED", self.cli("brief"))
        self.cli("verify")
        self.assertIn("Acceptance: ACCEPTED", self.cli("brief"))
        self.assertTrue(list((self.store.task_dir("T") / "runs").glob("*.json")))
        self.git("add", ".devstatus")
        self.git("commit", "-qm", "plan")
        self.cli("ci")
        (self.repo / "check.py").write_text("pass")
        self.cli("guard", "--stop", code=2)
        self.cli("verify", code=2)
        self.cli("task", "close", "T", code=2)

    def test_shared_check_runs_once_and_changes_invalidate_all_proof(self):
        self.new()
        (self.repo / "smoke.py").write_text("with open('calls', 'a') as log: log.write('x')\n")
        update = ("acceptance", "update", "T", "--by", "owner")
        self.cli(*update, "--criterion", "A=Read")
        self.cli(*update, "--criterion", "B=Write")
        self.cli("acceptance", "plan", "T", "--by", "worker", "--check", "smoke=python3 smoke.py",
                 "--map", "smoke=A,B", "--check", "A.detail=test -f a.md", agent=True)
        review = ("acceptance", "review", "T", "--by", "peer")
        self.assertEqual(json.loads(self.cli("acceptance", "show", "T"))["status"]["gaps"],
                         {"A": "UNREVIEWED", "B": "UNREVIEWED"})
        reviewed = json.loads(self.cli(*review))
        report = json.loads(self.cli("verify", "T", "--json"))
        self.assertEqual((self.repo / "calls").read_text(), "x")
        self.assertEqual(report["receipt"]["plan"], digest(reviewed))
        gate = report["acceptance"]
        self.assertEqual((gate["passed"], gate["required"], gate["accepted"]), (2, 2, True))
        self.assertEqual(gate["criteria"]["A"], {"text": "Read", "revision": 1,
                                              "checks": ["A.detail", "smoke"], "status": "PASS"})
        self.assertEqual(gate["criteria"]["B"]["checks"], ["smoke"])
        self.assertEqual(gate["gaps"], {})

        changed = json.loads(self.cli(*update, "--criterion", "A=Read all"))
        self.assertEqual(changed["criterion_revisions"], {"A": 2, "B": 1})
        self.assertIsNone(changed["review"])
        self.cli("guard", "--stop", code=2)
        self.cli(*review)
        status = json.loads(self.cli("acceptance", "show", "T"))["status"]
        self.assertFalse(status["accepted"])
        self.assertEqual(status["gaps"], {"A": "STALE", "B": "STALE"})
        self.cli("task", "close", "T", code=2)
        retired = json.loads(self.cli(*update, "--remove", "A"))
        self.assertEqual(retired["mapping"], {"smoke": ["B"]})
        self.assertEqual(retired["checks"], {"smoke": "python3 smoke.py"})
        self.cli(*update, "--remove", "B", code=2)
        self.cli(*update, "--criterion", "A=Read")
        self.assertIn("COVERAGE_GAP", self.cli(*review, code=2))
        shown = json.loads(self.cli("acceptance", "show", "T"))
        self.assertEqual(shown["versions"][0]["criteria"], {"A": "Read"})
        self.assertEqual(shown["versions"][-2]["criteria"], {"B": "Write"})
        self.assertEqual(shown["status"]["criteria"]["A"]["revision"], 4)
        self.assertEqual(shown["status"]["criteria"]["A"]["status"], "MISSING")

    def test_owner_and_planner_cannot_accidentally_drop_coverage(self):
        self.new()
        self.cli("acceptance", "define", "T", "--by", "alice", "--criterion", "A=Read", "--criterion", "B=Write")
        self.cli("acceptance", "update", "T", "--by", "alice", "--remove", "B", agent=True, code=2)
        self.cli("acceptance", "update", "T", "--by", "bob", "--criterion", "B=Optional", code=2)
        self.cli("acceptance", "define", "T", "--by", "bob", "--criterion", "A=Read", code=2)
        plan = ("acceptance", "plan", "T", "--by", "worker", "--check", "smoke=test -f a.md")
        self.cli(*plan, "--map", "unknown=A", code=4)
        self.cli(*plan, "--map", "smoke=A,Z", code=4)
        self.cli(*plan, "--map", "smoke=B,B", code=4)
        extra = ("--check", "B.extra=test -f b.md")
        self.cli(*plan, *extra, "--map", "smoke=A,B", agent=True)
        self.assertIn("CHECK_REMOVAL", self.cli(*plan, *extra, "--map", "smoke=A", agent=True, code=2))
        self.assertIn("CHECK_REMOVAL", self.cli(*plan, "--map", "smoke=A,B", agent=True, code=2))
        self.cli("acceptance", "review", "T", "--by", "Worker", code=2)
        replaced = json.loads(self.cli("acceptance", "define", "T", "--by", "alice", "--criterion", "A=Read"))
        self.assertEqual(replaced["revision"], 3)
        self.assertEqual(replaced["criterion_revisions"], {"A": 1, "B": 2})
        self.assertFalse(replaced["checks"])

    def test_legacy_plan_digest_and_prefix_survive_read_and_update(self):
        self.new()
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "A=Read")
        self.cli("acceptance", "plan", "T", "--by", "worker", "--check", "A.one=test -f a.md")
        self.cli("acceptance", "review", "T", "--by", "peer")
        path = self.store.task_dir("T") / "acceptance.json"
        with file_lock(self.store.runtime_dir / "locks/verify-T.lock", exclusive=True):
            rows = json.loads(path.read_text())["versions"]
            for row in rows:
                row.pop("mapping")
                row.pop("criterion_revisions")
            atomic_write_json(path, {"versions": rows})
        report = json.loads(self.cli("verify", "T", "--json"))
        self.assertEqual(report["receipt"]["plan"], digest(rows[-1]))
        self.assertTrue(report["acceptance"]["accepted"])
        updated = json.loads(self.cli("acceptance", "update", "T", "--by", "owner", "--criterion", "A=Read all"))
        self.assertEqual(updated["criterion_revisions"], {"A": 2})
        self.assertEqual(updated["mapping"], {"A.one": ["A"]})
        self.assertEqual(json.loads(path.read_text())["versions"][:-1], rows)

    def test_criterion_gaps_require_every_link_and_current_evidence(self):
        plan = {"criteria": {"A": "Read", "B": "Write"}, "reviewed": True, "version": "v1",
                "checks": {"shared": "one", "detail": "two"}, "mapping": {"shared": ["A", "B"], "detail": ["A"]}}
        result = {"id": "shared", "exit_code": 0, "input": "a"}
        receipt = {"checks": [result], "plan": "v1", "input_sha256": "a", "verdict": "PASS"}
        self.assertEqual(reconcile(plan, receipt, True)["gaps"], {"A": "MISSING"})
        receipt["checks"].append(dict(result, id="detail", exit_code=1))
        self.assertEqual(reconcile(plan, receipt, True)["gaps"], {"A": "FAILED"})
        receipt["checks"][1]["exit_code"] = 0
        self.assertTrue(reconcile(plan, receipt, True)["accepted"])
        self.assertEqual(reconcile(plan, receipt, False)["gaps"], {"A": "STALE", "B": "STALE"})
        plan["criteria"]["C"] = "Unmapped"
        self.assertFalse(reconcile(plan, receipt, True)["accepted"])
        receipt["checks"].append(result)
        self.assertEqual(reconcile(plan, receipt, True)["gaps"], {"A": "DUPLICATE", "B": "DUPLICATE", "C": "MISSING"})

    def test_missing_duplicate_failed_and_old_results(self):
        plan = {"checks": {str(i): "check" for i in range(10)}, "reviewed": True, "version": "v1"}
        results = [{"id": str(i), "exit_code": 0, "input": "a"} for i in range(8)]
        rec = {"checks": results, "plan": "v1", "input_sha256": "a", "verdict": "PASS"}
        view = reconcile(plan, rec, True)
        self.assertEqual(view["passed"], 8)
        self.assertFalse(view["accepted"])
        self.assertEqual(view["items"]["9"], "MISSING")
        results.append(results[0])
        results[1]["exit_code"] = 1
        results[2]["input"] = "old"
        view = reconcile(plan, rec, True)
        self.assertEqual(list(view["items"].values())[:3], ["DUPLICATE", "FAILED", "STALE"])

    def test_failing_acceptance_check_prevents_closing(self):
        self.new()
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "export=Excel")
        self.cli("acceptance", "plan", "T", "--by", "worker", "--check", "export=test -f missing")
        self.cli("acceptance", "review", "T", "--by", "peer")
        self.cli("verify", code=2)
        self.assertIn("FAILED", self.cli("acceptance", "show", "T"))
        self.assertIn("Test: FAILED", self.cli("brief"))
        self.assertIn("last-verify=FAIL", self.cli("task", "list"))
        self.assertIn("[CHECK/FAIL]", self.cli("history", "T"))
        self.assertIn("export", self.cli("history", "T"))
        self.cli("task", "close", "T", code=2)

    def test_reopen_isolates_old_work_but_keeps_controls(self):
        self.new()
        self.cli("log", "--choice", "old guess")
        self.cli("log", "--decision", "keep API")
        self.cli("log", "--limit", "publish", "pending approval")
        self.cli("verify")
        self.cli("task", "close", "T")
        self.cli("task", "reopen", "T")
        self.cli("log", "--round", "1", "--choice", "late note", "--next", "old advice")
        view = json.loads(self.cli("handoff", "T"))
        self.assertEqual(view["task"]["round"], 2)
        self.assertFalse(view["working_notes"]["choices"])
        self.assertTrue(view["working_notes"]["decisions"])
        self.assertTrue(view["working_notes"]["limits"])
        self.assertNotIn("old advice", view["next_step"])
        self.cli("log", "--choice", "new choice")
        self.assertIn("late note", self.cli("history", "T"))
        self.assertEqual(json.loads(self.cli("handoff", "T"))["working_notes"]["choices"]["task"]["text"], "new choice")

    def test_document_exception_is_owner_only_and_bound_to_change(self):
        self.new()
        self.cli("impact", "document", "T", "--value", "a.md")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "src/value").write_text("one")
        self.git("add", "src/value")
        self.git("commit", "-qm", "first")
        self.register("T", base)
        self.assertIn("DOCUMENT_REQUIRED", self.cli("ci", "--base", base, code=2))
        exemption = ["impact", "exempt", "T", "--base", base, "--reason", "wording unaffected"]
        self.cli(*exemption, agent=True, code=2)
        self.cli(*exemption)
        view = json.loads(self.cli("impact", "show", "--base", base))
        self.assertEqual(view["exceptions"][0]["by"], "owner")
        self.assertFalse(view["missing_docs"])
        (self.repo / "src/value").write_text("two")
        self.git("add", "src/value")
        self.git("commit", "-qm", "changed")
        view = json.loads(self.cli("impact", "show", "--base", base))
        self.assertEqual(view["missing_docs"][0]["reason"], "EXPIRED_EXCEPTION")

    def test_closed_impact_retests_and_baseline(self):
        self.new()
        self.cli("verify")
        self.cli("task", "close", "T")
        self.cli("task", "new", "A", "Other", "--scope", "a.md")
        self.cli("impact", "watch", "T", "--value", "a.md")
        self.cli("impact", "baseline", "--value", "must=test -f b.md")
        self.git("add", ".devstatus")
        self.git("commit", "-qm", "tasks")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "a.md").write_text("# Other")
        self.git("add", "a.md")
        self.git("commit", "-qm", "affects closed feature")
        self.register("A", base)
        data = json.loads(self.cli("ci", "--base", base, "--json"))
        self.assertEqual(data["impact"]["triggers"], {"T": ["a.md"]})
        self.assertEqual({r["task_id"] for r in data["reports"]}, {"baseline/must", "T"})
        self.cli("task", "new", "B", "Current change", "--scope", "src/value")
        (self.repo / "src/value").write_text("broken")
        self.git("add", "src/value", ".devstatus")
        self.git("commit", "-qm", "feature broken")
        self.assertIn("CI_VERIFICATION_FAILED", self.cli("ci", "--base", base, code=2))

    def test_material_versions_and_withdrawal(self):
        self.new()
        for v, name in [("v1", "a.md"), ("v2", "b.md")]:
            self.cli("material", "add", "guide", "--version", v, "--file", name)
            self.cli("material", "adopt", "guide", "--version", v)
        self.cli("verify")
        self.cli("material", "withdraw", "guide", "--version", "v2", agent=True, code=2)
        self.cli("material", "withdraw", "guide", "--version", "v2")
        self.cli("material", "read", "guide", "--version", "v2", code=2)
        self.cli("verify", code=2)
        self.cli("material", "rollback", "guide", "--version", "v1")
        self.assertEqual(self.cli("material", "read", "guide", "--version", "v1"), "# A\n")
        self.cli("guard", "--stop", code=2)
        self.cli("verify")
        self.assertEqual(json.loads(self.cli("handoff"))["materials"]["guide"]["version"], "v1")
        self.assertEqual(len(json.loads(self.cli("material", "show", "guide"))["history"]), 6)

    def test_deployment_history_is_not_live(self):
        self.new()
        self.cli("deployment", "observe", "prod", code=2)
        data = {"environment": "stage", "version": "v1", "evidence": "release/1", "observed_at": "2020-01-01T00:00:00Z"}
        src = self.repo / "env.json"
        src.write_text(json.dumps(data))
        self.cli("deployment", "source", "prod", "--file", "env.json", "--reason", "owner export")
        self.cli("deployment", "observe", "prod", code=2)
        src.write_text(json.dumps(dict(data, environment="prod")))
        self.cli("deployment", "observe", "prod")
        self.cli("deployment", "observe", "prod", code=2)
        src.unlink()
        status = json.loads(self.cli("handoff"))["deployments"]["prod"]
        self.assertEqual(status["current"], "UNKNOWN")
        self.assertEqual(status["last_observation"]["version"], "v1")
        self.assertIn("prod: UNKNOWN", self.cli("brief"))

    def test_closed_scope_alone_cannot_authorize_another_change(self):
        self.new()
        self.cli("verify")
        self.cli("task", "close", "T")
        self.git("add", ".devstatus")
        self.git("commit", "-qm", "old closed task")
        (self.repo / "src/value").write_text("changed")
        self.git("add", "src/value")
        self.git("commit", "-qm", "unrelated")
        result = json.loads(self.cli("ci", "--json", code=2))
        self.assertEqual(result["error_code"], "UNREGISTERED_CHANGE")
        self.assertEqual(result["details"]["affected_closed"], ["T"])

    def test_repeated_commands_do_not_fill_a_checklist(self):
        self.new()
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "sort=Order by ID")
        out = self.cli("acceptance", "plan", "T", "--by", "agent",
                       "--check", "sort.one=python3 check.py", "--check", "sort.two=python3   check.py", code=4)
        self.assertIn("DUPLICATE_CHECK", out)

    def test_everyday_agent_loop_without_optional_commands_or_records(self):
        self.new()
        help_text = self.cli("--help")
        self.assertLess(help_text.index("brief"), help_text.index("migration"))
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from devstatus.cli import run_cli
assert run_cli(["brief"]) == 0
assert run_cli(["log", "--decision", "Keep the public API"]) == 0
assert run_cli(["log", "--failed", "First patch lost a field", "--next", "Check fields"]) == 0
assert run_cli(["verify"]) == 0
assert run_cli(["brief"]) == 0
assert not ({"devstatus.records", "devstatus.migration", "devstatus.impact"} & set(sys.modules))
"""
        p = subprocess.run([sys.executable, "-c", script, str(Path(CLI).parent / "src")],
                           env=dict(os.environ, DEVSTATUS_AGENT="1"), cwd=self.repo,
                           text=True, capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        final = p.stdout.split("[DevStatus] Task T:")[-1]
        for part in ("Keep the public API", "src/**", "First patch lost a field", "Test: PASS",
                     "Acceptance: NOT_ACCEPTED", "Next step: Check fields"):
            self.assertIn(part, final)
        for path in ("material.json", "deployment.json", "acceptance.json"):
            self.assertFalse((self.store.task_dir("T") / path).exists())
        self.assertFalse((self.store.contract_dir / "impact.json").exists())
        self.assertFalse((self.store.runtime_dir / "migration.json").exists())
        self.cli("guard", "--stop", agent=True)
        (self.repo / "src/value").write_text("changed")
        brief = self.cli("brief", agent=True)
        self.assertIn("Test: STALE", brief)
        self.assertIn("devstatus verify T", brief)
        self.cli("guard", "--stop", agent=True, code=2)
        for cmd in ("devstatus brief", "devstatus log --failed 'Failed attempt'", "devstatus verify T"):
            self.cli("guard", "--cc-hook", agent=True, stdin=json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}))

    def test_optional_observation_cannot_displace_evidence_or_controls(self):
        self.new()
        self.cli("verify")
        src = self.repo / "env.json"
        src.write_text(json.dumps({"environment": "prod", "version": "v1", "evidence": "x" * 40000,
                                   "observed_at": "2020-01-01T00:00:00Z"}))
        self.cli("deployment", "source", "prod", "--file", "env.json", "--reason", "owner export")
        self.cli("deployment", "observe", "prod")
        src.unlink()
        packet = json.loads(self.cli("handoff"))
        self.assertTrue(packet["can_continue"])
        self.assertIn("UNKNOWN", packet["deployment_warning"])
        self.assertEqual(packet["verification"]["status"], "VALID_PASS")
        self.assertIn("prod", json.loads(self.cli("handoff", "--unbounded"))["deployments"])
        record = self.store.task_dir("T") / "deployment.json"
        with file_lock(self.store.runtime_dir / "locks/verify-T.lock", exclusive=True):
            atomic_write_bytes(record, b"{")
        self.assertIn("UNKNOWN", self.cli("brief"))
        self.cli("verify", agent=True)
        self.cli("deployment", "show", "prod", code=5)
        self.cli("task", "pause", "-r", "Hold")
        self.assertIn("TASK_PAUSED", self.cli("brief"))
        self.cli("guard", "--write", "src/value", code=2)

    def test_material_withdrawal_blocks_even_without_a_command(self):
        self.cli("task", "new", "T", "Readme", "--scope", "src/**")
        self.cli("material", "add", "guide", "--version", "v1", "--file", "a.md")
        self.cli("material", "adopt", "guide", "--version", "v1")
        self.cli("material", "withdraw", "guide", "--version", "v1")
        self.assertIn("MATERIAL_WITHDRAWN", self.cli("brief"))
        self.cli("guard", "--write", "src/value", code=2)
        self.cli("guard", "--stop", code=2)
        self.cli("task", "close", "T", code=2)
        self.cli("ci", "--base", "HEAD", code=2)

    def test_brief_and_guard_agree_on_limits_and_missing_coverage(self):
        self.cli("task", "new", "T", "Readme", "--scope", "src/**", "--require-spec", "spec")
        self.cli("spec", "adopt", "a.md")
        self.cli("spec", "adopt", "b.md")
        packet = json.loads(self.cli("handoff"))
        self.assertNotIn("close", packet["allowed_actions"])
        self.assertIn("acceptance show T", packet["next_step"])
        self.cli("guard", "--stop", code=2)
        self.cli("ci", "--base", "HEAD", code=2)
        self.cli("log", "--limit", "write", "Waiting for API approval")
        packet = json.loads(self.cli("handoff"))
        self.assertFalse(packet["can_continue"])
        self.assertEqual(packet["allowed_actions"], ["read"])
        self.assertIn("ACTIVE_LIMIT", self.cli("guard", "--write", "src/value", code=2))

    def test_task_selection_and_repository_boundaries(self):
        self.cli("task", "new", "T-01", "First")
        self.cli("task", "new", "T-02", "Second")
        self.git("checkout", "-qb", "combine/T-01-T-02")
        self.assertIn("TASK_ID_REQUIRED", self.cli("brief", code=4))
        self.cli("brief", "T-01")
        self.cli("guard", "-t", "T-01", "--write", ".git/config", code=2)
        self.cli("init", "--team", "--repo", "other=src", code=2)
        self.assertEqual(list(json.loads((self.store.contract_dir / "config.json").read_text())["repositories"]), ["default"])

    def test_automatic_test_pins_cover_edits_in_and_out_of_scope(self):
        for tid, scopes in [("IN", ["--scope", "check.py"]), ("OUT", [])]:
            self.cli("task", "new", tid, tid, "--scope", "src/**", *scopes, "--verify-cmd", "test -f src/value")
            self.cli("acceptance", "define", tid, "--by", "owner", "--criterion", "a=Check value")
            self.cli("acceptance", "plan", tid, "--by", "author", "--check", "a=python3 check.py", agent=True)
            self.cli("acceptance", "review", tid, "--by", "peer")
            self.cli("verify", tid)
            self.assertIn("Acceptance: ACCEPTED", self.cli("brief", tid))
        (self.repo / "check.py").write_text("pass\n")
        for tid in ("IN", "OUT"):
            self.cli("guard", "--stop", "-t", tid, code=2)
            self.cli("task", "close", tid, code=2)
            self.assertIn("NOT_REVIEWED", self.cli("brief", tid))
            self.cli("verify", tid, code=2)
            self.cli("acceptance", "review", tid, "--by", "peer", code=2)
        self.cli("ci", "--base", "HEAD", code=2)
        self.cli("acceptance", "plan", "IN", "--by", "a", "--check", "a=python3 -m unittest", code=2)
        self.cli("acceptance", "plan", "IN", "--by", "a", "--check", "a=python3 -m unittest",
                 "--test-file", "check.py")

    def test_only_bound_committed_changes_count_for_existing_tasks(self):
        self.cli("task", "new", "A", "Maintenance", "--scope", "src/**")
        base = self.commit("standing task")
        (self.repo / "src/value").write_text("changed")
        self.commit("work")
        self.assertIn("UNREGISTERED_CHANGE", self.cli("ci", "--base", base, code=2))
        self.cli("impact", "register", "A", "--base", base, agent=True)
        self.cli("ci", "--base", base, code=2)
        self.commit("registration")
        data = json.loads(self.cli("ci", "--base", base, "--json"))
        self.assertEqual(data["impact"]["registration"], {"src/value": ["A"]})
        (self.repo / "src/value").write_text("different")
        self.commit("more work")
        self.cli("ci", "--base", base, code=2)
        self.register("A", base)
        self.cli("task", "close", "A")
        self.commit("closed with no verification requirement")
        self.assertEqual(json.loads(self.cli("ci", "--base", base, "--json"))["impact"]["affected_closed"], [])
        self.cli("task", "close", "A")
        self.assertFalse(self.git("status", "--porcelain"))

    def test_newly_completed_task_keeps_current_receipt_gate(self):
        self.new()
        base = self.commit("open")
        (self.repo / "src/new").write_text("new")
        self.commit("new feature")
        self.register("T", base)
        self.cli("verify")
        self.cli("task", "close", "T")
        self.commit("complete")
        data = json.loads(self.cli("ci", "--base", base, "--json"))
        self.assertEqual(data["reports"][0]["receipt_status"], "VALID_PASS")
        self.assertEqual(data["impact"]["completed"], ["T"])
        (self.repo / "src/new").write_text("stale")
        self.cli("ci", "--base", base, code=2)

    def test_document_deletion_and_changed_requirements_void_exemption(self):
        self.cli("task", "new", "T", "Docs", "--scope", "src/**", "--scope", "a.md")
        self.cli("impact", "document", "T", "--value", "a.md")
        base = self.commit("policy")
        (self.repo / "src/value").write_text("changed")
        self.commit("work")
        self.register("T", base)
        self.cli("impact", "exempt", "T", "--base", base, "--reason", "No exported change")
        self.cli("ci", "--base", base)
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "docs=Update guide")
        self.assertIn("EXPIRED_EXCEPTION", self.cli("impact", "show", "--base", base))
        (self.repo / "a.md").unlink()
        self.commit("removed required guide")
        self.register("T", base)
        self.assertIn("DOCUMENT_REMOVED", self.cli("ci", "--base", base, "--json", code=2))

    def test_watched_input_must_stay_stable_during_retest(self):
        (self.repo / "watch.py").write_text(
            "from pathlib import Path\np=Path('a.md')\nif p.read_text()=='changed': p.write_text('mutated')\n")
        self.cli("task", "new", "T", "Feature", "--scope", "src/**", "--verify-cmd", "python3 watch.py")
        self.cli("verify")
        self.cli("task", "close", "T")
        self.cli("impact", "watch", "T", "--value", "a.md")
        base = self.commit("closed")
        self.cli("task", "new", "D", "Docs", "--scope", "a.md")
        (self.repo / "a.md").write_text("changed")
        self.commit("change watched input")
        self.assertIn("CI_VERIFICATION_FAILED", self.cli("ci", "--base", base, code=2))

    def test_archived_links_and_backfilled_decisions(self):
        self.new("--require-spec", "spec")
        (self.repo / "a.md").write_text("# A\n[guide](b.md#b)\n")
        self.cli("spec", "adopt", "a.md")
        self.cli("verify")
        self.cli("task", "close", "T")
        self.cli("task", "reopen", "T")
        self.cli("log", "--decision", "by ID")
        self.cli("log", "--round", "1", "--decision", "by date")
        notes = json.loads(self.cli("handoff"))["working_notes"]
        self.assertEqual(notes["decisions"]["task"]["text"], "by ID")
        (self.repo / "b.md").unlink()
        self.cli("guard", "--stop", code=2)

    def test_bash_planning_is_limited_to_the_selected_task(self):
        self.new()
        cmd = 'devstatus acceptance plan T --by worker --check "test=python3 check.py"'
        for command, code in [(cmd, 0), (cmd + " --map test=A,B", 0), (cmd.replace("plan T", "plan X"), 2),
                              ("devstatus acceptance update T --by owner --remove A", 2),
                              (cmd + " && echo hello", 2), ("devstatus acceptance review T --by peer", 2)]:
            self.cli("guard", "--cc-hook", agent=True, code=code, stdin=json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}))

    def test_read_only_dependencies_and_automatic_config_pins(self):
        (self.repo / "config").mkdir()
        inputs = ["config/mode.txt", "a.md", "check.py"]
        mode = self.repo / inputs[0]
        mode.write_text("CSV")
        (self.repo / "check.py").write_text("from pathlib import Path\nassert Path('config/mode.txt').read_text()=='CSV'")
        self.new("--verify-input", "a.md")
        self.cli("verify")
        for name in inputs:
            self.cli("guard", "--write", name, code=2)
            path = self.repo / name
            original = path.read_text()
            path.write_text("changed")
            self.assertIn(name, self.cli("brief"))
            self.cli("guard", "--stop", code=2)
            self.cli("task", "close", "T", code=2)
            path.write_text(original)
            self.cli("guard", "--stop")
        (self.repo / "b.md").write_text("unrelated")
        self.cli("guard", "--stop")
        self.cli("task", "set-verify", "T", "--verify-cmd", "python3 check.py", "--verify-input", "missing")
        self.cli("verify", code=2)

    def test_resume_after_disconnect_with_wide_scope(self):
        self.new(*[arg for i in range(96) for arg in ("--scope", f"packages/product-{i}.py")])
        self.cli("log", "--decision", "Keep a local CLI", "--evidence", "review-9", agent=True)
        self.cli("log", "--limit", "merge", "Wait for Vince")
        self.cli("log", "--failed", "Previous CSV reader lost quotes", agent=True)
        self.cli("log", "Need client logs", "--next", "Check download history", agent=True)
        self.cli("verify")
        expect = ["Keep a local CLI", "review-9", "Wait for Vince", "Previous CSV reader",
                  "Need client logs", "Check download history", "PASS", "97"]
        text = self.cli("brief", agent=True)
        self.assertLessEqual(len(text.strip()), 1500)
        for s in expect:
            self.assertIn(s, text)
        self.assertNotIn("product-53.py", text)
        hook = self.cli("guard", "--cc-hook", agent=True, stdin=json.dumps(
            {"hook_event_name":"SessionStart","session_id":"fresh","cwd":str(self.repo)}))
        self.assertTrue(hook.startswith(text))
        self.assertLessEqual(len(hook.strip()), 1500)
        self.assertIn("Wait for Vince", self.cli("guard", "--action", "merge", agent=True, code=2))
        self.assertIn("DELIVERY_NOT_GRANTED", self.cli("guard", "--action", "push", agent=True, code=2))
        self.cli("log", "--limit", "merge", "x", code=2, agent=True)
        self.cli("log", "--kind", "START", "--object", "review", "Look up client logs")
        self.assertIn("Unresolved attempt", self.cli("brief"))

    def test_resolve_reminders_preserves_history_and_limits(self):
        self.new()
        self.cli("log", "--limit", "merge", "No merge")
        self.cli("log", "--failed", "Old parser", "--next", "Try a workaround", "--path", "src/value")
        row = json.loads(self.cli("history", "--json"))["state"]["failed_attempts"][0]
        self.cli("log", "--failed", "Old parser", "--next", "Another workaround", "--path", "src/value")
        row = json.loads(self.cli("history", "--json"))["state"]["failed_attempts"][0]
        self.cli("log", "--resolved", row["id"], "Parser fixed in v2", agent=True)
        text = self.cli("brief")
        self.assertIn("No merge", text)
        self.assertNotIn("Old parser", text)
        history = json.loads(self.cli("history", "--json"))["state"]
        self.assertIsNone(history["latest_next_step"])
        self.assertEqual(history["history"][1]["text"], "Old parser")
        self.assertEqual(history["history"][1]["applicability"], "RESOLVED")
        self.cli("log", "--resolved", history["history"][0]["id"], "invalid", code=4)
        self.cli("task", "new", "A", "Other", "--scope", "src/**")
        self.assertNotIn("Old parser", self.cli("brief", "A"))

    def test_verified_registration_is_explicit_and_does_not_stage(self):
        self.new()
        base = self.commit("scope only")
        (self.repo / "src/value").write_text("ok")
        (self.repo / "src/extra").write_text("hello")
        self.commit("code")
        self.cli("verify", "--base", base, "T", agent=True)
        self.assertFalse(self.git("diff","--cached","--name-only"))
        self.assertIn("UNREGISTERED_CHANGE", self.cli("ci","--base",base,"--no-run",code=2))
        self.commit("task evidence")
        self.assertTrue(json.loads(self.cli("ci","--base",base,"--no-run","--json"))["ok"])

    def test_owner_can_register_one_reviewed_diff_without_glob_expansion(self):
        base = self.git("rev-parse", "HEAD")
        args = ("task", "new", "T", "Feature", "--scope-from", base)
        self.cli(*args, code=4)
        (self.repo / "src/value").unlink()
        (self.repo / "new.txt").write_text("included")
        self.commit("reviewed paths")
        (self.repo / "private").write_text("excluded")
        self.cli(*args, agent=True, code=2)
        self.assertEqual(json.loads(self.cli(*args,"--json"))["task"]["scope"], ["new.txt", "src/value"])
        self.cli("guard", "--write", "private", agent=True, code=2)
        (self.repo / "literal*").write_text("no wildcards")
        self.commit("unsafe pattern")
        self.cli("task", "new", "B", "Second", "--scope-from", base, code=4)

    def test_oversized_restrictions_fail_closed_in_fresh_session(self):
        self.new()
        self.cli("log", "--limit", "merge", "Review " * 320)
        view = json.loads(self.cli("brief", "--json"))
        self.assertFalse(view["can_continue"])
        self.assertIn("STOP", view["brief"])
        self.assertNotIn("edit_in_scope", view["brief"])
        self.assertIn("--unbounded", view["brief"])
        self.assertIn("BRIEF_LIMITS_OVER_BUDGET", self.cli("guard", code=2))

    def test_checkpoints_follow_round_and_recovery_without_stale_prompts(self):
        self.new()
        self.cli("log", "old checkpoint", "--next", "obsolete step")
        self.cli("log", "current checkpoint", "--next", "review areas")
        self.cli("verify")
        (self.repo / "b.md").write_text("outside")
        packet = json.loads(self.cli("handoff"))
        event = packet["events"][-1]
        self.assertEqual(event["receipt_status"], "VALID_PASS")
        self.assertEqual(event["workspace_applicability"], "STALE")
        self.assertEqual(event["applicability"], "MATCH")
        self.assertNotIn("old checkpoint", self.cli("brief"))
        self.cli("task","close","T")
        self.cli("task","reopen","T")
        self.assertNotIn("current checkpoint", self.cli("brief"))
        self.assertIn("old checkpoint", self.cli("history"))

    def test_paseo_codex_and_hermes_use_the_same_resume_protocol(self):
        self.cli("init","--team","--host","paseo,codex,hermes")
        agents = (self.repo / "AGENTS.md").read_text()
        self.assertEqual(agents.count("<!-- devstatus:begin -->"), 1)
        for template in (agents, (self.repo / ".hermes/skills/devstatus/SKILL.md").read_text()):
            for marker in ("devstatus brief", "--object TOPIC", "--next ACTION", "--resolved ID", "devstatus verify"):
                self.assertIn(marker, template)
        self.assertFalse((self.repo / ".claude/settings.json").exists())

    def test_read_only_inputs_trigger_old_feature_without_giving_writes(self):
        self.new("--verify-input","a.md")
        self.cli("verify")
        self.cli("task","close","T")
        base = self.commit("verified")
        (self.repo / "a.md").write_text("touched dependency")
        self.commit("change input")
        report = json.loads(self.cli("impact","show","--base",base))
        self.assertEqual(report["triggers"], {"T":["a.md"]})
        self.assertEqual(report["unregistered"], ["a.md"])

    def test_fresh_clone_resume_never_creates_runtime_state(self):
        self.new()
        self.cli("log","--limit","merge","Not approved")
        self.cli("log","Need consumer logs","--next","Read the audit")
        self.cli("verify")
        self.commit("handoff")
        clone = self.repo.parent / "other"
        self.git("clone","--no-local","-q",str(self.repo),str(clone))
        self.repo = clone
        self.assertFalse((clone / ".git/devstatus").exists())
        for cmd in (("brief",), ("status",), ("task","show","T"), ("handoff","T")):
            view = self.cli(*cmd,agent=True)
            self.assertIn("Not approved", view)
            self.assertIn("Read the audit", view)
        self.cli("guard","--stop",agent=True)
        self.cli("history","T",agent=True)
        self.assertFalse((clone / ".git/devstatus").exists())
        self.assertEqual(self.git("status","--porcelain"), "")
        (clone / "check.py").write_text("pass")
        self.cli("guard","--stop",agent=True,code=2)
        self.assertFalse((clone / ".git/devstatus").exists())

    def test_close_alias_cannot_impersonate_an_owner_or_override_a_pause(self):
        self.new()
        self.assertIn("Alias for task close", self.cli("close", "--help"))
        self.cli("close", "T", agent=True, code=2)
        self.cli("close", "T", "--by", "owner", "--force", agent=True, code=2)
        self.cli("verify", "T")
        self.cli("task", "pause", "T", "-r", "review", "--by", "reviewer")
        self.cli("close", "T", agent=True, code=2)
        self.assertEqual(assemble_handoff(self.store, "T")["control"]["by"], "reviewer")
        self.cli("task", "resume", "T")
        closed = json.loads(self.cli("close", "--by", "owner", "--json", agent=True))
        self.assertEqual(closed["task"]["control"]["by"], "agent")
        self.cli("task", "reopen", "T")
        self.cli("task", "close", "T", agent=True)
        self.assertEqual(assemble_handoff(self.store, "T")["control"]["by"], "agent")

    def test_topic_keys_are_distinct_from_ids_and_limit_slots(self):
        self.new()
        topic = "DOC-27 本地链接回归"
        self.cli("log", "--decision", "keep diagnostics", "--object", " " + topic + " ", agent=True)
        self.assertIn(topic, assemble_handoff(self.store, "T")["working_notes"]["decisions"])
        self.cli("log", "status", "--object", "Cafe\u0301")
        self.assertIn("Café", assemble_handoff(self.store, "T")["working_notes"]["checkpoints"])
        for bad in ("task:merge", "../path", "x\u202e", "x\n", " ", "字" * 129):
            self.assertIn("INVALID_TOPIC", self.cli("log", "note", "--object", bad, code=4))
        self.assertIn("INVALID_IDENTIFIER", self.cli("log", "note", "--actor", topic, code=4))
        self.assertIn("INVALID_IDENTIFIER", self.cli("task", "new", topic, "Test", code=4))

    def test_repair_hint_and_verification_survive_a_long_brief(self):
        self.new()
        hint = "Fix local_target without changing the index."
        self.cli("log", "Inspect the query", "--next", hint)
        self.assertIn(hint, self.cli("brief"))
        self.cli("verify")
        (self.repo / "src/value").write_text("broken")
        self.assertIn(hint, self.cli("brief"))
        self.cli("verify", code=2)
        for i in range(3):
            self.cli("log", "--decision", "d" * 160, "--evidence", "e" * 80, "--object", str(i))
        self.cli("log", "--limit", "merge", "No merge")
        brief = self.cli("brief").strip()
        self.assertLessEqual(len(brief), 1500)
        self.assertIn("No merge", brief)
        self.assertIn(hint, brief)
        self.assertIn("devstatus verify T", brief)
        self.cli("log", "more", "--next", "long " * 150)
        brief = self.cli("brief")
        self.assertIn("devstatus handoff T", brief)
        self.assertIn("devstatus verify T", brief)
        self.cli("log", "--limit", "write", "owner review")
        self.assertNotIn("devstatus verify T", self.cli("brief"))
        self.assertEqual(assemble_handoff(self.store, "T")["allowed_actions"], ["read"])

    def test_snapshot_warning_is_independent_of_evidence(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from devstatus.cli import run_cli
        from devstatus.snapshots import green_warning
        from devstatus.verify import replay_receipt

        self.new()
        output = StringIO()
        with patch("devstatus.verify.record_green", side_effect=PermissionError("sandbox")), redirect_stdout(output):
            self.assertEqual(run_cli(["-C", str(self.repo), "verify", "T"]), 0)
        report = assemble_handoff(self.store, "T")["verification"]
        self.assertEqual(report["status"], "VALID_PASS")
        warning = report["snapshot_warning"]
        self.assertIn("unavailable", warning)
        self.assertIn(warning, output.getvalue())
        self.assertIn(warning, self.cli("brief"))
        self.assertIn(warning, json.loads(self.cli("brief", "--json"))["snapshot_warning"])
        self.assertIn(warning, replay_receipt(self.store, "T", run=False)["warnings"])
        self.assertIn(warning, self.cli("guard", "--stop"))
        self.assertIn(warning, self.cli("diff", "T", code=4))
        self.assertIn("older run", green_warning({"green_error": "denied", "last_green": {"repos": {"default": {}}}}))
        restored = json.loads(self.cli("verify", "T", "--json"))
        self.assertIsNone(restored["snapshot_warning"])
        self.assertTrue(restored["receipt"]["last_green"])

    # -- Regressions from the system review of 8e13bc1 --------------------------------------

    def bash_hook(self, command, code=0):
        return self.cli("guard", "--cc-hook", agent=True, code=code, stdin=json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}))

    def test_limit_actions_use_a_fixed_vocabulary(self):
        self.new()
        refusal = self.cli("log", "--limit", "writes", "Freeze", code=4)
        self.assertIn("UNKNOWN_LIMIT_ACTION", refusal)
        self.assertIn("write", refusal)
        self.cli("guard", "--write", "src/value")
        self.cli("log", "--limit", "Write", "Freeze")
        self.assertIn("ACTIVE_LIMIT", self.cli("guard", "--write", "src/value", code=2))

    def test_protected_paths_are_matched_by_identity_not_spelling(self):
        self.cli("task", "new", "T", "Unscoped", "--verify-cmd", "python3 check.py")
        self.cli("guard", "--write", "src/value")
        for path, code in ((".DEVSTATUS/config.json", "FORGED_EVIDENCE_BLOCKED"),
                           (".dev\u017ftatus/config.json", "FORGED_EVIDENCE_BLOCKED"),
                           (".GIT/devstatus/controls.json", "FORGED_EVIDENCE_BLOCKED"),
                           (".Claude/settings.json", "HOOK_TAMPER_BLOCKED"),
                           (".claude/SETTINGS.local.json", "HOOK_TAMPER_BLOCKED"),
                           (".GIT/hooks/pre-commit", "GIT_METADATA_PROTECTED")):
            self.assertIn(code, self.cli("guard", "--write", path, code=2), path)
            self.cli("guard", "--cc-hook", agent=True, code=2, stdin=json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": path}}))

    def test_excluded_root_applies_under_another_spelling(self):
        self.new()
        shouted = self.repo.with_name("REPO")
        with patch.dict(os.environ, DEVSTATUS_DENY_ROOTS=str(shouted)):
            self.assertIn("ACCESS_DENIED", self.cli("brief", code=2))
        if not shouted.exists():  # case-sensitive file system: an allow root must not widen by spelling
            with patch.dict(os.environ, DEVSTATUS_ALLOW_ROOTS=str(shouted)):
                self.assertIn("ACCESS_DENIED", self.cli("brief", code=2))

    def test_hook_log_stays_on_the_selected_task(self):
        self.new()
        self.cli("task", "new", "X", "Other", "--scope", "a.md")
        self.cli("task", "claim", "T")
        self.bash_hook('devstatus log "progress"')
        for command in ('devstatus log --tas X "x"', 'devstatus log --ta=X "x"',
                        'devstatus log X --decision "use mongo" --object db'):
            self.bash_hook(command, code=2)
        self.cli("log", "--tas", "X", "x", code=4)  # the CLI itself no longer expands abbreviated options

    def test_active_stop_hook_is_released_before_the_store_opens(self):
        self.new()
        payload = {"hook_event_name": "Stop", "cwd": str(self.repo)}
        for excluded in (self.repo / "src", self.repo):
            with patch.dict(os.environ, DEVSTATUS_DENY_ROOTS=str(excluded)):
                self.assertIn("ACCESS_DENIED", self.cli("guard", "--cc-hook", agent=True, code=2, stdin=json.dumps(payload)))
                self.cli("guard", "--cc-hook", agent=True, stdin=json.dumps(dict(payload, stop_hook_active=True)))
                self.cli("guard", "--cc-hook", code=2, stdin=json.dumps({"hook_event_name": "SessionStart"}))

    def test_pause_reaches_a_sibling_worktree_opened_under_another_spelling(self):
        self.new()
        self.commit("base")
        sibling = self.repo.with_name("wt2")
        self.git("worktree", "add", "-q", "-b", "side", str(sibling))
        shouted = sibling.with_name("WT2")
        if not shouted.exists():
            self.skipTest("case-sensitive file system: another spelling is another directory")
        self.cli("-C", str(sibling), "guard", "--write", "src/value")
        self.cli("task", "pause", "T", "-r", "hold")
        for spelling in (sibling, shouted):
            self.assertIn("TASK_PAUSED", self.cli("-C", str(spelling), "guard", "--write", "src/value", code=2))
