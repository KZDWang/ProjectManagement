"""DevStatus CLI entry point: declarative argparse tree, handler dispatch, and deterministic exit codes."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from . import EXIT_INVALID_ARGS, __version__
from . import commands as c
from .atomic import digest, load_json_file
from .errors import BlockedError, DevStatusError
from .policy import permitted, require_access


# ---------------------------------------------------------------------------
# Declarative Argument Parser
# ---------------------------------------------------------------------------

def _run_optional(args: argparse.Namespace, cwd: Path) -> int:
    """Keep record writers and the legacy upgrader out of the everyday command path."""
    if args.subcommand == "migration":
        from .migration import cmd_migration

        return cmd_migration(args, cwd)
    from .records import cmd_capture, cmd_connect, cmd_record

    if args.subcommand == "connect":
        return cmd_connect(args, cwd)

    return cmd_capture(args, cwd) if args.subcommand == "capture" else cmd_record(args, cwd)


class _Parser(argparse.ArgumentParser):
    """Options are spelled in full. An abbreviation such as `--tas` would slip past checks that read the command line."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="devstatus",
        description="Hand off a coding task with its decisions, permissions and verification evidence.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Everyday handoff
  brief [TASK]    Read current decisions, scope, blockers and the next step.
  resume [TASK]   Prepare a read-only handoff for a fresh agent.
  connect [TASK]  Preview automatic handoff and capture hooks for a trusted client.
  capture TASK    Collect observations from an authorized host session.
  log TEXT        Save a checkpoint and --next step. Cite decisions with --evidence.
  verify [TASK]   Run the pinned check and record evidence for these inputs.

Setup and controls
  init [--preview], propose GOAL FILE..., task, close (task close), spec, guard

Inspect and recover
  status (brief), handoff, history, search, diff, rewind

Review and CI
  acceptance, impact, ci

Optional records and legacy tools
  material, deployment, migration

Run devstatus COMMAND --help for arguments.""",
    )
    parser.add_argument("--version", action="version", version=f"devstatus {__version__}")
    parser.add_argument("-C", "--cwd", default=".", help="Run as if started in <cwd>.")
    sub = parser.add_subparsers(dest="subcommand", metavar="COMMAND")

    connect = sub.add_parser("connect", description="Print task-bound hook settings for owner review. Installs nothing.")
    connect.add_argument("task_id", nargs="?", help="Task ID. Refuse ambiguous selection.")
    connect.add_argument("--host", choices=("codex", "cc"), default="codex", help="Codex (default) or Claude Code.")
    connect.add_argument("--event", nargs=2, help=argparse.SUPPRESS)
    connect.set_defaults(handler=_run_optional)

    capture = sub.add_parser("capture", description="Read live Codex JSON lines from stdin or follow one Paseo agent. No transcript is saved.")
    capture.add_argument("task_id", help="Explicit task for this session.")
    capture_actions = capture.add_mutually_exclusive_group()
    capture_actions.add_argument("--hook", action="store_true", help="Read one post-tool or Stop hook with a matching cwd silently.")
    capture_actions.add_argument("--paseo", metavar="AGENT_ID",
                                 help="Owner: follow new tools from one local Paseo agent by full ID until Ctrl+C.")
    capture_actions.add_argument("--show", action="store_true", help="Inspect local observations for this work round.")
    capture_actions.add_argument("--clear", action="store_true", help="Owner: clear local observations for this work round.")
    capture.add_argument("--json", action="store_true", help="Print JSON.")
    capture.set_defaults(handler=_run_optional)

    # 1. init
    p_init = sub.add_parser("init", description="Use private storage by default. Existing shared projects stay shared.")
    p_init.add_argument("--team", action="store_true", help="Create repository contracts. Required for project integrations.")
    p_init.add_argument("--preview", action="store_true", help="Detect local project and host hints without writing.")
    p_init.add_argument("--project", help="Explicit project identifier.")
    p_init.add_argument("--repo", action="append", default=[], metavar="ID=REL_PATH", help="Multi-repo mapping.")
    p_init.add_argument("--host", action="append", default=[], help="Install host integrations: cc, codex, paseo (Codex provider), hermes, all.")
    p_init.add_argument("--hermes-home", help="Custom Hermes directory for SKILL.md.")
    p_init.add_argument("--json", action="store_true", help="Output JSON.")
    p_init.set_defaults(handler=c.cmd_init)

    proposal = sub.add_parser("propose", description="Draft a task and test for owner review without writing or executing it.")
    proposal.add_argument("goal", help="Single-line goal.")
    proposal.add_argument("paths", nargs="*", help="Exact write targets relative to the project root.")
    proposal.add_argument("--id", dest="task_id", help="Use the project issue ID.")
    proposal.add_argument("--verify-cmd", help="Suggest this check instead of automatic matching.")
    proposal.add_argument("--json", action="store_true")
    proposal.set_defaults(handler=c.cmd_propose)

    # 2. task
    p_task = sub.add_parser("task", description="Create, list, claim, pause, resume, or close tasks.")
    p_task.set_defaults(handler=c.cmd_task)
    task_sub = p_task.add_subparsers(dest="task_action")

    p_t_new = task_sub.add_parser("new", help="Create a new task.")
    p_t_new.add_argument("task_id", help="Task ID, e.g. T-01.")
    p_t_new.add_argument("title", help="Short imperative task title.")
    p_t_new.add_argument("--desc", default="", help="Optional description.")
    scope = p_t_new.add_mutually_exclusive_group()
    scope.add_argument("--scope", action="append", default=[], help="Allowed write glob/prefix.")
    scope.add_argument("--scope-from", metavar="BASE", help="Owner: authorize paths from a reviewed committed diff.")
    p_t_new.add_argument("--repo", action="append", default=[], help="Target repository ID.")
    p_t_new.add_argument("--depends-on", action="append", default=[], help="Upstream task ID dependency.")
    p_t_new.add_argument("--require-spec", action="append", default=[], help="Required adopted spec purpose.")
    p_t_new.add_argument("--verify-cmd", help="Default verification command.")
    p_t_new.add_argument("--verify-input", action="append", help="Extra required read-only input glob (repeatable).")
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
        p_tr.add_argument("--json", action="store_true", help="Output JSON.")
        if tr_name == "close":
            p_tr.add_argument("--force", action="store_true", help="Close without VALID_PASS receipt.")
            shortcut = sub.add_parser("close", parents=[p_tr], add_help=False, description="Alias for task close.")
            shortcut.set_defaults(handler=c.cmd_task, task_action="close")

    p_set = task_sub.add_parser("set-verify", help="Replace the base verification command (owner).")
    p_set.add_argument("task_id")
    p_set.add_argument("--verify-cmd", required=True)
    p_set.add_argument("--verify-input", action="append", help="Replace the extra input list (repeatable). Omit to keep it.")
    p_set.add_argument("--json", action="store_true")

    admission = sub.add_parser("acceptance", description="Define criteria, plan checks and review their coverage.")
    admission.set_defaults(handler=c.cmd_acceptance)
    admission.add_argument("action", choices=("define", "update", "plan", "review", "show"))
    admission.add_argument("task_id")
    admission.add_argument("--by")
    admission.add_argument("--criterion", action="append", default=[], metavar="ID=TEXT",
                           help="Define the full list or update one criterion as its owner.")
    admission.add_argument("--remove", action="append", default=[], metavar="ID",
                           help="Retire one criterion with update.")
    admission.add_argument("--check", action="append", default=[], metavar="ID=COMMAND")
    admission.add_argument("--map", dest="mappings", action="append", default=[], metavar="CHECK=A,B",
                           help="Map a check to criteria. Defaults to the check ID before the first dot.")
    admission.add_argument("--test-file", action="append", default=[], help="Test file to pin for independent review.")
    admission.add_argument("--json", action="store_true")

    # 3. spec
    p_spec = sub.add_parser("spec", description="Adopt, draft, or inspect versioned task specifications.")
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
    p_log = sub.add_parser("log", description="Record progress notes, failed attempts, working choices, or limits.")
    p_log.add_argument("message", nargs="?", help="Note message.")
    p_log.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_log.add_argument("--failed", help="Record a FAILED attempt.")
    p_log.add_argument("--resolved", metavar="FAILURE_ID", help="Retire a failure reminder. Supply the reason as message.")
    p_log.add_argument("--choice", help="Record a working hypothesis/choice.")
    p_log.add_argument("--decision", help="Record a working implementation decision.")
    p_log.add_argument("--limit", metavar="ACTION", help="Record a restriction on ACTION.")
    p_log.add_argument("--kind", help="Explicit event kind.")
    p_log.add_argument("--object", default="task", help="Topic, e.g. 'DOC-27 本地链接回归' (up to 128 characters).")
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
    p_log.add_argument("--round", type=int, help="Backfill a previous work round.")
    p_log.add_argument("--cursor", help="Optimistic concurrency journal cursor.")
    p_log.add_argument("--json", action="store_true", help="Output JSON.")
    p_log.set_defaults(handler=c.cmd_log)

    # 5. verify
    p_ver = sub.add_parser("verify", description="Run the task’s pinned command and record evidence. Use verify TASK to select a task.")
    p_ver.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_ver.add_argument("--base", help="After success, register committed in-scope changes against this PR base.")
    p_ver.add_argument("--timeout", type=int, default=600, help="Command timeout in seconds.")
    p_ver.add_argument("--json", action="store_true", help="Output JSON.")
    p_ver.add_argument("cmd", nargs=argparse.REMAINDER, help="Verification command (after `--`).")
    p_ver.set_defaults(handler=c.cmd_verify)

    # 6. brief & status
    for alias in ("brief", "status", "resume"):
        description = ("Prepare read-only instructions and a brief for a fresh session." if alias == "resume"
                       else "Print a handoff brief of up to 1,500 characters.")
        p_b = sub.add_parser(alias, description=description)
        p_b.add_argument("task_id", nargs="?", help="Task ID.")
        p_b.add_argument("--if-changed", metavar="STATE_SHA256", help="Suppress duplicate output when unchanged.")
        p_b.add_argument("--json", action="store_true", help="Output JSON.")
        p_b.set_defaults(handler=c.cmd_brief)

    # 7. handoff
    p_hnd = sub.add_parser("handoff", description="Assemble full <=32 KiB proof-carrying handoff packet.")
    p_hnd.add_argument("task_id", nargs="?", help="Task ID.")
    p_hnd.add_argument("--if-changed", metavar="STATE_SHA256", help="Return compact {unchanged: true} when matched.")
    p_hnd.add_argument("--unbounded", action="store_true", help="Disable 32 KiB pruning.")
    p_hnd.add_argument("--json", action="store_true", help="Output JSON.")
    p_hnd.add_argument("--text", action="store_true", help="Render human capsule.")
    p_hnd.set_defaults(handler=c.cmd_handoff)

    # 8. guard
    p_grd = sub.add_parser("guard", description="Fast pre-tool write guard and turn-completion gate (exits 2 when blocked).")
    p_grd.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_grd.add_argument("--read", metavar="PATH", help="Check project access before reading.")
    p_grd.add_argument("--write", metavar="PATH", help="Check if editing/writing PATH is permitted.")
    p_grd.add_argument("--action", choices=("merge", "commit", "push", "publish", "deploy"),
                       help="Check delivery restrictions. Explicit host authorization remains necessary.")
    p_grd.add_argument("--stop", action="store_true", help="Check if completing the agent turn is permitted.")
    p_grd.add_argument("--cc-hook", action="store_true", help="Parse Claude Code lifecycle hook JSON from stdin.")
    p_grd.add_argument("--json", action="store_true", help="Output JSON.")
    p_grd.set_defaults(handler=c.cmd_guard)

    # 9. search
    p_srch = sub.add_parser("search", description="Sub-millisecond FTS5 search across decisions and failed attempts.")
    p_srch.add_argument("query", help="Search keywords.")
    p_srch.add_argument("-t", "--task", dest="task_id", help="Filter to a single task ID.")
    p_srch.add_argument("--limit", type=int, default=15, help="Max results.")
    p_srch.add_argument("--json", action="store_true", help="Output JSON.")
    p_srch.set_defaults(handler=c.cmd_search)

    # 10. history
    p_hist = sub.add_parser("history", description="Inspect ordered journal events with optional bi-temporal cutoffs.")
    p_hist.add_argument("task_id", nargs="?", help="Task ID.")
    p_hist.add_argument("--as-of", help="Effective-time cutoff.")
    p_hist.add_argument("--known-at", help="Recorded-time cutoff.")
    p_hist.add_argument("--json", action="store_true", help="Output JSON.")
    p_hist.set_defaults(handler=c.cmd_history)

    # 11. diff / rewind against the last green snapshot
    p_diff = sub.add_parser("diff", description="Show in-scope changes made since the last passing `verify`.")
    p_diff.add_argument("task_id", nargs="?", help="Task ID.")
    p_diff.add_argument("--stat", action="store_true", help="Summarize per file instead of a full patch.")
    p_diff.add_argument("--json", action="store_true", help="List changed files as JSON.")
    p_diff.set_defaults(handler=c.cmd_diff)

    p_rw = sub.add_parser("rewind", description="Restore in-scope files to the last passing `verify` (dry run by default).")
    p_rw.add_argument("task_id", nargs="?", help="Task ID.")
    p_rw.add_argument("--yes", action="store_true", help="Apply the rewind (current state is backed up to a local ref).")
    p_rw.add_argument("--json", action="store_true", help="Output JSON.")
    p_rw.set_defaults(handler=c.cmd_rewind)

    p_impact = sub.add_parser("impact", description="Inspect change coverage or set project regression rules.")
    p_impact.set_defaults(handler=c.cmd_impact)
    p_impact.add_argument("action", choices=("show", "register", "watch", "document", "exempt", "baseline"))
    p_impact.add_argument("task_id", nargs="?")
    p_impact.add_argument("--value", help="Watch glob, required document path or mandatory ID=command.")
    p_impact.add_argument("--base")
    p_impact.add_argument("--by", default="owner")
    p_impact.add_argument("--reason", default="")
    p_impact.add_argument("--json", action="store_true")

    for kind, actions in (("material", ["add", "adopt", "withdraw", "rollback", "read", "show"]),
                          ("deployment", ["source", "observe", "show"])):
        p_record = sub.add_parser(kind, description=f"Manage {kind} records.")
        p_record.set_defaults(handler=_run_optional)
        p_record.add_argument("action", choices=actions)
        p_record.add_argument("name")
        p_record.add_argument("-t", "--task", dest="task_id")
        p_record.add_argument("--file")
        p_record.add_argument("--version")
        p_record.add_argument("--by", default="owner")
        p_record.add_argument("--reason", default="")
        p_record.add_argument("--json", action="store_true")

    # 12. ci
    p_ci = sub.add_parser("ci", description="CI gate: committed receipts must match this checkout and re-pass (exits 2 if not).")
    p_ci.add_argument("task_ids", nargs="*", help="Task IDs (default: every non-closed task with a verification gate).")
    p_ci.add_argument("--base", help="Compare the branch against the merge base of this Git revision.")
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

    migration = sub.add_parser("migration", description="Review and rehearse a protected checkout upgrade offline.")
    migration.add_argument("action", choices=("plan", "stage", "audit", "rollback"))
    migration.add_argument("--target", required=True, help="Separate, unused rehearsal checkout.")
    migration.add_argument("--approve", help="Exact reviewed plan digest for stage.")
    migration.add_argument("--json", action="store_true")
    migration.set_defaults(handler=_run_optional)

    return parser


def run_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler: Optional[Callable[[argparse.Namespace, Path], int]] = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return EXIT_INVALID_ARGS
    root = Path(args.cwd).resolve()
    if args.subcommand == "connect" and args.event and digest(str(root)) != args.event[0]:
        return 0  # A shared client may invoke this observer in an unrelated checkout.
    if not (args.subcommand == "guard" and args.cc_hook):
        require_access(root)  # A lifecycle hook checks access itself, after it has read which event this is.
    for directory in (root, *root.parents):
        if not permitted(directory):
            break
        if (directory / ".git").exists():
            if (directory / ".git/devstatus-hooks").is_dir() and args.subcommand != "migration":
                raise BlockedError("LEGACY_PROTECTED", "Preserve the legacy guard and review a migration plan first.")
            if (directory / ".git/devstatus/migration.json").is_file():
                status = load_json_file(directory / ".git/devstatus/migration.json")[0]["status"]
                if status != "STAGED" or args.subcommand not in ("brief", "status", "handoff", "guard", "history"):
                    raise BlockedError("MIGRATION_FROZEN", "This offline candidate is frozen. Use the original checkout.")
            break
    return handler(args, root)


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
