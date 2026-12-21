"""End-to-end subprocess tests exercising the `./devstatus` CLI across every subcommand and exit code."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Optional
import unittest

from helpers import CLI, git_init_sample
from devstatus import EXIT_BLOCKED, EXIT_CORRUPTED, EXIT_INVALID_ARGS, EXIT_OK, EXIT_RETRYABLE


class CliEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "demo-app"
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
        init_res = json.loads(self.cli("init", "--host", "cc,codex,hermes", "--json").stdout)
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
        self.cli("init", "--host", "paseo")
        installed = agents.read_bytes()
        self.assertTrue(installed.startswith(original))
        self.assertIn(b"devstatus propose", installed)
        self.cli("init", "--host", "codex")
        self.assertEqual(agents.read_bytes(), installed)
        empty = json.loads(self.cli("brief", "--json").stdout)
        self.assertFalse(empty["can_continue"])
        self.assertEqual(empty["allowed_actions"], ["read"])
        self.assertEqual(empty["status"], "NO_TASKS")

    def test_proposal_selects_local_check_without_authorizing_work(self) -> None:
        import shlex
        from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
