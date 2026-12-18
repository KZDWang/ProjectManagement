"""Offline isolation checks. Every Git mutation targets a disposable local fixture."""
import json
import io
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
import devstatus as ds
import portfolio
import portfolio_demo


class ReaderBoundary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=BASE, prefix=".test-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def test_external_paths_rejected_before_git_or_open(self):
        outside = str(BASE.parent / "unrelated-example")
        with patch.object(ds, "git", side_effect=AssertionError("Git called")), patch.object(
                os, "open", side_effect=AssertionError("file opened")):
            for bad in (outside, "../unrelated-example", ".git/config", str(BASE)):
                with self.subTest(path=bad), self.assertRaises(ValueError):
                    ds.location(bad)
            for bad in (outside, "../unrelated-example"):
                with self.assertRaises(ValueError):
                    portfolio.project_root(BASE, bad)
                with self.assertRaises(ValueError):
                    portfolio.query(Path(bad), "sample", "task")
                with self.assertRaises(ValueError):
                    portfolio_demo.create(Path(bad), BASE / "portfolio.json")

    def test_foreign_project_and_record_binding(self):
        for name in ("status", "devstatus.py", "projects.json", "binding.json"):
            shutil.copy2(BASE / name, self.base)
        ds.git(self.base, "init", "-q")
        path = self.base / "projects.json"
        self.assertEqual(subprocess.run([self.base / "status"], cwd=self.base,
                                        capture_output=True).returncode, 0)
        reasons = {"foreign": "foreign project registration", "adapter": "unknown change settings",
                   "record": "product binding changed", "root": "product binding changed"}
        for key, reason in reasons.items():
            obj = json.loads((BASE / "projects.json").read_bytes())
            project = obj["devstatus"]
            if key == "foreign":
                obj["unrelated"] = {}
            elif key == "root":
                project["repositories"]["tool"]["root"] = ".."
            else:
                project["changes"]["DS-01"]["records" if key == "record" else key] = "../outside"
            path.write_text(json.dumps(obj))
            proc = subprocess.run([self.base / "status"], cwd=self.base, capture_output=True)
            self.assertEqual(proc.returncode, 2, key)
            self.assertEqual(json.loads(proc.stdout)["error"], reason)

    def test_reader_never_opens_ancestors_of_product(self):
        source = self.base / "input"
        source.write_text("{}")
        op = os.open
        def scoped(path, *args, **kwargs):
            if Path(path) in BASE.parents:
                raise PermissionError("parent is search-only")
            return op(path, *args, **kwargs)
        with patch.object(os, "open", side_effect=scoped):
            self.assertEqual(ds.load(source)[0], {})
            link = self.base / "alias"
            link.symlink_to(source)
            with self.assertRaisesRegex(ValueError, "linked"):
                ds.load(link)

    def test_metadata_rejected_before_any_git_process(self):
        root = self.base / "fixture"
        portfolio_demo.init_repo(root, {})
        dot = root / ".git"
        config = {"root": str(root.relative_to(BASE))}
        ds.snapshot("r", config)
        self.assertEqual(ds.read_env()["GIT_NO_REPLACE_OBJECTS"], "1")
        for name, kind, reason in (
                ("refs/heads/marker", "link", "linked"), ("objects/aa", "link", "linked"),
                ("objects/pack/marker", "hard", "linked"), ("info/grafts", "file", "shared"),
                ("shallow", "file", "shared"), ("refs/replace/marker", "file", "replacement"),
                ("packed-refs", "file", "replacement")):
            with self.subTest(name=name):
                path = dot / name
                path.parent.mkdir(exist_ok=True, parents=True)
                if kind == "link":
                    path.symlink_to("missing-marker")
                elif kind == "hard":
                    os.link(dot / "HEAD", path)
                else:
                    path.write_text("0 refs/replace/marker\n")
                with patch.object(subprocess, "run", side_effect=AssertionError("Git started")):
                    with self.assertRaisesRegex(ValueError, reason):
                        ds.snapshot("r", config)
                path.unlink()
        ds.snapshot("r", config)

    def test_linked_input_and_shared_git_are_denied(self):
        example = self.base / "sample"
        example.mkdir()
        ds.git(example, "init", "-q")
        config = {"root": str(example.relative_to(BASE))}
        ds.snapshot("local", config)
        (example / "input").write_text("fixture")
        os.link(example / "input", self.base / "alias")
        with self.assertRaisesRegex(ValueError, "linked"):
            ds.snapshot("local", config)
        (self.base / "alias").unlink()
        alternates = example / ".git/objects/info/alternates"
        alternates.write_text("../outside\n")
        with self.assertRaisesRegex(ValueError, "shared"):
            ds.snapshot("local", config)
        alternates.unlink()
        original = (example / ".git/config").read_text()
        for block in ('[include]\n path = ../outside', '[remote "other"]\n url = invalid'):
            (example / ".git/config").write_text(original + "\n" + block + "\n")
            with self.assertRaisesRegex(ValueError, "external|foreign"):
                ds.snapshot("local", config)


class GitBoundary(unittest.TestCase):
    files = ("AGENTS.md", "repo", ".gitignore", "README.md")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=BASE, prefix=".test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "DevStatus"
        self.root.mkdir()
        self.env = {"HOME": temp.name, "LC_ALL": "C", "PATH": "/usr/bin:/bin",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        for name in self.files:
            shutil.copy2(BASE / name, self.root)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Offline Test")
        self.git("config", "user.email", "offline@example.invalid")
        self.git("remote", "add", "origin", ds.ORIGIN)
        self.cmd("./repo", "install")

    def cmd(self, *args, fail=None, data=None, env=None):
        proc = subprocess.run(args, cwd=self.root, capture_output=True, text=True,
                              input=data, env={**self.env, **(env or {})}, timeout=30)
        if fail is None:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0, args[0])
            self.assertIn(fail, proc.stderr)
        return proc.stdout.strip()

    def git(self, *args, **options):
        return self.cmd("/usr/bin/git", *args, **options)

    def initial(self):
        token = self.cmd("./repo", "begin", "initial", *self.files)
        self.git("add", "--", *self.files)
        self.cmd("./repo", "commit", token, self.git("write-tree"), "Initial fixture")
        self.cmd("./repo", "end", token)
        return self.git("rev-parse", "HEAD")

    def test_hook_and_reader_enforce_the_same_git_tree_checks(self):
        import inspect
        guard = runpy.run_path(str(self.root / "repo"))["check_git_tree"]
        self.assertEqual(inspect.getsource(guard), inspect.getsource(ds.check_git_tree))
        link = self.root / ".git/refs/heads/marker"
        link.symlink_to("missing-marker")
        self.cmd("./repo", "check", fail="linked or special Git metadata")
        link.unlink()
        self.cmd("./repo", "check")

    def test_local_policy_does_not_depend_on_global_pull_preferences(self):
        preferences = Path(self.env["HOME"]) / ".gitconfig"
        preferences.write_text("[pull]\n    ff = true\n")
        self.cmd("./repo", "check")
        preferences.write_text("[pull]\n    ff = only\n")
        self.git("config", "--local", "--unset", "pull.ff")
        self.cmd("./repo", "check", fail="wrong local setting: pull.ff")
        self.git("config", "--local", "pull.ff", "only")
        preferences.write_text("[remote \"origin\"]\n    fetch = refs/heads/other:refs/remotes/origin/other\n")
        self.cmd("./repo", "check", fail="remote.origin.fetch")

    def test_history_includes_author_and_committer(self):
        parent = self.initial()
        tip = self.cmd("/usr/bin/git", "commit-tree", "HEAD^{tree}", "-p", parent,
                       "-m", "Fixture", env={"GIT_AUTHOR_NAME": "/" + "Users" + "/fixture"})
        history = runpy.run_path(str(self.root / "repo"))["history"]
        with self.assertRaisesRegex(ValueError, "identity"):
            history(tip, parent)

    def test_lock_drift_and_restoration(self):
        token = self.cmd("./repo", "begin", "one", "README.md")
        self.cmd("./repo", "begin", "two", "CONTRIBUTING.md", fail="active")
        self.cmd("./repo", "end", "wrong", fail="mismatch")
        path = self.root / "AGENTS.md"
        original = path.read_bytes()
        path.write_bytes(original + b"unexpected\n")
        self.cmd("./repo", "check", fail="outside task")
        self.cmd("./repo", "end", token, fail="outside task")
        path.write_bytes(original)
        self.cmd("./repo", "end", token)
        path.write_bytes(original + b"unclaimed\n")
        self.cmd("./repo", "check", fail="outside task")
        self.cmd("./repo", "begin", "unrelated", "AGENTS.md", fail="outside task")
        self.cmd("./repo", "reconcile", "wrong-version", fail="unreviewed")
        policy = runpy.run_path(str(self.root / "repo"))
        reviewed = policy["version"](policy["inventory"]())
        self.cmd("./repo", "reconcile", reviewed)
        self.cmd("./repo", "check")

    def test_foreign_commit_in_history_is_not_hidden_by_deletion(self):
        first = self.initial()
        (self.root / "private.txt").write_text("synthetic data")
        self.git("add", "--", "private.txt")
        wrong = self.git("commit-tree", self.git("write-tree"), "-p", first, "-m", "Unexpected file")
        restored = self.git("commit-tree", first + "^{tree}", "-p", wrong, "-m", "Restored")
        policy = runpy.run_path(str(self.root / "repo"))
        with self.assertRaisesRegex(ValueError, "unregistered"):
            policy["history"](restored, first)

    def test_no_unreviewed_commits_or_mixed_staging(self):
        token = self.cmd("./repo", "begin", "doc", "README.md")
        self.git("add", "--", "AGENTS.md", "README.md")
        tree = self.git("write-tree")
        self.cmd("./repo", "commit", token, tree, "Wrong set", fail="task paths")
        for args in ([], ["--no-verify"]):
            self.git("commit", *args, "-m", "No authorization", fail="DevStatus blocked")
        self.assertEqual(self.git("rev-list", "--all"), "")

    def test_exact_commit_and_stale_tree(self):
        first = self.initial()
        token = self.cmd("./repo", "begin", "doc", "README.md")
        path = self.root / "README.md"
        path.write_text("Change one\n")
        self.git("add", "--", path.name)
        old = self.git("write-tree")
        path.write_text("Change two\n")
        self.cmd("./repo", "commit", token, old, "Stale", fail="changed on disk")
        self.git("add", "--", path.name)
        self.cmd("./repo", "commit", token, old, "Stale", fail="staged version changed")
        self.assertEqual(self.git("rev-parse", "HEAD"), first)
        self.cmd("./repo", "commit", token, self.git("write-tree"), "Reviewed change")
        self.cmd("./repo", "end", token)
        self.assertEqual(self.git("show", "HEAD:README.md"), "Change two")

    def test_forbidden_paths_links_and_private_content(self):
        for item, reason in (("extra.txt", "unregistered"), ("README.md", "cross-project")):
            path = self.root / item
            original = path.read_bytes() if path.exists() else None
            path.write_text("/" + "Users" + "/example/work")
            self.cmd("./repo", "check", fail=reason)
            if original:
                path.write_bytes(original)
            else:
                path.unlink()
        (self.root / "CONTRIBUTING.md").symlink_to("README.md")
        self.cmd("./repo", "check", fail="linked")
        (self.root / "CONTRIBUTING.md").unlink()
        (self.root / "docs").symlink_to(".", target_is_directory=True)
        self.cmd("./repo", "check", fail="linked")
        (self.root / "docs").unlink()
        private = self.root / ".local/private.log"
        private.parent.mkdir()
        private.write_text("private fixture")
        self.git("add", "--force", "--", ".local/private.log")
        self.cmd("./repo", "check", fail="unregistered")

    def test_wrong_destination_missing_guard_and_dirty_sync(self):
        for action in ("push", "pull"):
            self.cmd("./repo", action, fail="no commits")
        self.cmd("./repo", "check", env={"GIT_DIR": ".git"}, fail="Git environment")
        self.git("remote", "add", "other", "invalid")
        self.cmd("./repo", "check", fail="only origin")
        self.git("remote", "remove", "other")
        self.git("config", "remote.origin.pushurl", "invalid")
        self.cmd("./repo", "push", fail="wrong origin")
        self.git("config", "--unset", "remote.origin.pushurl")
        self.git("config", "url.invalid.insteadOf", ds.ORIGIN)
        self.cmd("./repo", "pull", fail="rewritten")
        self.git("config", "--unset", "url.invalid.insteadOf")
        self.initial()
        (self.root / "README.md").write_text("pending")
        for action in ("push", "pull"):
            self.cmd("./repo", action, fail="local changes")
        (self.root / ".git/devstatus-hooks/pre-push").write_text("changed")
        self.cmd("./repo", "check", fail="stale")

    def test_raw_transport_and_unapproved_hook(self):
        self.git("fetch", "--no-tags", ".", "main", fail="not allowed")
        self.cmd(".git/devstatus-hooks/pre-push", "origin", ds.ORIGIN,
                 data="", fail="use the DevStatus repo command")
        self.git("symbolic-ref", "HEAD", "refs/heads/elsewhere")
        self.cmd("./repo", "check", fail="main is required")

    def test_offline_sync_contract_and_incoming_fast_forward(self):
        """Use real commits and hooks. Replace only the two transport operations."""
        first = self.initial()
        incoming = self.git("commit-tree", "HEAD^{tree}", "-p", first, "-m", "Incoming")
        scope = runpy.run_path(str(self.root / "repo"))
        sync = scope["sync"]
        original = scope["git"]
        commands = []

        def offline(*args, **kwargs):
            if args[0] not in ("push", "fetch"):
                return original(*args, **kwargs)
            commands.append(args)
            env = kwargs["extra"]
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertEqual(args[-2], "origin")
            if args[0] == "fetch":
                self.assertEqual(args[-1], "refs/heads/main:refs/remotes/origin/main")
                self.git("update-ref", "refs/remotes/origin/main", incoming)
                return b""
            self.assertEqual(args[-1], "refs/heads/main:refs/heads/main")
            hook = ".git/devstatus-hooks/pre-push"
            good = f"refs/heads/main {first} refs/heads/main " + "0" * 40 + "\n"
            self.cmd(hook, "origin", ds.ORIGIN, env=env, data=good)
            for line in (good * 2, good.replace("heads/main", "heads/other"), good.replace(first, "0"*40)):
                self.cmd(hook, "origin", ds.ORIGIN, env=env, data=line, fail="blocked")
            self.cmd(hook, "origin", "invalid", env=env, data=good, fail="invalid push target")
            return b""

        with patch.dict(os.environ, self.env, clear=True), patch.dict(
                sync.__globals__, {"git": offline}), patch("sys.stdout", new=io.StringIO()):
            sync("push")
            sync("pull")
        self.assertEqual(self.git("rev-parse", "HEAD"), incoming)
        self.assertEqual([cmd[0] for cmd in commands], ["push", "fetch"])
        self.assertFalse((self.root / ".git/devstatus-task.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
