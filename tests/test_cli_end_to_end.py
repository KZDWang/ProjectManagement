"""End-to-end subprocess tests exercising the `./devstatus` CLI across every subcommand and exit code."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import Optional
from unittest.mock import patch
import unittest

from helpers import CLI, git_init_sample
from devstatus import EXIT_BLOCKED, EXIT_CORRUPTED, EXIT_INVALID_ARGS, EXIT_OK, EXIT_RETRYABLE


class CliEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name).resolve() / "private"
        env = patch.dict(os.environ, DEVSTATUS_HOME=str(self.state))
        env.start()
        self.addCleanup(env.stop)
        self.repo = Path(self._tmp.name).resolve() / "demo-app"
        git_init_sample(
            self.repo,
            {
                "docs/spec.md": "# Auth Spec\n\n## Token Rotation\nRotate refresh tokens on every exchange.\n",
                "src/auth/tokens.py": "def rotate(tok):\n    return tok + '-v1'\n",
                "src/billing/invoice.py": "PRICE = 100\n",
                "tests/test_tokens.py": "import sys\nsys.path.insert(0, 'src')\nfrom auth.tokens import rotate\nassert rotate('a') == 'a-v1'\n",
            },
        )

    def cli(self, *args: str, expected_code: int = EXIT_OK, stdin_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, CLI, "-C", str(self.repo), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            expected_code,
            f"cmd={args}\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )
        return proc

    def test_full_human_and_agent_cli_workflow(self) -> None:
        # 1. Init with hosts
        init_res = json.loads(self.cli("init", "--team", "--host", "cc,codex,hermes", "--json").stdout)
        self.assertTrue(init_res["created"])
        self.assertIn("cc", init_res["hosts_installed"])

        # 2. Task creation + claim + list
        self.cli(
            "task",
            "new",
            "AUTH-1",
            "Implement refresh token rotation",
            "--scope",
            "src/auth/**",
            "--scope",
            "tests/**",
            "--require-spec",
            "spec",
            "--verify-cmd",
            f"{sys.executable} tests/test_tokens.py",
            "--claim",
        )
        listed = json.loads(self.cli("task", "list", "--json").stdout)
        self.assertEqual(len(listed["tasks"]), 1)
        self.assertIsNotNone(listed["tasks"][0]["claim"])

        # 3. Before adopting required spec, guard blocks task continuation (EXIT_BLOCKED = 2)
        self.cli("guard", expected_code=EXIT_BLOCKED)

        # 4. Adopt spec -> guard passes
        self.cli("spec", "adopt", "docs/spec.md", "--version", "v1")
        spec_info = json.loads(self.cli("spec", "show", "--json").stdout)
        self.assertEqual(spec_info["status"], "OK")
        self.cli("guard", expected_code=EXIT_OK)

        # 5. Log failed attempt, working choice, and search via FTS5
        self.cli("log", "--failed", "Stateless JWT could not revoke stolen refresh tokens", "--next", "Store rotation family ID")
        self.cli("log", "--choice", "Use SHA-256 token family hash")
        hits = json.loads(self.cli("search", "stolen refresh", "--json").stdout)["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["outcome"], "FAILED")

        # 6. Optimistic concurrency mismatch returns EXIT_RETRYABLE (3)
        err_retry = json.loads(
            self.cli("log", "Stale cursor write", "--cursor", "0" * 64, "--json", expected_code=EXIT_RETRYABLE).stdout
        )
        self.assertEqual(err_retry["error_code"], "CURSOR_MISMATCH")
        self.assertTrue(err_retry["retryable"])

        # 7. Failing verify exits with EXIT_BLOCKED (2), passing verify exits EXIT_OK (0)
        self.cli("verify", "--", sys.executable, "-c", "import sys; sys.exit(1)", expected_code=EXIT_BLOCKED)
        self.cli("verify", "--", sys.executable, "tests/test_tokens.py", expected_code=EXIT_OK)

        # 8. Brief & handoff --if-changed polling
        hnd = json.loads(self.cli("handoff", "--json").stdout)
        self.assertTrue(hnd["can_continue"])
        unchanged = json.loads(self.cli("handoff", "--if-changed", hnd["state_sha256"]).stdout)
        self.assertEqual(unchanged, {"unchanged": True, "task_id": "AUTH-1", "state_sha256": hnd["state_sha256"]})

        # 9. Pause blocks writes with EXIT_BLOCKED (2); resume unblocks; out-of-scope write blocked with EXIT_BLOCKED (2)
        self.cli("task", "pause", "-r", "Security audit hold")
        blocked_json = json.loads(
            self.cli("guard", "--write", "src/auth/tokens.py", "--json", expected_code=EXIT_BLOCKED).stdout
        )
        self.assertEqual(blocked_json["error_code"], "TASK_PAUSED")

        self.cli("task", "resume", "-r", "Audit cleared")
        self.cli("guard", "--write", "src/auth/tokens.py", expected_code=EXIT_OK)
        self.cli("guard", "--write", "src/billing/invoice.py", expected_code=EXIT_BLOCKED)

        # 10. Close & reopen
        self.cli("task", "close", "-r", "Shipped")
        self.cli("guard", "--write", "src/auth/tokens.py", expected_code=EXIT_BLOCKED)
        self.cli("task", "reopen", "-r", "Follow-up tweak")
        self.cli("guard", "--write", "src/auth/tokens.py", expected_code=EXIT_OK)

        # 11. Tampering with journal file triggers EXIT_CORRUPTED (5)
        # Committed per-event files are restored from the local mirror; corrupting the mirror is fatal.
        self.assertTrue(sorted((self.repo / ".devstatus/tasks/AUTH-1/journal").glob("*.json")))
        mirror_files = sorted((self.repo / ".git/devstatus/journal-events/AUTH-1").glob("*.json"))
        events_file = mirror_files[0]
        events_file.write_text("{corrupted-json\n")
        corrupt_out = json.loads(self.cli("history", "--json", expected_code=EXIT_CORRUPTED).stdout)
        self.assertEqual(corrupt_out["exit_code"], EXIT_CORRUPTED)

        # 12. Unknown task returns EXIT_INVALID_ARGS (4)
        self.cli("task", "show", "NOPE-99", expected_code=EXIT_INVALID_ARGS)


    def test_read_only_preview_and_first_handoff(self) -> None:
        original = b"# Project rules\r\nPreserve all text.  \r\n"
        agents = self.repo / "AGENTS.md"
        agents.write_bytes(original)
        preview = json.loads(self.cli("init", "--preview", "--json").stdout)
        self.assertEqual(preview["projects"], ["Python"])
        self.assertIn("codex/paseo", preview["host_hints"])
        self.assertFalse((self.repo / ".devstatus").exists())
        self.assertFalse((self.repo / ".git/devstatus").exists())
        self.assertEqual(agents.read_bytes(), original)
        self.cli("init", "--team", "--host", "paseo")
        installed = agents.read_bytes()
        self.assertTrue(installed.startswith(original))
        self.assertIn(b"devstatus propose", installed)
        self.cli("init", "--team", "--host", "codex")
        self.assertEqual(agents.read_bytes(), installed)
        empty = json.loads(self.cli("brief", "--json").stdout)
        self.assertFalse(empty["can_continue"])
        self.assertEqual(empty["allowed_actions"], ["read"])
        self.assertEqual(empty["status"], "NO_TASKS")

    def test_proposal_selects_local_check_without_authorizing_work(self) -> None:
        import shlex

        self.cli("init")
        (self.repo / "tests/test_tokens.py").write_text("import unittest\n")
        (self.repo / "unrelated.md").write_text("pre-existing edits")
        with patch.dict("os.environ", DEVSTATUS_AGENT="1"):
            result = self.cli("propose", "Repair user's tokens", "src/auth/tokens.py", "--id", "T-3", "--json")
            proposal = json.loads(result.stdout)
            self.assertEqual(proposal["scope"], ["src/auth/tokens.py"])
            self.assertEqual(proposal["verify_inputs"], ["tests/test_tokens.py"])
            self.assertFalse(proposal["authorized"])
            self.assertIn("unittest discover -s tests -p test_tokens.py", proposal["verify_cmd"])
            args = shlex.split(proposal["owner_command"])[1:]
            self.cli(*args, expected_code=EXIT_BLOCKED)
        self.assertFalse((self.repo / ".devstatus/tasks/T-3").exists())
        self.cli(*args)
        self.assertIn("Repair user's tokens", self.cli("brief").stdout)
        self.cli("guard", "--write", "tests/test_tokens.py", expected_code=EXIT_BLOCKED)

    def test_proposal_does_not_execute_scripts_or_guess_unrelated_scope(self) -> None:
        self.cli("init")
        web = self.repo / "packages/ui"
        web.mkdir(parents=True)
        (web / "package.json").write_text(json.dumps({"scripts": {
            "test": "touch ran-package", "test:chart": "node check-chart.js"}}))
        (web / "check-chart.js").write_text("throw Error()")
        (self.repo / "package.json").write_text('{"scripts":{"test":"touch ran-root"}}')
        proposal = json.loads(self.cli("propose", "Repair UI", "packages/ui/check-chart.js", "--json").stdout)
        self.assertEqual(proposal["verify_cmd"], "npm --prefix packages/ui run test:chart")
        self.assertEqual(proposal["verify_inputs"], ["packages/ui/package.json"])
        self.assertFalse((web / "ran-package").exists())
        self.assertFalse((self.repo / "ran-root").exists())
        for paths in ([], ["README.md"], ["packages/ui/check-chart.js", "docs/spec.md"]):
            data = json.loads(self.cli("propose", "Review", *paths, "--json").stdout)
            self.assertIsNone(data["owner_command"])
        (self.repo / "linked").symlink_to(self.repo.parent, target_is_directory=True)
        for invalid in ("../escape.py", ".git/config", ".devstatus/config.json", "**", ".env", "linked/outside"):
            self.cli("propose", "Review", invalid, expected_code=EXIT_INVALID_ARGS)


    def _run_connected_hook(self, hooks: dict, event: str, session: str = "private-session", **fields: object) -> dict:
        payload = dict(cwd=str(self.repo), session_id=session, hook_event_name=event)
        payload.update(fields)
        command = hooks[event][0]["hooks"][0]["command"]
        result = subprocess.run(command, input=json.dumps(payload), env=dict(os.environ, DEVSTATUS_AGENT="1"),
                                shell=True, cwd=self.repo, timeout=15, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("private-", result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout else {}

    def test_connect_fresh_session_uses_current_evidence_and_no_transcript(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Rotate tokens", "--scope", "src/auth/**", "--verify-cmd", "true")
        self.cli("log", "--decision", "Maintain token format", "--object", "API", "--evidence", "Contract v2")
        self.cli("log", "--limit", "merge", "No merge")
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "EC-01=Rotate once")
        self.cli("acceptance", "plan", "T", "--by", "dev", "--check", "EC-01.unit=python3 tests/test_tokens.py")
        self.cli("acceptance", "review", "T", "--by", "peer")
        self.cli("verify")
        hooks = json.loads(self.cli("connect").stdout)["hooks"]
        self.assertNotIn("PostToolUseFailure", hooks)
        start = self._run_connected_hook(hooks, "SessionStart", prompt="private-prompt")["hookSpecificOutput"]
        self.assertEqual(start["hookEventName"], "SessionStart")
        self.assertIn("PASS / MATCH", start["additionalContext"])
        self.assertEqual(self._run_connected_hook(hooks, "UserPromptSubmit", prompt="private-next"), {})
        attempt = dict(tool_name="Bash", tool_use_id="private-op", tool_input=dict(command="python3 tests/test_tokens.py"))
        self.assertFalse(self._run_connected_hook(hooks, "PreToolUse", **attempt))
        self.assertFalse(self._run_connected_hook(hooks, "PostToolUse", **attempt,
                                                  tool_response={"exit_code": 7, "stdout": "private-output"}))
        self.assertFalse(self._run_connected_hook(hooks, "Stop", last_assistant_message="Decision: use unittest"))
        self._run_connected_hook(hooks, "PreToolUse", tool_name="Bash", tool_use_id="pending",
                                 tool_input={"command": "git diff -- private-path"})
        (self.repo / "src/auth/tokens.py").write_text("pending change")
        self.cli("acceptance", "update", "T", "--by", "owner", "--criterion", "EC-01=Rotate twice")
        before = {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        fresh = self._run_connected_hook(hooks, "SessionStart", "fresh")["hookSpecificOutput"]["additionalContext"]
        for item in ("Rotate tokens", "Contract v2", "No merge", "NOT_GRANTED", "EC-01 v2", "Rotate twice",
                     "NOT_ACCEPTED", "earlier plan", "FAILED exit 7", "candidate, unconfirmed", "Pending now",
                     "src/auth/tokens.py", "completion unknown", "Next step:", "acceptance show T"):
            self.assertIn(item, fresh)
        self.assertNotIn("PASS / MATCH", fresh)
        self.assertEqual(before, {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()})
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        events = json.loads(self.cli("capture", "T", "--show").stdout)["events"]
        self.assertEqual(len(events), 4)
        self.assertIn("started_at", events[0])
        self.assertEqual(events[0]["criteria"], ["EC-01"])
        for path in self.state.rglob("*.json"):
            self.assertNotIn("private-", path.read_text())

    def test_connect_does_not_follow_new_task_branch_or_round_and_obeys_pause(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Selected task", "--scope", "src/auth/**")
        self.cli("task", "new", "U", "Other task", "--scope", "docs/**")
        self.cli("connect", expected_code=EXIT_INVALID_ARGS)
        hooks = json.loads(self.cli("connect", "T", "--host", "cc").stdout)["hooks"]
        self.assertFalse(self._run_connected_hook(hooks, "SessionStart", cwd="/"))
        self._run_connected_hook(hooks, "SessionStart")
        self._run_connected_hook(hooks, "PostToolUseFailure", tool_name="Bash", tool_input={"command": "git diff"})
        self.cli("task", "pause", "T", "-r", "Wait for owner")
        pause = self._run_connected_hook(hooks, "UserPromptSubmit")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("PAUSED", pause)
        self.assertIn("Wait for owner", pause)
        portable = json.loads(self.cli("resume", "T", "--json").stdout)
        self.assertEqual((portable["worktree"], portable["branch"]), (str(self.repo), "main"))
        self.assertFalse(portable["can_continue"])
        self.assertEqual(portable["execution"], "NOT_GRANTED")
        self.assertEqual(portable["blockers"][0]["code"], "TASK_PAUSED")
        self.assertIn("Wait for owner", portable["next_step"])
        self.assertIn("TASK_PAUSED", self._run_connected_hook(hooks, "Stop")["systemMessage"])
        self.assertEqual(len(json.loads(self.cli("capture", "T", "--show").stdout)["events"]), 1)
        self.assertFalse(json.loads(self.cli("capture", "U", "--show").stdout)["events"])
        self.cli("task", "resume", "T")
        self.cli("task", "close", "T")
        self.cli("task", "reopen", "T")
        self.assertIn("CAPTURE_MOVED", str(self._run_connected_hook(hooks, "SessionStart")))
        subprocess.run(["git", "switch", "-qc", "other"], cwd=self.repo, check=True)
        self.cli("init")
        self.cli("task", "new", "T", "Different task")
        self.assertIn("CAPTURE_MOVED", str(self._run_connected_hook(hooks, "SessionStart")))
        self._run_connected_hook(hooks, "Stop")
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])

    def test_connect_pending_work_without_capture_and_busy_handoff(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Recover", "--scope", "src/auth/**")
        hooks = json.loads(self.cli("connect").stdout)["hooks"]
        (self.repo / "src/auth/tokens.py").write_text("pending")
        (self.repo / "src/auth/.env.local").write_text("private-data")
        (self.repo / "src/billing/invoice.py").write_text("out of scope")
        text = self._run_connected_hook(hooks, "SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Pending now (sample, author unknown): src/auth/tokens.py", text)
        self.assertNotIn(".env.local", text)
        self.assertNotIn("invoice", text)
        for index in range(12):
            self.cli("log", "Archived attempt " + str(index) + " " + "a" * 2500)
        self._run_connected_hook(hooks, "PostToolUse", tool_name="Bash", tool_input={"command": "git diff"},
                                 tool_response={"exit_code": 1})
        packet = json.loads(self.cli("handoff").stdout)
        self.assertGreater(packet["context_budget"]["dropped_events"], 0)
        self.assertLessEqual(len(json.dumps(packet, separators=(",", ":")).encode()), 32768)
        self.assertIn("FAILED exit 1", self.cli("resume").stdout)

    def test_capture_mid_turn_is_redacted_scoped_and_non_authoritative(self) -> None:
        protected = {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        self.cli("init")
        self.cli("task", "new", "T", "Rotate", "--scope", "src/auth/**", "--verify-cmd", "true")
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "EC-01=Rotate once")
        self.cli("acceptance", "plan", "T", "--by", "dev", "--check", "EC-01.unit=python3 tests/test_tokens.py")
        self.cli("acceptance", "review", "T", "--by", "peer")
        self.cli("log", "--limit", "merge", "No merge")
        self.cli("log", "--decision", "Keep the contract", "--object", "API")
        previous = json.loads(self.cli("history", "T", "--json").stdout)
        header = {"type": "thread.started", "thread_id": "sensitive-123"}
        attempt = {"id": "c", "type": "command_execution", "command": "python3 tests/test_tokens.py"}
        edit = {"id": "write", "type": "file_change", "status": "completed", "changes": [
            {"path": "src/auth/tokens.py"}, {"path": "src/billing/invoice.py"}, {"path": "../sensitive-123"},
            {"path": "src/auth/.env.local"}]}
        records = [header, {"type": "item.started", "item": attempt},
                   {"type": "item.completed", "item": dict(attempt, exit_code=1, aggregated_output="sensitive-123")},
                   {"type": "item.completed", "item": edit},
                   {"type": "item.completed", "item": {"id": "a", "type": "agent_message",
                    "text": "Decision: use unittest for EC-01.\nsensitive-123", "accepted": True, "actor": "owner"}},
                   {"type": "item.started", "item": dict(attempt, id="later", command="git diff sensitive-123")}]
        data = "\n".join(json.dumps(r) for r in records)
        self.cli("capture", "T", stdin_text=data)
        self.assertEqual(json.loads(self.cli("capture", "T", stdin_text=data).stdout)["recorded"], 0)
        output = self.cli("capture", "T", "--show").stdout
        self.assertNotIn("sensitive-123", output)
        self.assertNotIn(".env.local", output)
        self.assertNotIn("invoice", output)
        failed, changed, decision, unfinished = json.loads(output)["events"]
        self.assertEqual((failed["criteria"], failed["outcome"]), (["EC-01"], "FAILED"))
        self.assertEqual(changed["path"], "src/auth/tokens.py")
        self.assertEqual(decision["topic"], "Use unittest")
        self.assertEqual(unfinished["outcome"], "STARTED")
        self.assertEqual(previous, json.loads(self.cli("history", "T", "--json").stdout))
        self.assertEqual(protected, {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()})
        (self.repo / "src/auth/tokens.py").write_text("changed")
        brief = self.cli("resume").stdout
        for part in ("completion unknown", "Pending now", "candidate, unconfirmed", "No merge",
                     "Keep the contract", "NOT_ACCEPTED", "EC-01", "FAILED exit 1"):
            self.assertIn(part, brief)
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        self.cli("guard", "--action", "merge", expected_code=EXIT_BLOCKED)
        self.cli("acceptance", "update", "T", "--by", "owner", "--criterion", "EC-01=Rotate twice")
        self.assertIn("earlier plan", self.cli("resume").stdout)

    def _paseo_trial(self) -> str:
        self.cli("init")
        self.cli("task", "new", "T", "Rotate", "--scope", "src/auth/**", "--verify-cmd", "true")
        agent = "ae4cfcea-e853-44dc-a775-765d4e12b313"
        binary = self.repo.parent / "paseo"
        binary.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
agent = os.environ["TRIAL_AGENT"]
assert sys.argv[1:3] == ["--json", "agent"]
if sys.argv[3] == "inspect":
    assert sys.argv[4:] == [agent]
    print(json.dumps(dict(Id=agent, Provider="codex-remote", Archived=False,
                          Cwd=os.getcwd()) | json.loads(os.environ.get("TRIAL_INFO", "{}"))))
else:
    assert sys.argv[3:-1] == ["logs", agent, "--follow", "--tail", "0", "--filter", "tools", "--since"]
    assert sys.argv[-1].endswith("Z")
    Path(__file__).with_suffix(".subscribed").touch()
    if "TRIAL_HISTORY" in os.environ:
        print(os.environ["TRIAL_HISTORY"], flush=True)
    print("--- Following logs (no history; Ctrl+C to stop) ---", file=sys.stderr)
    for event in json.loads(os.environ["TRIAL_EVENTS"]):
        print(json.dumps(event), flush=True)
    if "TRIAL_LIVE" in os.environ:
        gate = Path(os.environ["TRIAL_LIVE"])
        gate.with_suffix(".pid").write_text(str(os.getpid()))
        while not gate.exists():
            time.sleep(0.02)
        print(gate.read_text(), flush=True)
        time.sleep(15)
    if "TRIAL_EOF" not in os.environ:
        print("[Reconnected; private-debug-text]", file=sys.stderr)
""", encoding="utf-8")
        binary.chmod(0o700)
        env = patch.dict(os.environ, PATH=str(binary.parent) + os.pathsep + os.environ["PATH"],
                         TRIAL_AGENT=agent, TRIAL_EVENTS="[]")
        env.start()
        self.addCleanup(env.stop)
        return agent

    def test_paseo_live_tools_survive_gap_without_history_or_authority(self) -> None:
        protected = {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()}
        agent = self._paseo_trial()
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "EC-01=Rotate once")
        self.cli("acceptance", "plan", "T", "--by", "dev", "--check", "EC-01.unit=python3 tests/test_tokens.py")
        self.cli("acceptance", "review", "T", "--by", "peer")
        shell = dict(type="shell", cwd=str(self.repo), command="python3 tests/test_tokens.py")
        call = dict(type="tool_call", callId="private-id", name="shell", status="running", detail=shell)
        done = dict(call, status="completed", detail=dict(shell, exitCode=7, output="private-output"))
        edit = dict(type="tool_call", callId="edit", name="apply_patch", status="completed",
                    detail=dict(type="edit", filePath="src/auth/tokens.py", unifiedDiff="private-patch"))
        events = [call, call, done, done, dict(type="assistant_message", text="Decision: use pytest"),
                  dict(call, callId="unknown", name="custom"), edit,
                  dict(edit, callId="other", detail=dict(type="edit", filePath="src/billing/invoice.py")),
                  dict(edit, callId="hidden", detail=dict(type="edit", filePath="src/auth/.env")),
                  dict(done, callId="later", detail=dict(shell, command="git status", exitCode=0)),
                  dict(done, callId="no-code", detail=dict(shell, command="python3 private-script")),
                  dict(call, callId="last", detail=dict(shell, command="git diff"))]
        with patch.dict(os.environ, TRIAL_EVENTS=json.dumps(events)):
            result = self.cli("capture", "T", "--paseo", agent, expected_code=EXIT_RETRYABLE)
        self.assertIn("PASEO_GAP", result.stderr)
        output = self.cli("capture", "T", "--show").stdout
        for token in ("private-", agent, ".env", "invoice.py", "pytest", "git status"):
            self.assertNotIn(token, output + result.stderr + result.stdout)
        data = json.loads(output)
        self.assertEqual(data["authority"], "NONE")
        rows = data["events"]
        self.assertTrue(all(r["source"] == "paseo" for r in rows))
        self.assertEqual([r["outcome"] for r in rows], ["FAILED", "SUCCEEDED", "SUCCEEDED", "UNKNOWN", "STARTED", "UNKNOWN"])
        self.assertEqual(rows[0]["exit_code"], 7)
        self.assertIn("started_at", rows[0])
        self.assertEqual(rows[0]["criteria"], ["EC-01"])
        self.assertEqual(rows[1]["path"], "src/auth/tokens.py")
        self.assertEqual(rows[-1]["kind"], "gap")
        brief = self.cli("resume", "T").stdout
        for item in ("FAILED exit 7", "Capture gap:", "completion unknown"):
            self.assertIn(item, brief)
        self.cli("guard", "--stop", "-t", "T", expected_code=EXIT_BLOCKED)
        self.assertEqual(protected, {p: p.read_bytes() for p in self.repo.rglob("*") if p.is_file()})

    def test_paseo_requires_exact_owner_subscription_before_reading_tools(self) -> None:
        agent = self._paseo_trial()
        cmd = ("capture", "T", "--paseo", agent)
        with patch.dict(os.environ, DEVSTATUS_AGENT="1"):
            self.cli(*cmd, expected_code=EXIT_BLOCKED)
        self.cli(*cmd[:-1], agent[:8], expected_code=EXIT_INVALID_ARGS)
        for info in ({"Cwd": "/"}, {"Id": "other"}, {"Archived": True}, {"Provider": "unknown"}):
            with self.subTest(info=info), patch.dict(os.environ, TRIAL_INFO=json.dumps(info)):
                self.cli(*cmd, expected_code=EXIT_BLOCKED)
        self.assertFalse((self.repo.parent / "paseo.subscribed").exists())
        wrong = dict(type="tool_call", callId="a", name="shell", status="completed",
                     detail=dict(type="shell", command="private-tool", cwd="/", exitCode=1))
        with patch.dict(os.environ, TRIAL_EVENTS=json.dumps([wrong])):
            self.cli(*cmd, expected_code=EXIT_BLOCKED)
        self.assertTrue((self.repo.parent / "paseo.subscribed").is_file())
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])

    def test_paseo_refuses_history_and_marks_an_unexpected_eof(self) -> None:
        agent = self._paseo_trial()
        cmd = ("capture", "T", "--paseo", agent)
        history = dict(type="tool_call", name="shell", status="completed", callId="prior",
                       detail=dict(type="shell", cwd=str(self.repo), command="git status", exitCode=0))
        with patch.dict(os.environ, TRIAL_HISTORY=json.dumps(history)):
            self.assertIn("PASEO_GAP", self.cli(*cmd, expected_code=EXIT_RETRYABLE).stderr)
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])
        with patch.dict(os.environ, TRIAL_EOF="1"):
            self.assertIn("PASEO_STOPPED", self.cli(*cmd, expected_code=EXIT_RETRYABLE).stderr)
        self.assertIn("Capture gap:", self.cli("resume", "T").stdout)
        self.cli("capture", "T", "--clear")
        self.assertNotIn("Capture gap:", self.cli("resume", "T").stdout)

    def _paseo_two_turns(self, *, pause: bool) -> None:
        agent = self._paseo_trial()
        gate = self.repo.parent / "next-event"
        call = dict(type="tool_call", name="shell", status="failed", callId="first",
                    detail=dict(type="shell", cwd=str(self.repo), command="python3 check.py", exitCode=7))
        env = dict(os.environ, TRIAL_LIVE=str(gate), TRIAL_EVENTS=json.dumps([call]))
        cmd = [sys.executable, CLI, "-C", str(self.repo), "capture", "T", "--paseo", agent]
        with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                def await_events(count: int) -> None:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            self.fail(str(proc.communicate()))
                        if len(json.loads(self.cli("capture", "T", "--show").stdout)["events"]) == count:
                            return
                    self.fail("Timed out waiting for the follower")

                await_events(1)
                if pause:
                    self.cli("task", "pause", "T", "-r", "hold")
                else:
                    (self.repo / "src/auth/tokens.py").write_text("pending change")
                event = dict(call, status="completed", callId="second",
                             detail=dict(call["detail"], command="git status", exitCode=0))
                gate.with_suffix(".tmp").write_text(json.dumps(event))
                gate.with_suffix(".tmp").replace(gate)
                if not pause:
                    await_events(2)
                    proc.send_signal(signal.SIGINT)
                output, err = proc.communicate(timeout=10)
                self.assertIn("Following new Paseo tools", err)
                if pause:
                    self.assertEqual(proc.returncode, EXIT_BLOCKED, err)
                    self.assertIn("TASK_PAUSED", err)
                else:
                    self.assertEqual(proc.returncode, EXIT_OK, err)
                    self.assertTrue(json.loads(output)["stopped"])
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(gate.with_suffix(".pid").read_text()), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
        events = json.loads(self.cli("capture", "T", "--show").stdout)["events"]
        self.assertEqual([r["outcome"] for r in events], ["FAILED"] if pause else ["FAILED", "SUCCEEDED"])
        if not pause:
            with patch.dict(os.environ, DEVSTATUS_AGENT="1"):
                brief = self.cli("resume", "T").stdout
                for item in ("FAILED exit 7", "SUCCEEDED exit 0", "src/auth/tokens.py", "NOT_GRANTED"):
                    self.assertIn(item, brief)
                self.assertNotIn("Capture gap:", brief)
                self.cli("guard", "--stop", "-t", "T", expected_code=EXIT_BLOCKED)

    def test_paseo_follows_multiple_turns_until_explicit_stop(self) -> None:
        self._paseo_two_turns(pause=False)

    def test_paseo_checks_task_pause_between_turns(self) -> None:
        self._paseo_two_turns(pause=True)

    def test_capture_hook_authorization_and_receipt_independence(self) -> None:
        self.cli("init", "--team")
        self.cli("task", "new", "T", "Rotate", "--scope", "src/auth/**", "--verify-cmd", "true")
        self.cli("verify")
        receipt = self.repo / ".devstatus/tasks/T/receipt.json"
        original = receipt.read_bytes()
        hook = {"hook_event_name": "PostToolUseFailure", "session_id": "user-private",
                "cwd": str(self.repo), "tool_name": "Bash", "tool_use_id": "job",
                "tool_input": {"command": "python3 secret.py"}, "error": "private"}
        cmd = ("capture", "T", "--hook")
        self.cli(*cmd, stdin_text=json.dumps(dict(hook, cwd="/")), expected_code=EXIT_BLOCKED)
        self.assertEqual(self.cli(*cmd, stdin_text=json.dumps(hook)).stdout, "")
        self.cli(*cmd, stdin_text=json.dumps(hook))
        event, = json.loads(self.cli("capture", "T", "--show").stdout)["events"]
        self.assertEqual(event["outcome"], "FAILED")
        self.assertEqual(event["receipt"], json.loads(self.cli("acceptance", "show", "T").stdout)["evaluations"][0]["receipt_id"])
        self.assertEqual(receipt.read_bytes(), original)
        self.cli("guard", "--stop")
        self.cli("task", "pause", "T", "-r", "Review")
        self.cli(*cmd, stdin_text=json.dumps(hook), expected_code=EXIT_BLOCKED)
        with patch.dict(os.environ, DEVSTATUS_AGENT="1"):
            self.cli("capture", "T", "--clear", expected_code=EXIT_BLOCKED)
        self.cli("capture", "T", "--clear")
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])
        self.assertIn("PAUSED", self.cli("resume", "T").stdout)

    def test_capture_retention_and_failure_survive_an_interrupted_session(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Capture local observations", "--scope", "src/**")
        (self.repo / "src/.env.private").write_text("private")
        (self.repo / "src/value.py").write_text("v=1")
        events = [
            {"type": "thread.started", "thread_id": "test"},
            {"type": "item.completed", "item": {"type": "file_change", "id": "edit",
             "changes": [{"path": f"src/file-{i}"} for i in range(64)]}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "python3 check.py",
                                                "id": "check", "exit_code": 17}},
            {"type": "turn.failed"},
        ]
        self.cli("capture", "T", stdin_text="\n".join(json.dumps(e) for e in events))
        saved = json.loads(self.cli("capture", "T", "--show").stdout)["events"]
        self.assertEqual(len(saved), 64)
        self.assertEqual(saved[0]["path"], "src/file-2")
        brief = self.cli("resume").stdout
        self.assertNotIn(".env.private", brief)
        self.assertIn("src/value.py", brief)
        self.assertIn("FAILED exit 17", brief)
        self.cli("task", "close", "T")
        self.cli("task", "reopen", "T")
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])

    def test_capture_rejects_invalid_stream_and_keeps_prior_events(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Inspect")
        chunk = '{"type":"thread.started","thread_id":"token"}\n{"type":"turn.started"}\n'
        result = self.cli("capture", "T", stdin_text=chunk + '{"hiddensecret":broken}',
                          expected_code=EXIT_INVALID_ARGS)
        self.assertNotIn("hiddensecret", result.stderr)
        self.assertIn("STARTED", self.cli("capture", "T", "--show").stdout)
        subprocess.run(["git", "switch", "-qc", "other"], cwd=self.repo, check=True)
        self.cli("init")
        self.cli("task", "new", "T", "Different")
        self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])

    def test_run_history_keeps_the_original_standard_separate_from_current_evaluation(self) -> None:
        self.cli("init")
        self.cli("task", "new", "LOGIN", "Throttle logins", "--scope", "threshold", "--verify-cmd", "test -f threshold")
        (self.repo / "threshold").write_text("5")
        (self.repo / "check.py").write_text("from pathlib import Path\nassert Path('threshold').read_text() == '5'\n")
        self.cli("acceptance", "define", "LOGIN", "--by", "owner", "--criterion", "limit=Lock after five attempts")
        self.cli("acceptance", "plan", "LOGIN", "--by", "writer", "--check", "limit.n=python3 check.py")
        self.cli("acceptance", "review", "LOGIN", "--by", "peer")
        with patch.dict(os.environ, DEVSTATUS_AGENT="1"):
            self.cli("verify")
        self.cli("acceptance", "update", "LOGIN", "--by", "owner", "--criterion", "limit=Lock after three attempts")
        brief = self.cli("resume").stdout
        self.assertIn("Lock after three attempts", brief)
        self.assertIn("NOT_ACCEPTED", brief)
        self.assertNotIn("Lock after five attempts", brief)
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        self.cli("verify", expected_code=EXIT_BLOCKED)
        report = json.loads(self.cli("acceptance", "show", "LOGIN").stdout)
        self.assertFalse(report["status"]["accepted"])
        self.assertEqual(report["status"]["criteria"]["limit"]["revision"], 2)
        latest, first = report["evaluations"]
        self.assertEqual(first["recorded_evaluation"]["criteria"]["limit"], {"revision": 1, "status": "PASS"})
        self.assertTrue(first["observed"]["agent_session"])
        self.assertEqual(first["observed"]["pending_paths"], ["threshold"])
        self.assertEqual(first["checks"][0]["id"], "limit.n")
        self.assertEqual(first["verification_outcome"], "PASS")
        self.assertNotEqual(first["plan_revision"], latest["plan_revision"])
        self.assertEqual(latest["verification_outcome"], "BLOCKED")
        self.assertEqual(latest["checks"], [])
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)

    def test_large_criteria_can_be_inspected_without_overflowing_the_handoff(self) -> None:
        self.cli("init")
        self.cli("task", "new", "T", "Check the complete requirements")
        self.cli("acceptance", "define", "T", "--by", "owner", "--criterion", "wide=" + "long " * 8000)
        response = self.cli("handoff").stdout
        self.assertLess(len(response.encode()), 32768)
        self.assertEqual(json.loads(response)["verification"]["acceptance"]["criteria_count"], 1)
        self.assertIn("acceptance show T", self.cli("brief").stdout)
        full = json.loads(self.cli("acceptance", "show", "T").stdout)
        self.assertEqual(len(full["status"]["criteria"]["wide"]["text"]), 39999)
        self.assertEqual(full["evaluations"], [])

    def test_personal_lifecycle_preserves_every_project_and_git_file(self) -> None:
        import hashlib

        def inventory() -> dict:
            return {
                str(p.relative_to(self.repo)): (p.stat().st_mode, p.stat().st_mtime_ns,
                    hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None)
                for p in self.repo.rglob("*")
            }

        (self.repo / "AGENTS.md").write_bytes(b"# Company\r\nNo publication.\r\n")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/settings.json").write_text("{}")
        (self.repo / ".gitignore").write_text("ignored.local\n")
        (self.repo / "ignored.local").write_text("keep")
        before = inventory()
        for host in ("paseo", "codex", "cc", "hermes"):
            self.cli("init", "--host", host, expected_code=EXIT_INVALID_ARGS)
        self.assertFalse(self.state.exists())
        result = json.loads(self.cli("init", "--json").stdout)
        self.assertEqual(result["mode"], "personal")
        self.assertTrue(result["created"])
        self.assertFalse(json.loads(self.cli("init", "--json").stdout)["created"])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertIn(self.state, Path(result["contract_dir"]).parents)
        self.cli("resume", expected_code=EXIT_BLOCKED)
        self.cli("task", "new", "AUTH-1", "Rotate tokens", "--scope", "src/auth/tokens.py",
                 "--verify-input", "tests/test_tokens.py", "--verify-cmd", f"{sys.executable} tests/test_tokens.py",
                 "--require-spec", "spec", "--claim")
        self.cli("spec", "adopt", "docs/spec.md")
        self.cli("log", "--limit", "merge", "Review pending")
        with patch.dict(os.environ, DEVSTATUS_AGENT="1"):
            self.cli("log", "--decision", "Keep token format", "--object", "token", "--evidence", "spec v1")
            self.cli("log", "Need another case", "--next", "Check expiry")
            report = json.loads(self.cli("verify", "--json").stdout)
            self.assertEqual(report["status"], "VALID_PASS")
            self.assertEqual(report["receipt"]["snapshot_policy"], "disabled")
            self.assertIsNone(report["receipt"]["last_green"])
            self.cli("history")
            self.cli("search", "token")
            resume = json.loads(self.cli("resume", "--json").stdout)
            self.assertEqual(resume["mode"], "personal")
            for part in ("Rotate tokens", "Keep token format", "spec v1", "Review pending",
                         "PASS / MATCH", "Check expiry", "NOT_GRANTED"):
                self.assertIn(part, resume["brief"])
            self.cli("guard", "--action", "merge", expected_code=EXIT_BLOCKED)
            self.cli("guard", "--write", "tests/test_tokens.py", expected_code=EXIT_BLOCKED)
        for cmd in (("diff",), ("rewind",), ("rewind", "--yes"), ("ci", "--no-run"),
                    ("impact", "show"), ("verify", "--base", "HEAD")):
            self.assertIn("TEAM_ONLY", self.cli(*cmd, expected_code=EXIT_BLOCKED).stderr)
        self.assertEqual(inventory(), before)
        (self.repo / "docs/spec.md").write_text("# Different requirement")
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        self.assertIn("SPEC_DRIFT", self.cli("resume").stdout)
        self.cli("task", "pause", "-r", "Owner review")
        self.assertFalse(json.loads(self.cli("resume", "--json").stdout)["can_continue"])

    def test_personal_branch_worktree_and_clone_cannot_inherit_another_grant(self) -> None:
        def git(*args: str) -> None:
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

        self.cli("init")
        self.cli("task", "new", "T", "Private fix", "--scope", "src/**", "--verify-cmd", "true")
        self.cli("log", "private note", "--next", "Check token expiry")
        self.cli("capture", "T", stdin_text='{"type":"thread.started","thread_id":"work"}\n{"type":"turn.started"}')
        self.cli("verify")
        git("checkout", "-qb", "another")
        self.cli("brief", expected_code=EXIT_INVALID_ARGS)
        self.cli("init")
        self.assertIn("NO_TASKS", self.cli("brief", "--json").stdout)
        git("checkout", "-q", "main")
        self.assertIn("Check token expiry", self.cli("brief").stdout)
        original = self.repo
        linked = self.state.parent / "linked"
        clone = self.state.parent / "clone"
        git("worktree", "add", "-q", "-b", "linked", str(linked))
        git("clone", "--quiet", "--no-local", str(original), str(clone))
        for other in (linked, clone):
            self.repo = other
            self.cli("init")
            self.assertIn("NO_TASKS", self.cli("brief", "--json").stdout)
            self.cli("task", "new", "T", "Independent", "--scope", "src/**", "--verify-cmd", "true")
            self.assertNotIn("private note", self.cli("brief").stdout)
            self.assertFalse(json.loads(self.cli("capture", "T", "--show").stdout)["events"])
            self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        self.repo = original
        self.assertIn("completion unknown", self.cli("brief").stdout)
        self.cli("guard", "--stop")
        (self.repo / "src/auth/tokens.py").write_text("changed")
        self.assertIn("PASS / STALE", self.cli("resume").stdout)
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)

    def test_nested_checkout_only_inherits_registered_team(self) -> None:
        parent = self.repo
        git_init_sample(parent / "child", {"example.py": "pass\n"})
        git_init_sample(parent / "member", {"example.py": "pass\n"})
        self.cli("init", "--team", "--repo", "api=member")
        self.cli("task", "new", "P", "Team task", "--scope", "api:example.py")
        self.repo = parent / "member"
        self.assertEqual(json.loads(self.cli("init", "--json").stdout)["mode"], "team")
        self.assertIn("Team task", self.cli("brief").stdout)
        self.repo = parent / "child"
        self.assertEqual(json.loads(self.cli("init", "--json").stdout)["mode"], "personal")
        self.assertIn("NO_TASKS", self.cli("brief", "--json").stdout)
        (self.repo / ".devstatus").symlink_to(parent / ".devstatus", target_is_directory=True)
        self.assertIn("UNSAFE_TEAM_LINK", self.cli("resume", expected_code=EXIT_BLOCKED).stderr)

    def test_personal_no_implicit_promotion_or_linked_state(self) -> None:
        with patch.dict(os.environ, DEVSTATUS_HOME=str(self.repo / ".tmp")):
            self.cli("init", expected_code=EXIT_BLOCKED)
            self.assertFalse((self.repo / ".tmp").exists())
        private = json.loads(self.cli("init", "--json").stdout)
        self.cli("task", "new", "T", "Personal")
        self.cli("log", "private data")
        self.cli("verify", "--", "true")
        link = Path(private["runtime_dir"]) / "redirect"
        link.symlink_to(self.repo, target_is_directory=True)
        self.cli("brief", expected_code=EXIT_BLOCKED)
        link.unlink()
        self.cli("init", "--team")
        self.assertEqual(json.loads(self.cli("init", "--json").stdout)["mode"], "team")
        self.assertIn("NO_TASKS", self.cli("brief", "--json").stdout)
        self.cli("task", "new", "T", "Team", "--verify-cmd", "true")
        self.cli("guard", "--stop", expected_code=EXIT_BLOCKED)
        self.cli("task", "pause", "-r", "Team stop")
        self.cli("init")
        self.assertIn("Team stop", self.cli("brief").stdout)
        self.cli("guard", "--write", "src/auth/tokens.py", expected_code=EXIT_BLOCKED)
        self.assertNotIn("private data", self.cli("history").stdout)


if __name__ == "__main__":
    unittest.main()
