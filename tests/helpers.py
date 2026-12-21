"""Shared test fixtures and Git repository helpers."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Dict

ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "devstatus")

_SRC = str(ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from devstatus.git_ops import GIT_BIN  # noqa: E402

# Tests act as the human owner by default, even when the suite itself runs inside an agent session.
AGENT_ENV_MARKERS = ("DEVSTATUS_AGENT", "CLAUDECODE")
# Synthetic remotes have no relationship to the CI runner's pull-request base.
for _marker in (*AGENT_ENV_MARKERS, "DEVSTATUS_BASE", "GITHUB_BASE_REF", "CI_MERGE_REQUEST_DIFF_BASE_SHA"):
    os.environ.pop(_marker, None)


def git_init_sample(path: Path, files: Dict[str, str], *, with_remote: bool = True) -> None:
    """Create a real local Git repository populated with `files` and an initial commit."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT_BIN, "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run([GIT_BIN, "config", "user.name", "Test User"], cwd=path, check=True)
    subprocess.run([GIT_BIN, "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run([GIT_BIN, "config", "core.excludesfile", ""], cwd=path, check=True)
    if with_remote:
        subprocess.run(
            [GIT_BIN, "remote", "add", "origin", "https://github.com/example/real-project.git"],
            cwd=path,
            check=True,
        )
    for rel, content in files.items():
        full = path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    if files:
        subprocess.run([GIT_BIN, "add", "."], cwd=path, check=True)
        subprocess.run([GIT_BIN, "commit", "-qm", "Initial commit"], cwd=path, check=True)
