"""Unified DevStatus CLI entry point with per-subcommand handler dispatch and deterministic exit codes."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable, Dict, Optional, Sequence

from . import EXIT_INVALID_ARGS, EXIT_OK, __version__
from .atomic import safe_display
from .cache import StateCache
from .errors import BlockedError, DevStatusError, ValidationError
from .guard import check_stop_guard, check_write_guard
from .handoff import assemble_handoff, render_brief
from .hosts import handle_claude_code_hook, install_hosts
from .journal import TaskJournal
from .specs import inspect_specs, record_spec_decision
from .store import ProjectStore, infer_task_id, init_store, open_store
from .tasks import claim_task, create_task, list_tasks, load_task, release_task, set_task_control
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


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------

def _cmd_init(args: argparse.Namespace, cwd: Path) -> int:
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

    if args.json:
        _print_json(
            {
                "ok": True,
                "created": created,
                "project": store.project_name,
                "workspace_root": str(store.workspace_root),
                "contract_dir": str(store.contract_dir),
                "runtime_dir": str(store.runtime_dir),
                "repositories": {k: str(v) for k, v in store.repositories.items()},
                "hosts_installed": installed_hosts,
            }
        )
    else:
        verb = "Initialized" if created else "Reconciled"
        print(f"{verb} DevStatus project '{store.project_name}' at {store.workspace_root}")
        print(f"  Git-tracked contracts : {store.contract_dir}")
        print(f"  Worktree-shared state : {store.runtime_dir}")
        if installed_hosts:
            print("  Host integrations     : " + ", ".join(f"{k} -> {v}" for k, v in installed_hosts.items()))
    return EXIT_OK


def _cmd_task(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    act = args.task_action
    if not act:
        raise ValidationError(
            "MISSING_TASK_ACTION",
            "Specify a task action: new, list, show, claim, release, pause, resume, close, reopen.",
        )

    if act == "new":
        task = create_task(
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
            _print_json({"ok": True, "task": task.to_dict(), "claim": claim.to_dict() if claim else None})
        else:
            print(f"Created task {task.id}: {safe_display(task.title)}")
            if task.scope:
                print("  Scope: " + ", ".join(task.scope))
            if claim:
                print(f"  Claimed in worktree: {claim.worktree}")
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
            _print_json({"ok": True, "claim": claim.to_dict()})
        else:
            print(f"Claimed {tid} for {claim.owner} in worktree {claim.worktree}")
        return EXIT_OK

    if act == "release":
        released = release_task(store, tid, force=args.force)
        if args.json:
            _print_json({"ok": True, "task_id": tid, "released": released})
        else:
            print(f"Released claim on {tid}" if released else f"No active claim on {tid}")
        return EXIT_OK

    target_state = {"pause": "PAUSED", "resume": "ACTIVE", "close": "CLOSED", "reopen": "ACTIVE"}[act]
    updated = set_task_control(
        store,
        tid,
        target_state,
        reason=args.reason,
        by=args.by,
        force=getattr(args, "force", False),
    )
    if args.json:
        _print_json({"ok": True, "task": updated.to_dict()})
    else:
        print(f"Task {tid} -> {updated.control.state} ({safe_display(updated.control.reason)})")
    return EXIT_OK


def _cmd_spec(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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

    task = load_task(store, tid)
    view = inspect_specs(
        store,
        tid,
        required_purposes=list(task.required_specs),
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
                print(f"  [{purpose}] DRAFT ONLY {info['latest_draft']['version']} -> {info['latest_draft']['path']}")
            else:
                print(f"  [{purpose}] UNSPECIFIED")
        for iss in view["issues"]:
            print(f"  Issue: {iss}")
    return EXIT_OK


def _cmd_log(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    explicit_tid = args.task_id
    msg_arg = args.message
    if (
        explicit_tid is None
        and msg_arg
        and (args.failed or args.choice or args.decision)
        and msg_arg in set(store.list_task_ids())
    ):
        explicit_tid = msg_arg
        msg_arg = None

    tid = infer_task_id(store, explicit_tid)
    load_task(store, tid)

    kind = args.kind.upper() if args.kind else "NOTE"
    text = msg_arg or ""
    outcome = args.outcome
    action: Optional[str] = None

    if args.failed:
        kind, outcome, text = "ATTEMPT", outcome or "FAILED", args.failed
    elif args.choice:
        kind, text = "CHOOSE", args.choice
    elif args.decision:
        kind, text = "DECIDE", args.decision
    elif args.limit:
        kind, action = "LIMIT", args.limit
        if not text:
            raise ValidationError("MISSING_LIMIT_TEXT", "Provide a reason message when setting `--limit <ACTION>`.")

    snap = capture_workspace(store)
    raw_item: Dict[str, Any] = {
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
        {k: v for k, v in raw_item.items() if v is not None},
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


def _cmd_verify(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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
        _print_json(report.to_dict())
    else:
        print(
            f"Verify {tid}: {report.verdict} / {report.applicability} "
            f"(exit {report.exit_code}, {report.duration_ms}ms) — `{report.command}`"
        )
        if report.failure_tail:
            print(report.failure_tail)
    if report.verdict != "PASS":
        raise BlockedError(
            "VERIFICATION_FAILED",
            f"Verification failed for task '{tid}' (`{report.command}`, exit {report.exit_code}).",
            details={"verdict": report.verdict, "applicability": report.applicability},
        )
    return EXIT_OK


def _cmd_brief(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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


def _cmd_handoff(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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


def _cmd_guard(args: argparse.Namespace, cwd: Path) -> int:
    if args.cc_hook:
        return handle_claude_code_hook(cwd, sys.stdin.read(), as_json=args.json)

    store = open_store(cwd)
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


def _cmd_search(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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


def _cmd_history(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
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
    p_init.set_defaults(handler=_cmd_init)

    # 2. task
    p_task = sub.add_parser("task", help="Create, list, claim, pause, resume, or close tasks.")
    p_task.set_defaults(handler=_cmd_task)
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
    p_spec.set_defaults(handler=_cmd_spec)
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
    p_log.add_argument("--next", dest="next_step", help="Recommended next step.")
    p_log.add_argument("--effective-at", help="Effective ISO-8601 timestamp.")
    p_log.add_argument("--until", help="Expiry ISO-8601 timestamp.")
    p_log.add_argument("--cursor", help="Optimistic concurrency journal cursor.")
    p_log.add_argument("--json", action="store_true", help="Output JSON.")
    p_log.set_defaults(handler=_cmd_log)

    # 5. verify
    p_ver = sub.add_parser("verify", help="Run verification command and emit a hash-pinned receipt.json.")
    p_ver.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_ver.add_argument("--timeout", type=int, default=600, help="Command timeout in seconds.")
    p_ver.add_argument("--json", action="store_true", help="Output JSON.")
    p_ver.add_argument("cmd", nargs=argparse.REMAINDER, help="Verification command (after `--`).")
    p_ver.set_defaults(handler=_cmd_verify)

    # 6. brief & status
    for alias in ("brief", "status"):
        p_b = sub.add_parser(alias, help="Print <=1,500-char prompt-cache-safe handoff capsule.")
        p_b.add_argument("task_id", nargs="?", help="Task ID.")
        p_b.add_argument("--if-changed", metavar="STATE_SHA256", help="Suppress duplicate output when unchanged.")
        p_b.add_argument("--json", action="store_true", help="Output JSON.")
        p_b.set_defaults(handler=_cmd_brief)

    # 7. handoff
    p_hnd = sub.add_parser("handoff", help="Assemble full <=32 KiB proof-carrying handoff packet.")
    p_hnd.add_argument("task_id", nargs="?", help="Task ID.")
    p_hnd.add_argument("--if-changed", metavar="STATE_SHA256", help="Return compact {unchanged: true} when matched.")
    p_hnd.add_argument("--unbounded", action="store_true", help="Disable 32 KiB pruning.")
    p_hnd.add_argument("--json", action="store_true", help="Output JSON.")
    p_hnd.add_argument("--text", action="store_true", help="Render human capsule.")
    p_hnd.set_defaults(handler=_cmd_handoff)

    # 8. guard
    p_grd = sub.add_parser("guard", help="Fast pre-tool write guard and turn-completion gate (exits 2 when blocked).")
    p_grd.add_argument("-t", "--task", dest="task_id", help="Task ID.")
    p_grd.add_argument("--write", metavar="PATH", help="Check if editing/writing PATH is permitted.")
    p_grd.add_argument("--stop", action="store_true", help="Check if completing the agent turn is permitted.")
    p_grd.add_argument("--cc-hook", action="store_true", help="Parse Claude Code lifecycle hook JSON from stdin.")
    p_grd.add_argument("--json", action="store_true", help="Output JSON.")
    p_grd.set_defaults(handler=_cmd_guard)

    # 9. search
    p_srch = sub.add_parser("search", help="Sub-millisecond FTS5 search across decisions and failed attempts.")
    p_srch.add_argument("query", help="Search keywords.")
    p_srch.add_argument("-t", "--task", dest="task_id", help="Filter to a single task ID.")
    p_srch.add_argument("--limit", type=int, default=15, help="Max results.")
    p_srch.add_argument("--json", action="store_true", help="Output JSON.")
    p_srch.set_defaults(handler=_cmd_search)

    # 10. history
    p_hist = sub.add_parser("history", help="Inspect ordered journal events with optional bi-temporal cutoffs.")
    p_hist.add_argument("task_id", nargs="?", help="Task ID.")
    p_hist.add_argument("--as-of", help="Effective-time cutoff.")
    p_hist.add_argument("--known-at", help="Recorded-time cutoff.")
    p_hist.add_argument("--json", action="store_true", help="Output JSON.")
    p_hist.set_defaults(handler=_cmd_history)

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
            _print_json(err.to_dict())
        else:
            print(f"[DevStatus {err.code}] {err.message}", file=sys.stderr)
        raise SystemExit(err.exit_code)
    except SystemExit as exc:
        if exc.code == 2:
            raise SystemExit(EXIT_INVALID_ARGS)
        raise
