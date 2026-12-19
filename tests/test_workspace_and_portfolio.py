"""Tests for real Git repositories (remotes, symlinks, gitignore, multi-repo portfolios, and exact stale diffs)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from devstatus.git_ops import GIT_BIN
from devstatus.store import infer_task_id, init_store
from devstatus.service import create_task
from devstatus.workspace import capture_workspace, diff_against_manifest


def git_init_sample(path: Path, files: dict[str, str], *, with_remote: bool = True) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT_BIN, "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run([GIT_BIN, "config", "user.name", "Test User"], cwd=path, check=True)
    subprocess.run([GIT_BIN, "config", "user.email", "test@example.com"], cwd=path, check=True)
    if with_remote:
        subprocess.run([GIT_BIN, "remote", "add", "origin", "https://github.com/example/real-project.git"], cwd=path, check=True)
    for rel, content in files.items():
        full = path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    if files:
        subprocess.run([GIT_BIN, "add", "."], cwd=path, check=True)
        subprocess.run([GIT_BIN, "commit", "-qm", "Initial commit"], cwd=path, check=True)


class WorkspaceAndPortfolioTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_real_repo_with_remote_symlinks_and_gitignore(self) -> None:
        repo = self.base / "app"
        git_init_sample(
            repo,
            {
                ".gitignore": "node_modules/\n*.tmp\n",
                "src/export/csv.py": "def export(): return 1\n",
                "src/other/ui.py": "COLOR = 'blue'\n",
            },
            with_remote=True,
        )
        # pnpm-style symlink inside node_modules (gitignored) + tracked symlink inside src/
        nm = repo / "node_modules" / "pkg"
        nm.parent.mkdir(parents=True)
        nm.symlink_to("/nonexistent/pnpm/store/pkg")
        (repo / "src" / "export" / "latest.py").symlink_to("csv.py")

        store, created = init_store(repo)
        self.assertTrue(created)
        # Runtime dir must live under .git/devstatus so worktrees share it
        self.assertEqual(store.runtime_dir, (repo / ".git" / "devstatus").resolve())

        create_task(store, "T-01", "Export CSV", scope=["src/export/**"])
        snap1 = capture_workspace(store, scope_rules=["src/export/**"])
        self.assertNotIn("node_modules/pkg", snap1.all_files)
        self.assertIn("src/export/csv.py", snap1.scoped_files)
        self.assertIn("src/export/latest.py", snap1.scoped_files)
        self.assertNotIn("src/other/ui.py", snap1.scoped_files)

        # Editing out-of-scope file changes workspace_sha256, NOT task_input_sha256!
        (repo / "src" / "other" / "ui.py").write_text("COLOR = 'green'\n")
        snap2 = capture_workspace(store, scope_rules=["src/export/**"])
        self.assertNotEqual(snap1.workspace_sha256, snap2.workspace_sha256)
        self.assertEqual(snap1.task_input_sha256, snap2.task_input_sha256)

        # Editing in-scope file changes task_input_sha256 and pinpoints exact modified file
        (repo / "src" / "export" / "csv.py").write_text("def export(): return 2\n")
        snap3 = capture_workspace(store, scope_rules=["src/export/**"])
        self.assertNotEqual(snap2.task_input_sha256, snap3.task_input_sha256)
        diff = diff_against_manifest(snap3.scoped_files, snap1.scoped_files)
        self.assertEqual(diff, {"added": [], "modified": ["src/export/csv.py"], "deleted": []})

    def test_multi_repo_portfolio_and_branch_task_inference(self) -> None:
        umbrella = self.base / "platform"
        git_init_sample(umbrella / "services" / "api", {"handler.py": "V = 1\n"})
        git_init_sample(umbrella / "apps" / "web", {"index.ts": "export const v = 1;\n"})

        store, _ = init_store(
            umbrella,
            project_name="invoko-suite",
            repositories={"api": "services/api", "web": "apps/web"},
        )
        create_task(store, "API-42", "Upgrade handler", scope=["api:handler.py"])
        create_task(store, "WEB-9", "Polish button", scope=["web:index.ts"])

        snap_before = capture_workspace(store, scope_rules=["api:handler.py"])
        (umbrella / "apps" / "web" / "index.ts").write_text("export const v = 2;\n")
        snap_web_edit = capture_workspace(store, scope_rules=["api:handler.py"])
        self.assertEqual(snap_before.task_input_sha256, snap_web_edit.task_input_sha256)

        # Branch-based task inference in a single repo
        single = self.base / "single"
        git_init_sample(single, {"main.py": "pass\n"})
        subprocess.run([GIT_BIN, "checkout", "-qb", "feat/AUTH-7-oauth-login"], cwd=single, check=True)
        s_store, _ = init_store(single)
        create_task(s_store, "AUTH-7", "OAuth login")
        create_task(s_store, "BILL-2", "Stripe webhook")
        self.assertEqual(infer_task_id(s_store, None), "AUTH-7")


if __name__ == "__main__":
    unittest.main()
