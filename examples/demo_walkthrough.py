#!/usr/bin/env python3
"""An authorized task, an agent handoff, an expired receipt and an owner pause in a temporary Git repo."""
from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
CLI = str(ROOT / "devstatus")
# The walkthrough plays the human owner, so drop agent-session markers it may inherit.
OWNER_ENV = {k: v for k, v in os.environ.items() if k not in ("DEVSTATUS_AGENT", "CLAUDECODE")}


def run(cwd: Path, *args: str, check: bool = True, agent: bool = False) -> subprocess.CompletedProcess[str]:
    env = dict(OWNER_ENV, DEVSTATUS_AGENT="1") if agent else OWNER_ENV
    proc = subprocess.run([sys.executable, CLI, "-C", str(cwd), *args], capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {args}\n{proc.stderr}")
    return proc


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        OWNER_ENV["DEVSTATUS_HOME"] = str(Path(tmp).resolve() / "private")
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

        print("=== 1. Owner sets the task scope, specification and check ===")
        print(run(repo, "init").stdout.strip())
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
            "test -f src/exporter.py",
            "--claim",
        )
        run(repo, "spec", "adopt", "docs/export-spec.md", "--version", "v1")
        run(repo, "acceptance", "define", "EXP-1", "--by", "owner",
            "--criterion", "quote=Quote a field containing a comma",
            "--criterion", "order=Keep the next column in position")
        run(repo, "acceptance", "plan", "EXP-1", "--by", "writer",
            "--check", f"csv={shlex.quote(sys.executable)} tests/test_exporter.py", "--map", "csv=quote,order", agent=True)
        run(repo, "acceptance", "review", "EXP-1", "--by", "reviewer")
        print("\n=== 2. Verify both criteria with one shared check ===")
        print(run(repo, "resume", agent=True).stdout.strip())
        run(repo, "log", "--failed", "Naive str.split(',') broke on 'Harbor,Q1'", "--next", "Keep csv.writer", agent=True)
        print(run(repo, "verify", agent=True).stdout.strip())
        print(run(repo, "brief", agent=True).stdout.strip())

        report = json.loads(run(repo, "acceptance", "show", "EXP-1").stdout)
        assert report["status"]["accepted"] and len(report["evaluations"][0]["checks"]) == 1
        print("\n=== 3. Simulate post-test edit -> receipt automatically turns STALE ===")
        (repo / "src/exporter.py").write_text((repo / "src/exporter.py").read_text() + "\n# extra tweak\n")
        print(run(repo, "brief", agent=True).stdout.strip())

        stop_check = run(repo, "guard", "--stop", check=False)
        assert stop_check.returncode == 2 and "VERIFICATION_REQUIRED_BEFORE_STOP" in stop_check.stderr
        print(f"\nStop-gate exit code on STALE receipt: {stop_check.returncode} -> {stop_check.stderr.strip()}")

        print("\n=== 4. Change one criterion and inspect the previous evaluation ===")
        run(repo, "acceptance", "update", "EXP-1", "--by", "owner",
            "--criterion", "quote=Quote fields containing commas or double quotes")
        report = json.loads(run(repo, "acceptance", "show", "EXP-1").stdout)
        prior = report["evaluations"][0]["recorded_evaluation"]
        assert prior["criteria"]["quote"] == {"revision": 1, "status": "PASS"}
        assert not report["status"]["accepted"]
        assert report["status"]["criteria"]["order"]["revision"] == 1
        print("Recorded quote v1:", prior["criteria"]["quote"]["status"])
        print("\n=== Cold start with only a host event and the checkout ===")
        hooks = json.loads(run(repo, "connect", "EXP-1").stdout)["hooks"]
        startup = hooks["SessionStart"][0]["hooks"][0]["command"]
        payload = dict(hook_event_name="SessionStart", session_id="fresh", cwd=str(repo.resolve()))
        started = time.monotonic()
        reply = subprocess.run(shlex.split(startup), input=json.dumps(payload), cwd=repo, text=True,
                               env=dict(OWNER_ENV, DEVSTATUS_AGENT="1"), capture_output=True, check=True, timeout=15)
        context = json.loads(reply.stdout)["hookSpecificOutput"]["additionalContext"]
        print(context)
        for expected in ("quote v2", "NOT_ACCEPTED", "STALE", "Pending now", "src/exporter.py", "NOT_GRANTED"):
            assert expected in context, expected
        print(f"Context ready in {time.monotonic() - started:.2f}s. Agent response time is measured separately.")
        print("\n=== 5. Human owner pauses task -> write guard blocks edits (exit 2) ===")
        run(repo, "task", "pause", "-r", "Waiting on Q2 schema confirmation")
        write_check = run(repo, "guard", "--write", "src/exporter.py", check=False)
        assert write_check.returncode == 2 and "TASK_PAUSED" in write_check.stderr
        print(f"Write-gate exit code while PAUSED: {write_check.returncode} -> {write_check.stderr.strip()}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
