#!/usr/bin/env python3
"""Self-contained walkthrough demonstrating DevStatus across edits, pauses, and Git worktrees."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "devstatus")
# The walkthrough plays the human owner, so drop agent-session markers it may inherit.
OWNER_ENV = {k: v for k, v in os.environ.items() if k not in ("DEVSTATUS_AGENT", "CLAUDECODE")}


def run(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run([sys.executable, CLI, "-C", str(cwd), *args], capture_output=True, text=True, env=OWNER_ENV)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {args}\n{proc.stderr}")
    return proc


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "acme-reports"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Demo Dev"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "demo@example.com"], cwd=repo, check=True)

        (repo / "docs").mkdir()
        (repo / "src").mkdir()
        (repo / "tests").mkdir()
        (repo / "docs/export-spec.md").write_text("# CSV Export v1\nQuote fields containing commas.\n")
        (repo / "src/exporter.py").write_text(
            "import csv, io\n\ndef to_csv(row):\n    buf = io.StringIO()\n    csv.writer(buf).writerow(row)\n    return buf.getvalue().strip()\n"
        )
        (repo / "tests/test_exporter.py").write_text(
            "import sys\nsys.path.insert(0, 'src')\nfrom exporter import to_csv\nassert to_csv(['Harbor,Q1', '42']) == '\"Harbor,Q1\",42'\n"
        )
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "Initial baseline"], cwd=repo, check=True)

        print("=== 1. Initialize DevStatus + Claude Code / Codex / Hermes hooks ===")
        print(run(repo, "init", "--host", "all").stdout.strip())

        print("\n=== 2. Create task, adopt spec, log a prior pitfall, and verify ===")
        run(
            repo,
            "task",
            "new",
            "EXP-1",
            "Quote-aware CSV export",
            "--scope",
            "src/**",
            "--scope",
            "tests/**",
            "--require-spec",
            "spec",
            "--verify-cmd",
            f"{sys.executable} tests/test_exporter.py",
            "--claim",
        )
        run(repo, "spec", "adopt", "docs/export-spec.md", "--version", "v1")
        run(repo, "log", "--failed", "Naive str.split(',') broke on 'Harbor,Q1'", "--next", "Keep csv.writer")
        print(run(repo, "verify", "--", sys.executable, "tests/test_exporter.py").stdout.strip())

        print("\n=== 3. Simulate post-test edit -> receipt automatically turns STALE ===")
        (repo / "src/exporter.py").write_text((repo / "src/exporter.py").read_text() + "\n# extra tweak\n")
        print(run(repo, "brief").stdout.strip())

        stop_check = run(repo, "guard", "--stop", check=False)
        print(f"\nStop-gate exit code on STALE receipt: {stop_check.returncode} -> {stop_check.stderr.strip()}")

        print("\n=== 4. Human owner pauses task -> write guard blocks edits (exit 2) ===")
        run(repo, "task", "pause", "-r", "Waiting on Q2 schema confirmation")
        write_check = run(repo, "guard", "--write", "src/exporter.py", check=False)
        print(f"Write-gate exit code while PAUSED: {write_check.returncode} -> {write_check.stderr.strip()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
