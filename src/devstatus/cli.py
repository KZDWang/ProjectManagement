"""Unified DevStatus CLI entry point with structured subcommands and deterministic exit codes."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Sequence

from . import EXIT_INVALID_ARGS, EXIT_OK, __version__
from .atomic import loads_strict, safe_display
from .cache import StateCache
from .errors import BlockedError, DevStatusError, ValidationError
from .hosts import install_hosts
from .journal import TaskJournal
from .service import (
    assemble_handoff,
    check_stop_guard,
    check_write_guard,
    claim_task,
    create_task,
    list_tasks,
    load_task,
    release_task,
    render_brief,
    set_task_control,
)
from .specs import inspect_specs, record_spec_decision
from .store import ProjectStore, infer_task_id, init_store, open_store
from .verify import run_verification
from .workspace import capture_workspace


def _print_json(data: Any, *, compact: bool = False) -> None:
    if compact:
        print(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    else:
        print(json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False))


def _resolve_optional_task(store: ProjectStore, explicit: Optional[str]) -> Optional[str]:
    try:
        return infer_task_id(store, explicit)
    except ValidationError:
        return None


def _handle_cc_hook(store_dir: Path, as_json: bool) -> int:
    """Native Claude Code lifecycle hook handler (SessionStart, PreToolUse, Stop) reading JSON from stdin."""
    raw = sys.stdin.read().strip()
    try:
        payload: Dict[str, Any] = loads_strict(raw) if raw else {}
    except DevStatusError:
        return EXIT_OK
    event_name = str(payload.get("hook_event_name") or "")
    hook_cwd = Path(str(payload["cwd"])).resolve() if isinstance(payload.get("cwd"), str) else store_dir

    try:
        store = open_store(hook_cwd)
    except ValidationError:
        return EXIT_OK

    task_id = _resolve_optional_task(store, None)

    if event_name == "SessionStart":
        if task_id is None:
            return EXIT_OK
        packet = assemble_handoff(store, task_id)
        print(render_brief(packet))
        return EXIT_OK

    if event_name == "PreToolUse":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") or {}
        if tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
            if isinstance(file_path, str) and file_path.strip():
                res = check_write_guard(store, task_id, file_path, base_dir=hook_cwd)
                if as_json:
                    _print_json(res, compact=True)
        return EXIT_OK

    if event_name == "Stop":
        if payload.get("stop_hook_active") is True:
            return EXIT_OK
        res = check_stop_guard(store, task_id)
        if as_json:
            _print_json(res, compact=True)
        return EXIT_OK

    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="devstatus",
        description="Proof-carrying task handoffs and guardrails for coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"devstatus {__version__}")
    parser.add_argument(
        "-C",
        "--cwd",
        default=".",
        help="Run as if started in <cwd> (defaults to current working directory).",
    )
    sub = parser.add_subparsers(dest="subcommand")

    # 1. init
    p_init = sub.add_parser("init", help="Initialize .devstatus/ in a Git repo or multi-repo workspace.")
    p_init.add_argument("--project", help="Explicit project identifier (defaults to directory name).")
    p_init.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="ID=REL_PATH",
        help="Register multi-repo mapping, e.g. --repo api=services/api --repo web=apps/web.",
    )
    p_init.add_argument(
        "--host",
        action="append",
        default=[],
        help="Install host integrations: cc, codex, hermes, or all (comma-separated).",
    )
    p_init.add_argument("--hermes-home", help="Custom Hermes directory for SKILL.md (defaults to .hermes/).")
    p_init.add_argument("--json", action="store_true", help="Output JSON.")

    # 2. task
    p_task = sub.add_parser("task", help="Create, list, claim, pause, resume, or close tasks.")
    task_sub = p_task.add_subparsers(dest="task_action")

    p_t_new = task_sub.add_parser("new", help="Create a new task.")
    p_t_new.add_argument("task_id", help="Task ID, e.g. T-01 or AUTH-2.")
    p_t_new.add_argument("title", help="Short imperative task title.")
    p_t_new.add_argument("--desc", default="", help="Optional description.")
    p_t_new.add_argument("--scope", action="append", default=[], help="Allowed write glob/prefix (repeatable).")
    p_t_new.add_argument("--repo", action="append", default=[], help="Target repository ID in multi-repo workspaces.")
    p_t_new.add_argument("--depends-on", action="append", default=[], help="Upstream task ID dependency (repeatable).")
    p_t_new.add_argument("--require-spec", action="append", default=[], help="Required adopted spec purpose, e.g. spec.")
    p_t_new.add_argument("--verify-cmd", help="Default verification command, e.g. 'pytest tests/'.")
    p_t_new.add_argument("--claim", action="store_true", help="Immediately claim task in current worktree.")
    p_t_new.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_list = task_sub.add_parser("list", help="List all tasks and worktree claims.")
    p_t_list.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_show = task_sub.add_parser("show", help="Show task metadata and current handoff summary.")
    p_t_show.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_show.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_claim = task_sub.add_parser("claim", help="Atomically claim task for the current Git worktree.")
    p_t_claim.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_claim.add_argument("--owner", default="agent", help="Claimant name (e.g. cc, codex, zxr).")
    p_t_claim.add_argument("--force", action="store_true", help="Override an existing claim.")
    p_t_claim.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_rel = task_sub.add_parser("release", help="Release current worktree claim on a task.")
    p_t_rel.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_rel.add_argument("--force", action="store_true", help="Release even if claimed by another worktree.")
    p_t_rel.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_pause = task_sub.add_parser("pause", help="Pause a task (blocks further agent writes until resumed).")
    p_t_pause.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_pause.add_argument("-r", "--reason", required=True, help="Why work is paused.")
    p_t_pause.add_argument("--by", default="owner", help="Who paused the task.")
    p_t_pause.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_resume = task_sub.add_parser("resume", help="Resume a paused task.")
    p_t_resume.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_resume.add_argument("-r", "--reason", default="Approved to resume", help="Resume note.")
    p_t_resume.add_argument("--by", default="owner", help="Who resumed the task.")
    p_t_resume.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_close = task_sub.add_parser("close", help="Close a completed task (requires fresh verification unless --force).")
    p_t_close.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_close.add_argument("-r", "--reason", default="Task completed", help="Completion note.")
    p_t_close.add_argument("--by", default="owner", help="Who closed the task.")
    p_t_close.add_argument("--force", action="store_true", help="Close even without a VALID_PASS receipt.")
    p_t_close.add_argument("--json", action="store_true", help="Output JSON.")

    p_t_reopen = task_sub.add_parser("reopen", help="Reopen a closed task.")
    p_t_reopen.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_t_reopen.add_argument("-r", "--reason", default="Task reopened", help="Reopen reason.")
    p_t_reopen.add_argument("--by", default="owner", help="Who reopened the task.")
    p_t_reopen.add_argument("--json", action="store_true", help="Output JSON.")

    # 3. spec
    p_spec = sub.add_parser("spec", help="Adopt, draft, or inspect versioned task specifications.")
    spec_sub = p_spec.add_subparsers(dest="spec_action")

    for mode_name, mode_help in (
        ("adopt", "Formally adopt a specification version (validates Markdown links & anchors)."),
        ("draft", "Record a candidate/draft specification (does not become authoritative)."),
    ):
        p_sm = spec_sub.add_parser(mode_name, help=mode_help)
        p_sm.add_argument("file", help="Path to Markdown specification file.")
        p_sm.add_argument("-t", "--task", dest="task_id", help="Task ID (auto-inferred if omitted).")
        p_sm.add_argument("--purpose", default="spec", help="Specification purpose slot (default: spec).")
        p_sm.add_argument("--version", help="Explicit version tag, e.g. v2 (auto-incremented if omitted).")
        p_sm.add_argument("--by", default="owner" if mode_name == "adopt" else "agent", help="Author/approver ID.")
        p_sm.add_argument("-r", "--reason", default=f"{mode_name.capitalize()}ed specification", help="Decision reason.")
        p_sm.add_argument("--effective-at", help="Optional ISO-8601 effective timestamp.")
        p_sm.add_argument("--until", help="Optional ISO-8601 expiry timestamp.")
        p_sm.add_argument("--no-copy", action="store_true", help="Pin file in-place without copying into .devstatus/tasks/.")
        p_sm.add_argument("--json", action="store_true", help="Output JSON.")

    p_s_show = spec_sub.add_parser("show", help="Inspect adopted and draft specifications (supports bi-temporal cutoffs).")
    p_s_show.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_s_show.add_argument("--as-of", help="Effective-time cutoff (ISO-8601).")
    p_s_show.add_argument("--known-at", help="Recorded-time cutoff (ISO-8601).")
    p_s_show.add_argument("--json", action="store_true", help="Output JSON.")

    # 4. log
    p_log = sub.add_parser("log", help="Record progress notes, failed attempts, working choices, or limits.")
    p_log.add_argument("message", nargs="?", help="Note message (optional if --failed/--choice/--decision/--limit used).")
    p_log.add_argument("-t", "--task", dest="task_id", help="Task ID (auto-inferred if omitted).")
    p_log.add_argument("--failed", help="Shortcut to record a FAILED attempt so future sessions avoid repeating it.")
    p_log.add_argument("--choice", help="Shortcut to record a working hypothesis/choice (does not override adopted spec).")
    p_log.add_argument("--decision", help="Shortcut to record a working implementation decision.")
    p_log.add_argument("--limit", metavar="ACTION", help="Shortcut to record a restriction on ACTION (e.g. publish, write, all).")
    p_log.add_argument("--kind", help="Explicit event kind (NOTE, CHOOSE, DECIDE, LIMIT, ATTEMPT, START, RESULT, WITHDRAW, UNDO, REVOKE).")
    p_log.add_argument("--object", default="task", help="Scoped object name within the task (default: task).")
    p_log.add_argument("--actor", default="agent", help="Actor identifier.")
    p_log.add_argument("--ref", help="Referenced event ID (for RESULT, WITHDRAW, UNDO, REVOKE).")
    p_log.add_argument("--outcome", help="Outcome for ATTEMPT/RESULT/CHECK (PASS, FAIL, FAILED, BLOCKED, INTERRUPTED).")
    p_log.add_argument("--evidence", help="Supporting error snippet or log pointer.")
    p_log.add_argument("--next", dest="next_step", help="Recommended next step for successor agents.")
    p_log.add_argument("--effective-at", help="Optional ISO-8601 effective timestamp.")
    p_log.add_argument("--until", help="Optional ISO-8601 expiry timestamp.")
    p_log.add_argument("--cursor", help="Optional optimistic concurrency journal cursor.")
    p_log.add_argument("--json", action="store_true", help="Output JSON.")

    # 5. verify
    p_ver = sub.add_parser("verify", help="Run verification command and emit a hash-pinned receipt.json.")
    p_ver.add_argument("-t", "--task", dest="task_id", help="Task ID (auto-inferred if omitted).")
    p_ver.add_argument("--timeout", type=int, default=600, help="Command timeout in seconds (default: 600).")
    p_ver.add_argument("--json", action="store_true", help="Output JSON.")
    p_ver.add_argument("cmd", nargs=argparse.REMAINDER, help="Verification command (pass after `--`).")

    # 6. brief & status
    for alias, desc in (
        ("brief", "Print <=1,500-char (~400-token) prompt-cache-safe handoff capsule."),
        ("status", "Show concise status capsule for the active task."),
    ):
        p_b = sub.add_parser(alias, help=desc)
        p_b.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
        p_b.add_argument("--if-changed", metavar="STATE_SHA256", help="Emit nothing / unchanged flag if state digest matches.")
        p_b.add_argument("--json", action="store_true", help="Output JSON.")

    # 7. handoff
    p_hnd = sub.add_parser("handoff", help="Assemble full <=32 KiB proof-carrying handoff packet.")
    p_hnd.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_hnd.add_argument("--if-changed", metavar="STATE_SHA256", help="Return compact {unchanged: true} if digest matches.")
    p_hnd.add_argument("--unbounded", action="store_true", help="Include full event list without 32 KiB pruning.")
    p_hnd.add_argument("--json", action="store_true", help="Output JSON (default for handoff unless --text).")
    p_hnd.add_argument("--text", action="store_true", help="Render human-readable capsule instead of JSON.")

    # 8. guard
    p_grd = sub.add_parser("guard", help="Fast pre-tool write guard and turn-completion gate (exits 2 when blocked).")
    p_grd.add_argument("-t", "--task", dest="task_id", help="Task ID (auto-inferred if omitted).")
    p_grd.add_argument("--write", metavar="PATH", help="Check if editing/writing PATH is permitted.")
    p_grd.add_argument("--stop", action="store_true", help="Check if completing the agent turn is permitted.")
    p_grd.add_argument("--cc-hook", action="store_true", help="Parse Claude Code lifecycle hook JSON from stdin.")
    p_grd.add_argument("--json", action="store_true", help="Output JSON.")

    # 9. search (FTS5)
    p_srch = sub.add_parser("search", help="Sub-millisecond FTS5 search across task decisions and failed attempts.")
    p_srch.add_argument("query", help="Search keywords.")
    p_srch.add_argument("-t", "--task", dest="task_id", help="Filter to a single task ID.")
    p_srch.add_argument("--limit", type=int, default=15, help="Max results (default: 15).")
    p_srch.add_argument("--json", action="store_true", help="Output JSON.")

    # 10. history (bi-temporal journal view)
    p_hist = sub.add_parser("history", help="Inspect ordered journal events with optional bi-temporal cutoffs.")
    p_hist.add_argument("task_id", nargs="?", help="Task ID (auto-inferred if omitted).")
    p_hist.add_argument("--as-of", help="Effective-time cutoff (ISO-8601).")
    p_hist.add_argument("--known-at", help="Recorded-time cutoff (ISO-8601).")
    p_hist.add_argument("--json", action="store_true", help="Output JSON.")

    return parser


def run_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cwd = Path(args.cwd).resolve()

    if not args.subcommand:
        parser.print_help()
        return EXIT_INVALID_ARGS

    # Guard --cc-hook handles uninitialized directories gracefully
    if args.subcommand == "guard" and args.cc_hook:
        return _handle_cc_hook(cwd, args.json)

    # 1. init
    if args.subcommand == "init":
        repos_map: Optional[Dict[str, str]] = None
        if args.repo:
            repos_map = {}
            for item in args.repo:
                if "=" not in item:
                    raise ValidationError("INVALID_REPO_ARG", f"Expected ID=REL_PATH in `--repo {item}`.")
                rid, _, rel = item.partition("=")
                repos_map[rid.strip()] = rel.strip()

        store, created = init_store(cwd, project_name=args.project, repositories=repos_map)
        installed_hosts: Dict[str, str] = {}
        if args.host:
            h_home = Path(args.hermes_home).expanduser() if args.hermes_home else None
            installed_hosts = install_hosts(store, args.host, hermes_home=h_home)

        payload = {
            "ok": True,
            "created": created,
            "project": store.project_name,
            "workspace_root": str(store.workspace_root),
            "contract_dir": str(store.contract_dir),
            "runtime_dir": str(store.runtime_dir),
            "repositories": {k: str(v) for k, v in store.repositories.items()},
            "hosts_installed": installed_hosts,
        }
        if args.json:
            _print_json(payload)
        else:
            verb = "Initialized" if created else "Reconciled"
            print(f"{verb} DevStatus project '{store.project_name}' at {store.workspace_root}")
            print(f"  Git-tracked contracts : {store.contract_dir}")
            print(f"  Worktree-shared state : {store.runtime_dir}")
            if installed_hosts:
                print("  Host integrations     : " + ", ".join(f"{k} -> {v}" for k, v in installed_hosts.items()))
        return EXIT_OK

    store = open_store(cwd)

    # 2. task
    if args.subcommand == "task":
        act = args.task_action
        if not act:
            raise ValidationError("MISSING_TASK_ACTION", "Specify a task action: new, list, show, claim, release, pause, resume, close, reopen.")

        if act == "new":
            doc = create_task(
                store,
                args.task_id,
                args.title,
                description=args.desc,
                scope=args.scope,
                repositories=args.repo or None,
                depends_on=args.depends_on,
                required_specs=args.require_spec,
                verify_cmd=args.verify_cmd,
            )
            claim = claim_task(store, args.task_id) if args.claim else None
            if args.json:
                _print_json({"ok": True, "task": doc, "claim": claim})
            else:
                print(f"Created task {doc['id']}: {safe_display(doc['title'])}")
                if doc["scope"]:
                    print("  Scope: " + ", ".join(doc["scope"]))
                if claim:
                    print(f"  Claimed in worktree: {claim['worktree']}")
            return EXIT_OK

        if act == "list":
            rows = list_tasks(store)
            if args.json:
                _print_json({"ok": True, "project": store.project_name, "tasks": rows})
            elif not rows:
                print("No tasks registered. Run `devstatus task new <ID> <TITLE>`.")
            else:
                for r in rows:
                    c = r["claim"]
                    claim_tag = f" [claimed: {c['owner']}@{Path(c['worktree']).name}]" if c else ""
                    print(f"{r['id']:<12} {r['state']:<8} verify={r['last_receipt_verdict']:<8} {safe_display(r['title'])}{claim_tag}")
            return EXIT_OK

        tid = infer_task_id(store, getattr(args, "task_id", None))

        if act == "show":
            packet = assemble_handoff(store, tid)
            if args.json:
                _print_json(packet)
            else:
                print(render_brief(packet))
            return EXIT_OK

        if act == "claim":
            claim = claim_task(store, tid, owner=args.owner, force=args.force)
            if args.json:
                _print_json({"ok": True, "claim": claim})
            else:
                print(f"Claimed {tid} for {claim['owner']} in worktree {claim['worktree']}")
            return EXIT_OK

        if act == "release":
            released = release_task(store, tid, force=args.force)
            if args.json:
                _print_json({"ok": True, "task_id": tid, "released": released})
            else:
                print(f"Released claim on {tid}" if released else f"No active claim on {tid}")
            return EXIT_OK

        if act in ("pause", "resume", "close", "reopen"):
            target_state = {"pause": "PAUSED", "resume": "ACTIVE", "close": "CLOSED", "reopen": "ACTIVE"}[act]
            doc = set_task_control(
                store,
                tid,
                target_state,
                reason=args.reason,
                by=args.by,
                force=getattr(args, "force", False),
            )
            if args.json:
                _print_json({"ok": True, "task": doc})
            else:
                print(f"Task {tid} -> {doc['control']['state']} ({safe_display(doc['control']['reason'])})")
            return EXIT_OK

    # 3. spec
    if args.subcommand == "spec":
        s_act = args.spec_action
        if not s_act:
            raise ValidationError("MISSING_SPEC_ACTION", "Specify a spec action: adopt, draft, or show.")
        tid = infer_task_id(store, getattr(args, "task_id", None))

        if s_act in ("adopt", "draft"):
            src = (cwd / args.file).resolve() if not Path(args.file).is_absolute() else Path(args.file).resolve()
            res = record_spec_decision(
                store,
                tid,
                source_file=src,
                purpose=args.purpose,
                kind="ADOPT" if s_act == "adopt" else "DRAFT",
                version=args.version,
                by=args.by,
                reason=args.reason,
                effective_at=args.effective_at,
                until=args.until,
                copy_into_task=not args.no_copy,
            )
            if args.json:
                _print_json({"ok": True, "decision": res})
            else:
                print(f"Recorded {res['kind']} {res['purpose']}@{res['version']} for {tid} ({res['path']})")
            return EXIT_OK

        if s_act == "show":
            t_doc = load_task(store, tid)
            view = inspect_specs(
                store,
                tid,
                required_purposes=t_doc.get("required_specs") or [],
                as_of=args.as_of,
                known_at=args.known_at,
            )
            if args.json:
                _print_json(view)
            else:
                print(f"Task {tid} specifications — status: {view['status']}")
                for purpose, info in view["purposes"].items():
                    cur = info["current"]
                    if cur:
                        print(f"  [{purpose}] ADOPTED {cur['version']} ({cur['integrity']}) -> {cur['path']}")
                    elif info["latest_draft"]:
                        d = info["latest_draft"]
                        print(f"  [{purpose}] DRAFT ONLY {d['version']} -> {d['path']}")
                    else:
                        print(f"  [{purpose}] UNSPECIFIED")
                for iss in view["issues"]:
                    print(f"  Issue: {iss}")
            return EXIT_OK

    # 4. log
    if args.subcommand == "log":
        explicit_tid = args.task_id
        msg_arg = args.message
        known_tasks = set(store.list_task_ids())
        if (
            explicit_tid is None
            and msg_arg
            and (args.failed or args.choice or args.decision)
            and msg_arg in known_tasks
        ):
            explicit_tid = msg_arg
            msg_arg = None

        tid = infer_task_id(store, explicit_tid)
        load_task(store, tid)  # verify task exists

        kind = args.kind.upper() if args.kind else "NOTE"
        text = msg_arg or ""
        outcome = args.outcome
        action = None

        if args.failed:
            kind = "ATTEMPT"
            outcome = outcome or "FAILED"
            text = args.failed
        elif args.choice:
            kind = "CHOOSE"
            text = args.choice
        elif args.decision:
            kind = "DECIDE"
            text = args.decision
        elif args.limit:
            kind = "LIMIT"
            action = args.limit
            if not text:
                raise ValidationError("MISSING_LIMIT_TEXT", "Provide a reason message when setting `--limit <ACTION>`.")

        snap = capture_workspace(store)
        item: Dict[str, Any] = {
            "kind": kind,
            "object": args.object,
            "actor": args.actor,
            "text": text,
            "ref": args.ref,
            "outcome": outcome,
            "evidence": args.evidence,
            "action": action,
            "next_step": args.next_step,
            "effective_at": args.effective_at,
            "until": args.until,
        }
        res = TaskJournal(store, tid).append(
            {k: v for k, v in item.items() if v is not None},
            origin="HUMAN" if args.actor == "owner" else "AGENT",
            cursor=args.cursor,
            workspace_sha256=snap.workspace_sha256,
        )
        if args.json:
            _print_json({"ok": True, **res})
        else:
            ev = res["event"]["item"]
            print(f"Logged #{res['count']} [{ev['kind']}] ({ev['id']}) on {tid}: {safe_display(ev['text'])}")
        return EXIT_OK

    # 5. verify
    if args.subcommand == "verify":
        raw_cmd = list(args.cmd or [])
        explicit_tid = args.task_id
        if "--" in raw_cmd:
            sep = raw_cmd.index("--")
            prefix_args = raw_cmd[:sep]
            if len(prefix_args) > 1 or (prefix_args and explicit_tid is not None):
                raise ValidationError(
                    "INVALID_VERIFY_ARGS",
                    "Usage: `devstatus verify [TASK_ID] -- <cmd...>` or `devstatus verify -t <TASK_ID> -- <cmd...>`.",
                )
            if prefix_args:
                explicit_tid = prefix_args[0]
            exec_cmd = raw_cmd[sep + 1 :]
        elif len(raw_cmd) == 1 and explicit_tid is None and raw_cmd[0] in set(store.list_task_ids()):
            explicit_tid = raw_cmd[0]
            exec_cmd = []
        else:
            exec_cmd = raw_cmd

        tid = infer_task_id(store, explicit_tid)
        report = run_verification(store, tid, exec_cmd, timeout_seconds=args.timeout)
        if args.json:
            _print_json(report)
        else:
            print(
                f"Verify {tid}: {report['verdict']} / {report['applicability']} "
                f"(exit {report['exit_code']}, {report['duration_ms']}ms) — `{report['command']}`"
            )
            if report["failure_tail"]:
                print(report["failure_tail"])
        if report["verdict"] != "PASS":
            raise BlockedError(
                "VERIFICATION_FAILED",
                f"Verification failed for task '{tid}' (`{report['command']}`, exit {report['exit_code']}).",
                details={"verdict": report["verdict"], "applicability": report["applicability"]},
            )
        return EXIT_OK

    # 6. brief / status
    if args.subcommand in ("brief", "status"):
        tid = infer_task_id(store, args.task_id)
        packet = assemble_handoff(store, tid)
        if args.if_changed and args.if_changed == packet["state_sha256"]:
            if args.json:
                _print_json({"unchanged": True, "task_id": tid, "state_sha256": packet["state_sha256"]}, compact=True)
            return EXIT_OK
        capsule = render_brief(packet)
        if args.json:
            _print_json(
                {
                    "unchanged": False,
                    "task_id": tid,
                    "state_sha256": packet["state_sha256"],
                    "can_continue": packet["can_continue"],
                    "brief": capsule,
                }
            )
        else:
            print(capsule)
        return EXIT_OK

    # 7. handoff
    if args.subcommand == "handoff":
        tid = infer_task_id(store, args.task_id)
        packet = assemble_handoff(store, tid, bounded=not args.unbounded)
        if args.if_changed and args.if_changed == packet["state_sha256"]:
            _print_json({"unchanged": True, "task_id": tid, "state_sha256": packet["state_sha256"]}, compact=True)
            return EXIT_OK
        if args.text and not args.json:
            print(render_brief(packet))
        else:
            _print_json(packet)
        return EXIT_OK

    # 8. guard
    if args.subcommand == "guard":
        tid = _resolve_optional_task(store, args.task_id) if args.task_id is None else infer_task_id(store, args.task_id)
        result: Dict[str, Any] = {"allowed": True, "task_id": tid}
        if args.write:
            result = check_write_guard(store, tid, args.write, base_dir=cwd)
        if args.stop:
            result = check_stop_guard(store, tid)
        if not args.write and not args.stop and tid is not None:
            packet = assemble_handoff(store, tid)
            if not packet["can_continue"]:
                first = packet["blockers"][0]
                raise BlockedError(first["code"], packet["next_step"], details={"blockers": packet["blockers"]})
            result = {"allowed": True, "task_id": tid, "state_sha256": packet["state_sha256"]}
        if args.json:
            _print_json(result)
        else:
            print(f"ALLOW ({tid or 'unscoped'})")
        return EXIT_OK

    # 9. search
    if args.subcommand == "search":
        # Ensure known journals are indexed in FTS5 before searching
        target_ids = [infer_task_id(store, args.task_id)] if args.task_id else store.list_task_ids()
        for t in target_ids:
            TaskJournal(store, t).show()
        with StateCache(store.cache_db) as cache:
            hits = cache.search_events(args.query, task_id=target_ids[0] if args.task_id else None, limit=args.limit)
        if args.json:
            _print_json({"ok": True, "query": args.query, "hits": hits})
        elif not hits:
            print(f"No matching events for '{args.query}'.")
        else:
            for h in hits:
                out_tag = f" ({h['outcome']})" if h["outcome"] else ""
                print(f"[{h['task_id']} #{h['n']} {h['kind']}{out_tag}] {safe_display(h['text'])}")
        return EXIT_OK

    # 10. history
    if args.subcommand == "history":
        tid = infer_task_id(store, args.task_id)
        snap = capture_workspace(store)
        view = TaskJournal(store, tid).show(
            as_of=args.as_of,
            known_at=args.known_at,
            current_workspace_sha256=snap.workspace_sha256 if (not args.as_of and not args.known_at) else None,
        )
        if args.json:
            _print_json(view)
        else:
            print(f"Journal {tid} — {view['count']} events (head: {view['head'] or 'empty'})")
            for r in view["state"]["history"]:
                out_part = f"/{r['outcome']}" if r.get("outcome") else ""
                act_part = "active" if r["active"] else r["applicability"].lower()
                print(f"  #{r['n']:<3} [{r['kind']}{out_part}] ({act_part}) {r['id']}: {safe_display(r['text'])}")
        return EXIT_OK

    raise ValidationError("UNKNOWN_COMMAND", f"Unknown subcommand '{args.subcommand}'.")


def entrypoint(argv: Optional[Sequence[str]] = None) -> None:
    raw_argv = list(argv if argv is not None else sys.argv[1:])
    as_json = "--json" in raw_argv
    is_cc_hook = "--cc-hook" in raw_argv
    try:
        code = run_cli(raw_argv)
        raise SystemExit(code)
    except DevStatusError as err:
        if as_json and not is_cc_hook:
            _print_json(err.to_dict())
        else:
            print(f"[DevStatus {err.code}] {err.message}", file=sys.stderr)
        raise SystemExit(err.exit_code)
    except SystemExit as exc:
        # argparse usage error exits with 2 by default; remap to EXIT_INVALID_ARGS (4) so 2 is strictly EXIT_BLOCKED!
        if exc.code == 2:
            raise SystemExit(EXIT_INVALID_ARGS)
        raise
