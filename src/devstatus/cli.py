"""DevStatus CLI entry point: declarative argparse tree, handler dispatch, and deterministic exit codes."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, Optional, Sequence

from . import EXIT_INVALID_ARGS, __version__
from . import commands as c
from .errors import DevStatusError


# ---------------------------------------------------------------------------
# Declarative Argument Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="devstatus",
        description="Proof-carrying task handoffs and guardrails for coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"devstatus {__version__}")
    parser.add_argument("-C", "--cwd", default=".", help="Run as if started in <cwd>.")
    sub = parser.add_subparsers(dest="subcommand")

    # 1. init
    p_init = sub.add_parser("init", help="Initialize .devstatus/ in a Git repo or multi-repo workspace.")
    p_init.add_argument("--project", help="Explicit project identifier.")
    p_init.add_argument("--repo", action="append", default=[], metavar="ID=REL_PATH", help="Multi-repo mapping.")
    p_init.add_argument("--host", action="append", default=[], help="Install host integrations: cc, codex, hermes, all.")
    p_init.add_argument("--hermes-home", help="Custom Hermes directory for SKILL.md.")
    p_init.add_argument("--json", action="store_true", help="Output JSON.")
    p_init.set_defaults(handler=c.cmd_init)

    # 2. task
    p_task = sub.add_parser("task", help="Create, list, claim, pause, resume, or close tasks.")
    p_task.set_defaults(handler=c.cmd_task)
    task_sub = p_task.add_subparsers(dest="task_action")

    p_t_new = task_sub.add_parser("new", help="Create a new task.")
    p_t_new.add_argument("task_id", help="Task ID, e.g. T-01.")
    p_t_new.add_argument("title", help="Short imperative task title.")
    p_t_new.add_argument("--desc", default="", help="Optional description.")
    p_t_new.add_argument("--scope", action="append", default=[], help="Allowed write glob/prefix.")
    p_t_new.add_argument("--repo", action="append", default=[], help="Target repository ID.")
    p_t_new.add_argument("--depends-on", action="append", default=[], help="Upstream task ID dependency.")
    p_t_new.add_argument("--require-spec", action="append", default=[], help="Required adopted spec purpose.")
    p_t_new.add_argument("--verify-cmd", help="Default verification command.")
    p_t_new.add_argument("--claim", action="store_true", help="Immediately claim task in current worktree.")
    p_t_new.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_list = task_sub.add_parser("list", help="List all tasks and worktree claims.")
    p_t_list.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_show = task_sub.add_parser("show", help="Show task metadata and handoff capsule.")
    p_t_show.add_argument("task_id", nargs="?", help="Task ID.")
    p_t_show.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_claim = task_sub.add_parser("claim", help="Atomically claim task for current worktree.")
    p_t_claim.add_argument("task_id", nargs="?", help="Task ID.")
    p_t_claim.add_argument("--owner", default="agent", help="Claimant name.")
    p_t_claim.add_argument("--force", action="store_true", help="Override existing claim.")
    p_t_claim.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_rel = task_sub.add_parser("release", help="Release current worktree claim.")
    p_t_rel.add_argument("task_id", nargs="?", help="Task ID.")
    p_t_rel.add_argument("--force", action="store_true", help="Force release.")
    p_t_rel.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_pause = task_sub.add_parser("pause", help="Pause a task.")
    p_t_pause.add_argument("task_id", nargs="?", help="Task ID.")
    p_t_pause.add_argument("-r", "--reason", required=True, help="Why work is paused.")
    p_t_pause.add_argument("--by", default="owner", help="Who paused the task.")
    p_t_pause.add_argument("--json", action="store_true", help="Output JSON.")

    for tr_name, default_reason in (
        ("resume", "Approved to resume"),
        ("close", "Task completed"),
        ("reopen", "Task reopened"),
    ):
        p_tr = task_sub.add_parser(tr_name, help=f"{tr_name.capitalize()} a task.")
        p_tr.add_argument("task_id", nargs="?", help="Task ID.")
        p_tr.add_argument("-r", "--reason", default=default_reason, help="Transition note.")
        p_tr.add_argument("--by", default="owner", help="Actor identifier.")
        if tr_name == "close":
            p_tr.add_argument("--force", action="store_true", help="Close without VALID_PASS receipt.")
        p_tr.add_argument("--json", action="store_true", help="Output JSON.")

    # 3. spec
    p_spec = sub.add_parser("spec", help="Adopt, draft, or inspect versioned task specifications.")
    p_spec.set_defaults(handler=c.cmd_spec)
    spec_sub = p_spec.add_subparsers(dest="spec_action")

    for mode_name in ("adopt", "draft"):
        p_sm = spec_sub.add_parser(mode_name, help=f"{mode_name.capitalize()} a specification.")
        p_sm.add_argument("file", help="Path to Markdown specification file.")
        p_sm.add_argument("-t", "--task", dest="task_id", help="Task ID.")
        p_sm.add_argument("--purpose", default="spec", help="Specification purpose slot.")
        p_sm.add_argument("--version", help="Explicit version tag.")
        p_sm.add_argument("--by", default="owner" if mode_name == "adopt" else "agent", help="Author ID.")
        p_sm.add_argument("-r", "--reason", default=f"{mode_name.capitalize()}ed specification", help="Decision reason.")
        p_sm.add_argument("--effective-at", help="Effective ISO-8601 timestamp.")
        p_sm.add_argument("--until", help="Expiry ISO-8601 timestamp.")
        p_sm.add_argument("--no-copy", action="store_true", help="Pin file in-place.")
        p_sm.add_argument("--json", action="store_true", help="Output JSON.")

    p_s_show = spec_sub.add_parser("show", help="Inspect adopted and draft specifications.")
    p_s_show.add_argument("task_id", nargs="?", help="Task ID.")
    p_s_show.add_argument("--as-of", help="Effective-time cutoff.")
    p_s_show.add_argument("--known-at", help="Recorded-time cutoff.")
    p_s_show.add_argument("--json", action="store_true", help="Output JSON.")

    # 4. log
    p_log = sub.add_parser("log", help="Record progress notes, failed attempts, working choices, or limits.")
    p_log.add_argument("message", nargs="?", help="Note message.")
    p_log.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_log.add_argument("--failed", help="Record a FAILED attempt.")
    p_log.add_argument("--choice", help="Record a working hypothesis/choice.")
    p_log.add_argument("--decision", help="Record a working implementation decision.")
    p_log.add_argument("--limit", metavar="ACTION", help="Record a restriction on ACTION.")
    p_log.add_argument("--kind", help="Explicit event kind.")
    p_log.add_argument("--object", default="task", help="Scoped object name.")
    p_log.add_argument("--actor", default="agent", help="Actor identifier.")
    p_log.add_argument("--ref", help="Referenced event ID.")
    p_log.add_argument("--outcome", help="Outcome for ATTEMPT/RESULT/CHECK.")
    p_log.add_argument("--evidence", help="Supporting error snippet.")
    p_log.add_argument(
        "--path",
        action="append",
        default=[],
        help="File this event is about (repeatable). Failed attempts default to changed in-scope files.",
    )
    p_log.add_argument("--next", dest="next_step", help="Recommended next step.")
    p_log.add_argument("--effective-at", help="Effective ISO-8601 timestamp.")
    p_log.add_argument("--until", help="Expiry ISO-8601 timestamp.")
    p_log.add_argument("--cursor", help="Optimistic concurrency journal cursor.")
    p_log.add_argument("--json", action="store_true", help="Output JSON.")
    p_log.set_defaults(handler=c.cmd_log)

    # 5. verify
    p_ver = sub.add_parser("verify", help="Run verification command and emit a hash-pinned receipt.json.")
    p_ver.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_ver.add_argument("--timeout", type=int, default=600, help="Command timeout in seconds.")
    p_ver.add_argument("--json", action="store_true", help="Output JSON.")
    p_ver.add_argument("cmd", nargs=argparse.REMAINDER, help="Verification command (after `--`).")
    p_ver.set_defaults(handler=c.cmd_verify)

    # 6. brief & status
    for alias in ("brief", "status"):
        p_b = sub.add_parser(alias, help="Print <=1,500-char prompt-cache-safe handoff capsule.")
        p_b.add_argument("task_id", nargs="?", help="Task ID.")
        p_b.add_argument("--if-changed", metavar="STATE_SHA256", help="Suppress duplicate output when unchanged.")
        p_b.add_argument("--json", action="store_true", help="Output JSON.")
        p_b.set_defaults(handler=c.cmd_brief)

    # 7. handoff
    p_hnd = sub.add_parser("handoff", help="Assemble full <=32 KiB proof-carrying handoff packet.")
    p_hnd.add_argument("task_id", nargs="?", help="Task ID.")
    p_hnd.add_argument("--if-changed", metavar="STATE_SHA256", help="Return compact {unchanged: true} when matched.")
    p_hnd.add_argument("--unbounded", action="store_true", help="Disable 32 KiB pruning.")
    p_hnd.add_argument("--json", action="store_true", help="Output JSON.")
    p_hnd.add_argument("--text", action="store_true", help="Render human capsule.")
    p_hnd.set_defaults(handler=c.cmd_handoff)

    # 8. guard
    p_grd = sub.add_parser("guard", help="Fast pre-tool write guard and turn-completion gate (exits 2 when blocked).")
    p_grd.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_grd.add_argument("--write", metavar="PATH", help="Check if editing/writing PATH is permitted.")
    p_grd.add_argument("--stop", action="store_true", help="Check if completing the agent turn is permitted.")
    p_grd.add_argument("--cc-hook", action="store_true", help="Parse Claude Code lifecycle hook JSON from stdin.")
    p_grd.add_argument("--json", action="store_true", help="Output JSON.")
    p_grd.set_defaults(handler=c.cmd_guard)

    # 9. search
    p_srch = sub.add_parser("search", help="Sub-millisecond FTS5 search across decisions and failed attempts.")
    p_srch.add_argument("query", help="Search keywords.")
    p_srch.add_argument("-t", "--task", dest="task_id", help="Filter to a single task ID.")
    p_srch.add_argument("--limit", type=int, default=15, help="Max results.")
    p_srch.add_argument("--json", action="store_true", help="Output JSON.")
    p_srch.set_defaults(handler=c.cmd_search)

    # 10. history
    p_hist = sub.add_parser("history", help="Inspect ordered journal events with optional bi-temporal cutoffs.")
    p_hist.add_argument("task_id", nargs="?", help="Task ID.")
    p_hist.add_argument("--as-of", help="Effective-time cutoff.")
    p_hist.add_argument("--known-at", help="Recorded-time cutoff.")
    p_hist.add_argument("--json", action="store_true", help="Output JSON.")
    p_hist.set_defaults(handler=c.cmd_history)

    # 11. diff / rewind against the last green snapshot
    p_diff = sub.add_parser("diff", help="Show in-scope changes made since the last passing `verify`.")
    p_diff.add_argument("task_id", nargs="?", help="Task ID.")
    p_diff.add_argument("--stat", action="store_true", help="Summarize per file instead of a full patch.")
    p_diff.add_argument("--json", action="store_true", help="List changed files as JSON.")
    p_diff.set_defaults(handler=c.cmd_diff)

    p_rw = sub.add_parser("rewind", help="Restore in-scope files to the last passing `verify` (dry run by default).")
    p_rw.add_argument("task_id", nargs="?", help="Task ID.")
    p_rw.add_argument("--yes", action="store_true", help="Apply the rewind (current state is backed up to a local ref).")
    p_rw.add_argument("--json", action="store_true", help="Output JSON.")
    p_rw.set_defaults(handler=c.cmd_rewind)

    # 12. ci
    p_ci = sub.add_parser("ci", help="CI gate: committed receipts must match this checkout and re-pass (exits 2 if not).")
    p_ci.add_argument("task_ids", nargs="*", help="Task IDs (default: every non-closed task with a verification gate).")
    p_ci.add_argument("--no-run", action="store_true", help="Only check receipt freshness; do not re-run commands.")
    p_ci.add_argument("--all", action="store_true", help="Include CLOSED tasks.")
    p_ci.add_argument(
        "--allow-unpinned",
        action="store_true",
        help="Only warn (instead of failing) for tasks without a pinned --verify-cmd.",
    )
    p_ci.add_argument("--timeout", type=int, default=600, help="Per-command timeout in seconds.")
    p_ci.add_argument("--json", action="store_true", help="Output JSON.")
    p_ci.set_defaults(handler=c.cmd_ci)

    return parser


def run_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler: Optional[Callable[[argparse.Namespace, Path], int]] = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return EXIT_INVALID_ARGS
    return handler(args, Path(args.cwd).resolve())


def entrypoint(argv: Optional[Sequence[str]] = None) -> None:
    raw_argv = list(argv if argv is not None else sys.argv[1:])
    as_json = "--json" in raw_argv
    is_cc_hook = "--cc-hook" in raw_argv
    try:
        code = run_cli(raw_argv)
        raise SystemExit(code)
    except DevStatusError as err:
        if as_json and not is_cc_hook:
            c.print_json(err.to_dict())
        else:
            print(f"[DevStatus {err.code}] {err.message}", file=sys.stderr)
        raise SystemExit(err.exit_code)
    except SystemExit as exc:
        if exc.code == 2:
            raise SystemExit(EXIT_INVALID_ARGS)
        raise


if __name__ == "__main__":  # `python -m devstatus.cli` (used by hook commands when not installed)
    entrypoint()
