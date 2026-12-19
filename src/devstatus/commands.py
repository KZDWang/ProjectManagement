"""Subcommand handlers for the DevStatus CLI (one `cmd_*` function per subcommand)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, Optional

from . import EXIT_OK
from .atomic import load_json_file, safe_display
from .cache import StateCache
from .errors import BlockedError, ValidationError
from .guard import check_stop_guard, check_task_writable, check_write_guard
from .handoff import assemble_handoff, related_failures, render_brief
from .hosts import handle_claude_code_hook, install_hosts
from .journal import TaskJournal
from .journal_replay import HUMAN_ONLY_EVENT_KINDS
from .policy import require_human, running_in_agent_session
from .snapshots import changes_since_green, diff_since_green, green_warning, rewind_to_green
from .specs import inspect_specs, record_spec_decision
from .store import ProjectStore, infer_task_id, init_store, open_store
from .tasks import claim_task, create_task, list_tasks, load_task, release_task, set_task_control
from .verify import replay_receipt, run_verification
from .workspace import capture_workspace, changed_paths_in_scope


def print_json(data: Any, *, compact: bool = False) -> None:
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

def cmd_init(args: argparse.Namespace, cwd: Path) -> int:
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
        print_json(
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


def cmd_task(args: argparse.Namespace, cwd: Path) -> int:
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
            print_json({"ok": True, "task": task.to_dict(), "claim": claim.to_dict() if claim else None})
        else:
            print(f"Created task {task.id}: {safe_display(task.title)}")
            if task.scope:
                print("  Scope: " + ", ".join(task.scope))
            if claim:
                print(f"  Claimed in worktree: {claim.worktree}")
            for hit in related_failures(store, task):
                print(f"  Related past failure [{hit['task_id']}/{hit['id']}]: {safe_display(hit['text'][:140])}")
        return EXIT_OK

    if act == "list":
        rows = list_tasks(store)
        if args.json:
            print_json({"ok": True, "project": store.project_name, "tasks": rows})
        elif not rows:
            print("No tasks registered. Run `devstatus task new <ID> <TITLE>`.")
        else:
            for r in rows:
                c = r["claim"]
                claim_tag = f" [claimed: {c['owner']}@{Path(c['worktree']).name}]" if c else ""
                if r["needs_recheck"]:
                    wait_tag = " [upstream reopened: re-check]"
                elif r["unmet_dependencies"]:
                    wait_tag = " [waiting on: " + ", ".join(u["task_id"] for u in r["unmet_dependencies"]) + "]"
                else:
                    wait_tag = ""
                print(
                    f"{r['id']:<12} {r['state']:<8} last-verify={r['last_receipt_verdict']:<8} "
                    f"{safe_display(r['title'])}{claim_tag}{wait_tag}"
                )
        return EXIT_OK

    tid = infer_task_id(store, getattr(args, "task_id", None))

    if act == "show":
        packet = assemble_handoff(store, tid)
        if args.json:
            print_json(packet)
        else:
            print(render_brief(packet))
        return EXIT_OK

    if act == "claim":
        if args.force:
            require_human("task claim --force")
        claim = claim_task(store, tid, owner=args.owner, force=args.force)
        if args.json:
            print_json({"ok": True, "claim": claim.to_dict()})
        else:
            print(f"Claimed {tid} for {claim.owner} in worktree {claim.worktree}")
        return EXIT_OK

    if act == "release":
        if args.force:
            require_human("task release --force")
        released = release_task(store, tid, force=args.force)
        if args.json:
            print_json({"ok": True, "task_id": tid, "released": released})
        else:
            print(f"Released claim on {tid}" if released else f"No active claim on {tid}")
        return EXIT_OK

    target_state = {"pause": "PAUSED", "resume": "ACTIVE", "close": "CLOSED", "reopen": "ACTIVE"}[act]
    if act in ("resume", "reopen") or (act == "close" and getattr(args, "force", False)):
        require_human(f"task {act}" + (" --force" if act == "close" else ""))
    if act == "close" and load_task(store, tid).control.state == "PAUSED":
        # Closing would silently override the owner's pause (and drop the task from `devstatus ci`).
        require_human("task close (task is PAUSED)")
    updated = set_task_control(
        store,
        tid,
        target_state,
        reason=args.reason,
        by=args.by,
        force=getattr(args, "force", False),
    )
    if args.json:
        print_json({"ok": True, "task": updated.to_dict()})
    else:
        print(f"Task {tid} -> {updated.control.state} ({safe_display(updated.control.reason)})")
    return EXIT_OK


def cmd_spec(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    s_act = args.spec_action
    if not s_act:
        raise ValidationError("MISSING_SPEC_ACTION", "Specify a spec action: adopt, draft, or show.")
    tid = infer_task_id(store, getattr(args, "task_id", None))

    if s_act in ("adopt", "draft"):
        if s_act == "adopt":
            require_human("spec adopt")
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
            print_json({"ok": True, "decision": res})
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
        print_json(view)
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


def cmd_log(args: argparse.Namespace, cwd: Path) -> int:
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

    if kind in HUMAN_ONLY_EVENT_KINDS:
        require_human(f"log --kind {kind}" if kind != "LIMIT" else "log --limit")
    task = load_task(store, tid)
    paths = list(args.path or [])
    if kind in ("ATTEMPT", "RESULT", "CHECK") and not paths:
        paths = changed_paths_in_scope(store, task)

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
        "paths": paths or None,
    }
    origin = "AGENT" if running_in_agent_session() or args.actor != "owner" else "HUMAN"
    res = TaskJournal(store, tid).append(
        {k: v for k, v in raw_item.items() if v is not None},
        origin=origin,
        cursor=args.cursor,
        workspace_sha256=snap.workspace_sha256,
    )
    if args.json:
        print_json({"ok": True, **res})
    else:
        ev = res["event"]["item"]
        print(f"Logged #{res['count']} [{ev['kind']}] ({ev['id']}) on {tid}: {safe_display(ev['text'])}")
        if res.get("scrubbed"):
            print(
                f"  Redacted the stored copy of {res['scrubbed']}. Text that was already pushed stays in Git history; "
                "rewrite history if it was a secret."
            )
    return EXIT_OK


def cmd_verify(args: argparse.Namespace, cwd: Path) -> int:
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
    if args.json and report.verdict == "PASS":
        print_json(report.to_dict())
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
            details={"verdict": report.verdict, "applicability": report.applicability, "report": report.to_dict()},
        )
    return EXIT_OK


def cmd_brief(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    packet = assemble_handoff(store, tid)
    if args.if_changed and args.if_changed == packet["state_sha256"]:
        if args.json:
            print_json({"unchanged": True, "task_id": tid, "state_sha256": packet["state_sha256"]}, compact=True)
        return EXIT_OK
    capsule = render_brief(packet)
    if args.json:
        print_json(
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


def cmd_handoff(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    packet = assemble_handoff(store, tid, bounded=not args.unbounded)
    if args.if_changed and args.if_changed == packet["state_sha256"]:
        print_json({"unchanged": True, "task_id": tid, "state_sha256": packet["state_sha256"]}, compact=True)
        return EXIT_OK
    if args.text and not args.json:
        print(render_brief(packet))
    else:
        print_json(packet)
    return EXIT_OK


def cmd_guard(args: argparse.Namespace, cwd: Path) -> int:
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
        print_json(result)
    else:
        print(f"ALLOW ({tid or 'unscoped'})")
    return EXIT_OK


def cmd_search(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    target_ids = [infer_task_id(store, args.task_id)] if args.task_id else store.list_task_ids()
    for t in target_ids:
        TaskJournal(store, t).show()
    with StateCache(store.cache_db) as cache:
        hits = cache.search_events(args.query, task_id=target_ids[0] if args.task_id else None, limit=args.limit)
    if args.json:
        print_json({"ok": True, "query": args.query, "hits": hits})
    elif not hits:
        print(f"No matching events for '{args.query}'.")
    else:
        for h in hits:
            out_tag = f" ({h['outcome']})" if h["outcome"] else ""
            print(f"[{h['task_id']} #{h['n']} {h['kind']}{out_tag}] {safe_display(h['text'])}")
    return EXIT_OK


def cmd_history(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    snap = capture_workspace(store)
    view = TaskJournal(store, tid).show(
        as_of=args.as_of,
        known_at=args.known_at,
        current_workspace_sha256=snap.workspace_sha256 if (not args.as_of and not args.known_at) else None,
    )
    if args.json:
        print_json(view)
    else:
        print(f"Journal {tid} — {view['count']} events (head: {view['head'] or 'empty'})")
        for r in view["state"]["history"]:
            out_part = f"/{r['outcome']}" if r.get("outcome") else ""
            act_part = "active" if r["active"] else r["applicability"].lower()
            print(f"  #{r['n']:<3} [{r['kind']}{out_part}] ({act_part}) {r['id']}: {safe_display(r['text'])}")
    return EXIT_OK


def _load_receipt(store: ProjectStore, tid: str) -> Optional[Dict[str, Any]]:
    path = store.receipt_file(tid)
    if not path.is_file():
        return None
    receipt, _ = load_json_file(path)
    return receipt


def cmd_diff(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    task = load_task(store, tid)
    receipt = _load_receipt(store, tid)
    warning = green_warning(receipt)
    if args.json:
        print_json({"ok": True, "task_id": tid, "warning": warning, "changes": changes_since_green(store, task, receipt)})
        return EXIT_OK
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)
    out = diff_since_green(store, task, receipt, stat=args.stat)
    print(out.rstrip() if out.strip() else f"No in-scope changes since the last green verification of {tid}.")
    return EXIT_OK


def cmd_rewind(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    tid = infer_task_id(store, args.task_id)
    task = load_task(store, tid)
    receipt = _load_receipt(store, tid)
    if args.yes:
        # Rewinding rewrites in-scope files, so it obeys the same pause/claim/limit rules as an edit.
        check_task_writable(store, tid, action="rewind")
    warning = green_warning(receipt)
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)
    result = rewind_to_green(store, task, receipt, apply=args.yes)
    if args.json:
        print_json({"ok": True, **result})
        return EXIT_OK
    if not result["changes"]:
        print(f"Nothing to rewind: in-scope files already match the last green snapshot of {tid}.")
        return EXIT_OK
    verb = "Rewound" if result["applied"] else "Would rewind"
    print(f"{verb} {len(result['changes'])} file(s) of {tid} to the last green snapshot:")
    for ch in result["changes"]:
        print(f"  {ch['status']:<8} {ch['display']}")
    if result["applied"]:
        for rid, b in result["backups"].items():
            print(f"  Backup of previous state ({rid}): {b['ref']} @ {b['commit'][:12]}")
            print(f"    undo with: {b['undo']}")
        print(f"Run `devstatus verify {tid}` to refresh the receipt.")
    else:
        print("Dry run. Re-run with --yes to apply (the current state is backed up to a local ref first).")
    return EXIT_OK


def cmd_ci(args: argparse.Namespace, cwd: Path) -> int:
    store = open_store(cwd)
    if args.task_ids:
        target = [infer_task_id(store, t) for t in args.task_ids]
    else:
        target = []
        for tid in store.list_task_ids():
            task = load_task(store, tid)
            if task.control.state == "CLOSED" and not args.all:
                continue
            if task.verify_cmd or store.receipt_file(tid).is_file():
                target.append(tid)
    reports = [
        replay_receipt(
            store,
            tid,
            run=not args.no_run,
            timeout_seconds=args.timeout,
            allow_unpinned=args.allow_unpinned,
        )
        for tid in target
    ]
    failed = [r for r in reports if not r["ok"]]
    if args.json:
        if not failed:
            print_json({"ok": True, "reports": reports})
    else:
        if not reports:
            print("No tasks with verification gates to check.")
        for r in reports:
            mark = "OK  " if r["ok"] else "FAIL"
            detail = "; ".join(r["reasons"]) or (f"re-ran `{r['rerun']['command']}`" if r["rerun"] else "receipt matches")
            print(f"{mark} {r['task_id']:<12} {r['receipt_status']:<10} {safe_display(detail)}")
            for w in r.get("warnings", []):
                print(f"     warning: {safe_display(w)}")
    if failed:
        raise BlockedError(
            "CI_VERIFICATION_FAILED",
            f"{len(failed)} task receipt(s) are not reproducible on this checkout: {', '.join(r['task_id'] for r in failed)}.",
            details={"failed": [r["task_id"] for r in failed], "reports": reports},
        )
    return EXIT_OK
