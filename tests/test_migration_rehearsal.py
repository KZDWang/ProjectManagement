"""Offline rehearsal. All writes land in independently initialized synthetic checkouts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import CLI, git_init_sample


class MigrationRehearsal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "DevStatus"
        self.target = self.root / "candidate"
        self.env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        self.binding = {"project": "devstatus", "change": "DS-01"}
        files = {"binding.json": json.dumps(self.binding), "repo": "#!/bin/sh\nexit 2\n", ".gitignore": ".local/\n"}
        git_init_sample(self.source, files, with_remote=False)
        git_init_sample(self.target, {"src/app": "new"}, with_remote=False)
        for repo in (self.source, self.target):
            self.git(repo, "remote", "add", "origin", "https://github.com/KZDWang/ProjectManagement.git")
        for key, value in {"core.hooksPath": ".git/devstatus-hooks", "protocol.allow": "never",
                           "protocol.https.allow": "never", "devstatus.root": str(self.source)}.items():
            self.git(self.source, "config", key, value)
        directory = self.source / ".git/devstatus-hooks"
        directory.mkdir()
        for hook in ("pre-commit", "pre-merge-commit", "prepare-commit-msg", "pre-push"):
            (directory / hook).write_text(files["repo"])
            (directory / hook).chmod(0o700)
        baseline = {k: [(self.source / k).stat().st_mode, hashlib.sha256(v.encode()).hexdigest()] for k, v in files.items()}
        (self.source / ".git/devstatus-files.json").write_text(json.dumps(baseline))
        (self.source / ".local").mkdir()
        self.old = self.source / ".local/DS-01.json"
        self.old.write_text(json.dumps(dict(self.binding, decision={"state": "PAUSED"})))

    def git(self, repo, *args):
        return subprocess.run(["git", *args], cwd=repo, env=self.env, check=True, capture_output=True)

    def call(self, repo, *args, code=0):
        p = subprocess.run([sys.executable, CLI, *args], env=self.env, cwd=repo, capture_output=True, text=True)
        self.assertEqual(p.returncode, code, (p.stdout, p.stderr))
        return p.stdout

    def migrate(self, action, *args, code=0):
        text = self.call(self.source, "migration", action, "--target", str(self.target), *args, code=code)
        return json.loads(text) if text else {}

    def test_original_untouched_and_candidate_stays_locked_on_return(self):
        before = self.old.read_bytes()
        config = (self.source / ".git/config").read_bytes()
        self.call(self.source, "init", code=2)
        plan = self.migrate("plan")
        self.migrate("stage", "--approve", "wrong", code=2)
        self.assertFalse((self.target / ".git/devstatus").exists())
        self.migrate("stage", "--approve", plan["approval"])
        self.assertTrue(self.migrate("audit")["backup_verified"])
        self.assertIn("PAUSED", self.call(self.target, "brief", "DS-01"))
        self.call(self.target, "task", "resume", "DS-01", code=2)
        self.call(self.target, "guard", "--write", "src/app", code=2)
        self.call(self.target, "guard", "--read", "../DevStatus/repo", code=2)
        p = subprocess.run(["git", "commit", "--allow-empty", "-m", "should fail"], cwd=self.target,
                           env=self.env, capture_output=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"migration rehearsal", p.stderr)
        self.assertEqual(self.git(self.target, "config", "protocol.allow").stdout.strip(), b"never")
        self.assertTrue(self.migrate("rollback")["original_verified"])
        self.call(self.target, "brief", "DS-01", code=2)
        self.assertEqual(self.old.read_bytes(), before)
        self.assertEqual((self.source / ".git/config").read_bytes(), config)

    def test_candidate_cannot_inherit_a_parent_workspace(self):
        plan = self.migrate("plan")
        self.call(self.root, "init", "--team", "--repo", "candidate=candidate")
        before = (self.target / ".git/config").read_bytes()
        self.migrate("plan", code=2)
        self.migrate("stage", "--approve", plan["approval"], code=2)
        self.assertFalse((self.root / ".devstatus/tasks/DS-01").exists())
        self.assertFalse((self.target / ".git/devstatus").exists())
        self.assertEqual((self.target / ".git/config").read_bytes(), before)

    def test_refuse_ownership_ambiguity_and_stale_plan(self):
        plan = self.migrate("plan")
        self.old.write_text(json.dumps(self.binding))
        self.migrate("stage", "--approve", plan["approval"], code=2)
        (self.source / ".git/devstatus-task.json").write_text("{}")
        self.migrate("plan", code=2)
        self.assertFalse((self.target / ".git/devstatus").exists())
