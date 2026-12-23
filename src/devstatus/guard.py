"""Deterministic pre-tool write guard and turn-completion gate."""
from __future__ import annotations

from pathlib import Path
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from .acceptance import needs_plan
from .errors import BlockedError
from .evidence import material_pins
from .journal import TaskJournal
from .models import TaskRecord
from .policy import folded_parts, inside, limits_writes, relative_to_root, require_access
from .specs import inspect_specs
from .store import ProjectStore
from .tasks import get_claims, load_task, unmet_dependencies
from .verify import evaluate_receipt
from .workspace import capture_workspace, matches_task_scope, selected_repos


def _locate_repo_for_path(store: ProjectStore, resolved: Path) -> Optional[Tuple[str, str]]:
    """Return (repo_id, rel_posix_path) if `resolved` falls inside one of the workspace repositories."""
    for rid, r_root in store.repositories.items():
        rel = relative_to_root(resolved, r_root)
        if rel is not None:
            return rid, rel.as_posix()
    return None


def check_task_writable(store: ProjectStore, task_id: str, *, action: str = "write") -> TaskRecord:
    """Raise BlockedError unless the task may change files now (not paused/closed, claimed here, deps met, no limit)."""
    task = load_task(store, task_id)
    if task.control.state == "PAUSED":
        raise BlockedError(
            "TASK_PAUSED",
            f"Blocked {action}: task '{task_id}' is PAUSED by {task.control.by} ({task.control.reason}).",
        )
    if task.control.state == "CLOSED":
        raise BlockedError(
            "TASK_CLOSED",
            f"Blocked {action}: task '{task_id}' is CLOSED. Reopen or switch tasks first.",
        )

    own_claim = get_claims(store).get(task_id)
    if own_claim is not None and own_claim.worktree != store.worktree_id:
        raise BlockedError(
            "CLAIMED_BY_OTHER_WORKTREE",
            f"Blocked {action}: task '{task_id}' is currently claimed by another worktree ({own_claim.worktree}).",
        )

    unmet = unmet_dependencies(store, task)
    if unmet:
        names = ", ".join(f"{u['task_id']} ({u['state']})" for u in unmet)
        raise BlockedError(
            "UNMET_DEPENDENCIES",
            f"Blocked {action}: task '{task_id}' waits on unfinished dependencies: {names}.",
        )

    j_view = TaskJournal(store, task_id).show()
    by_id = {r["id"]: r for r in j_view["state"]["history"]}
    for eid in j_view["state"]["limits"].values():
        lim = by_id.get(eid, {})
        if limits_writes(lim.get("action", "all")):
            raise BlockedError(
                "ACTIVE_LIMIT",
                f"Blocked {action}: active limit '{eid}' on task '{task_id}' ({lim.get('text')}).",
            )

    if any(pin.get("withdrawn") for pin in material_pins(store, task_id).values()):
        raise BlockedError("MATERIAL_WITHDRAWN", "Ask the owner to replace the withdrawn task input.")

    return task


def check_read_guard(
    store: ProjectStore, task_id: Optional[str], path: str, *, base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved = ((base_dir or store.workspace_root) / path).resolve()
    require_access(resolved, tree=True)
    location = _locate_repo_for_path(store, resolved)
    if location is None or not task_id or ".git" in folded_parts(Path(location[1])):
        raise BlockedError("READ_NOT_AUTHORIZED", "Select an authorized task and project before reading.")
    task = load_task(store, task_id)
    if location[0] not in selected_repos(store, task.scope, task.repositories):
        raise BlockedError("READ_NOT_AUTHORIZED", "Repository is outside this task. Request access before reading.")
    return {"allowed": True, "task_id": task_id, "path": path}


def check_write_guard(
    store: ProjectStore,
    task_id: Optional[str],
    target_path: str,
    *,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate whether an agent is permitted to edit/write `target_path` right now."""
    anchor = (base_dir or store.workspace_root).resolve()
    resolved = (anchor / target_path).resolve() if not Path(target_path).is_absolute() else Path(target_path).resolve()

    require_access(resolved, tree=True)
    # 1. Always block direct agent edits to .devstatus/**, runtime_dir/**, and .claude/settings.json.
    #    Match by file identity and folded names: `.DEVSTATUS/…` is the same file on a case-insensitive volume.
    if inside(resolved, store.contract_dir, by_name=True) or inside(resolved, store.runtime_dir, by_name=True):
        raise BlockedError(
            "FORGED_EVIDENCE_BLOCKED",
            f"Direct edits to DevStatus state file '{resolved.name}' are forbidden. Use `devstatus` CLI subcommands.",
        )

    claude_settings = [
        (store.workspace_root / ".claude" / name).resolve() for name in ("settings.json", "settings.local.json")
    ]
    if any(inside(resolved, target, by_name=True) for target in claude_settings):
        raise BlockedError(
            "HOOK_TAMPER_BLOCKED",
            "Direct edits to `.claude/settings.json` / `settings.local.json` hook guardrails are blocked.",
        )

    # 2. Enforce workspace containment
    repo_loc = _locate_repo_for_path(store, resolved)
    if repo_loc is None and not inside(resolved, store.workspace_root):
        raise BlockedError(
            "OUTSIDE_WORKSPACE_WRITE",
            f"Blocked write outside workspace '{store.workspace_root}': {resolved}",
        )

    if repo_loc is not None and ".git" in folded_parts(Path(repo_loc[1])):
        raise BlockedError("GIT_METADATA_PROTECTED", "Task write scope does not include Git metadata.")

    # 3. Global cross-worktree claim check — runs even when `task_id` is None!
    claims = get_claims(store)
    repos = store.repositories
    known_repos = set(repos.keys())
    default_repo = "default" if "default" in repos else sorted(repos)[0]

    if repo_loc is not None:
        hit_rid, hit_rel = repo_loc
        for claimed_tid, claim_info in claims.items():
            if claim_info.worktree == store.worktree_id:
                continue
            if not claim_info.scope or matches_task_scope(
                hit_rid,
                hit_rel,
                claim_info.scope,
                default_repo=default_repo,
                known_repos=known_repos,
            ):
                raise BlockedError(
                    "CLAIMED_BY_OTHER_WORKTREE",
                    f"Blocked write to '{hit_rel}': path is locked by task '{claimed_tid}' "
                    f"claimed in worktree '{claim_info.worktree}' (owner: {claim_info.owner}).",
                    details={"conflicting_task": claimed_tid, "claim": claim_info.to_dict()},
                )

    if task_id is None:
        raise BlockedError("TASK_REQUIRED", "Select a registered, authorized task before editing.")

    # 4. Task-specific control, claim, dependency, and limit checks
    task = check_task_writable(store, task_id, action=f"write to '{target_path}'")

    if repo_loc is None or repo_loc[0] not in selected_repos(store, task.scope, task.repositories):
        raise BlockedError("OUT_OF_SCOPE_WRITE", "Repository is outside the task's write authorization.")
    if task.scope:
        allowed_in_scope = False
        if repo_loc is not None:
            hit_rid, hit_rel = repo_loc
            allowed_in_scope = matches_task_scope(
                hit_rid,
                hit_rel,
                task.scope,
                default_repo=default_repo,
                known_repos=known_repos,
            )
        if not allowed_in_scope:
            try:
                disp = resolved.relative_to(store.workspace_root).as_posix()
            except ValueError:
                disp = str(resolved)
            raise BlockedError(
                "OUT_OF_SCOPE_WRITE",
                f"Blocked write to '{disp}': outside task '{task_id}' allowed scope {list(task.scope)}.",
                details={"path": disp, "allowed_scope": list(task.scope)},
            )

    return {"allowed": True, "task_id": task_id, "path": target_path}


_FD_REDIRECT = re.compile(r"\d*>&\d+|\d*>\s*/dev/null")
_PROTECTED = re.compile(r"\.devstatus(?![\w-])|\.git/devstatus|\.claude/settings(?:\.local)?\.json")
_POLICY_NAMES = ("CLAUDECODE", "DEVSTATUS_AGENT")
_ANY_ARG_WRITERS = frozenset({"rm", "rmdir", "touch", "truncate", "chmod", "chown", "tee", "shred", "unlink"})
_TARGET_WRITERS = frozenset({"cp", "install", "rsync", "ln", "scp"})  # only the last argument is written
_READERS = frozenset({"git", "devstatus", "cat", "ls", "head", "tail", "less", "grep", "rg", "wc", "jq", "diff", "stat", "file"})
_INTERPRETERS = frozenset({"python", "python3", "node", "ruby", "perl", "php", "bash", "sh", "zsh"})
_CODE_WRITES = re.compile(
    r"open\([^)]*['\"][wax+]|write_text|write_bytes|\.write\(|shutil\.|os\.(?:remove|unlink|rename|replace|truncate)"
    r"|rmtree|unlink\(|fs\.(?:write|rm|unlink|rename)|File\.write|>"
)
_GIT_PATH_WRITERS = frozenset({"checkout", "restore", "rm", "mv", "clean", "reset"})
_SEGMENT_OPS = frozenset({"&&", "||", ";", "|", "&", "|&", ";;", "(", ")"})
_REDIRECT_OPS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _tokenize(command: str) -> Optional[List[str]]:
    lexer = shlex.shlex(_FD_REDIRECT.sub(" ", command), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return None


def _spoofs_session_role(words: List[str]) -> bool:
    """True for VAR=… prefixes, `env -u/-i`, `unset`, or `export` that change the agent-session markers."""
    i = 0
    while i < len(words) and _ASSIGNMENT.match(words[i]):
        if words[i].split("=", 1)[0] in _POLICY_NAMES:
            return True
        i += 1
    if i >= len(words):
        return False
    cmd, args = Path(words[i]).name, words[i + 1 :]
    if cmd == "env":
        return any(a in ("-i", "--ignore-environment") or a in _POLICY_NAMES or a.split("=", 1)[0] in _POLICY_NAMES for a in args)
    if cmd in ("unset", "export", "declare", "typeset"):
        return any(a.split("=", 1)[0] in _POLICY_NAMES for a in args)
    return False


def _segment_writes_protected(tokens: List[str], inside_protected: bool) -> bool:
    def protected(tok: str) -> bool:
        return bool(_PROTECTED.search(tok)) or (inside_protected and not tok.startswith(("/", "~", "-")))

    for i, tok in enumerate(tokens):
        if tok in _REDIRECT_OPS and i + 1 < len(tokens) and protected(tokens[i + 1]):
            return True
    words = [t for t in tokens if t not in _REDIRECT_OPS]
    while words and _ASSIGNMENT.match(words[0]):
        words = words[1:]
    if not words:
        return False
    cmd, args = Path(words[0]).name, words[1:]
    targets = [a for a in args if not a.startswith("-")]
    if cmd == "git":
        sub = next((a for a in args if not a.startswith("-")), "")
        return sub in _GIT_PATH_WRITERS and any(protected(a) for a in args[args.index(sub) + 1 :]) if sub else False
    if cmd in _READERS:
        return False
    if cmd in _ANY_ARG_WRITERS or cmd == "mv":
        return any(protected(a) for a in targets)
    if cmd in _TARGET_WRITERS:
        return bool(targets) and protected(targets[-1])
    if cmd == "dd":
        return any(a.startswith("of=") and protected(a[3:]) for a in args)
    if cmd == "tar":
        return any(protected(a) for a in args) and any(a.startswith(("-x", "x", "--extract")) or a == "-C" for a in args)
    if cmd in _INTERPRETERS or cmd.startswith("python"):
        return any(protected(a) for a in args) and any(_CODE_WRITES.search(a) for a in args)
    if cmd == "sed":
        return any(a == "-i" or a.startswith("-i") or a == "--in-place" for a in args) and any(protected(a) for a in targets)
    if cmd == "find":
        return any(protected(a) for a in args) and any(a in ("-delete", "-exec", "-execdir") for a in args)
    return False


def check_bash_guard(store: ProjectStore, command: str) -> Dict[str, Any]:
    """Best-effort block of shell commands that write DevStatus evidence/hook config or spoof the session role.

    On its own this check lets reads and ordinary `git`/`devstatus` invocations through. The Claude Code hook
    does not stop here: `check_shell_action` runs this first for the more specific error, then refuses every
    command outside its short DevStatus allowlist. Owner events dropped into the checkout without being
    committed are ignored by journal replay, and `devstatus ci` on a clean checkout is the authoritative check.
    """
    runtime = str(store.runtime_dir)
    tokens = _tokenize(command.replace(runtime, ".git/devstatus"))
    if tokens is None:
        if _PROTECTED.search(command) or runtime in command or any(n in command for n in _POLICY_NAMES):
            raise BlockedError(
                "FORGED_EVIDENCE_BLOCKED",
                "Could not parse a shell command that references DevStatus state; use `devstatus` subcommands instead.",
            )
        return {"allowed": True, "reason": "Command does not reference DevStatus state."}

    inside_protected = False
    segment: List[str] = []
    for tok in tokens + [";"]:
        if tok not in _SEGMENT_OPS:
            segment.append(tok)
            continue
        if segment:
            words = [t for t in segment if t not in _REDIRECT_OPS]
            if _spoofs_session_role(words):
                raise BlockedError(
                    "POLICY_BYPASS_BLOCKED",
                    "Changing CLAUDECODE or DEVSTATUS_AGENT is blocked: owner-only DevStatus controls must be run "
                    "by the owner in their own terminal.",
                )
            if _segment_writes_protected(segment, inside_protected):
                raise BlockedError(
                    "FORGED_EVIDENCE_BLOCKED",
                    "Shell writes to DevStatus state (.devstatus/, <git-common-dir>/devstatus/) or Claude Code "
                    "settings are blocked. Use `devstatus` subcommands instead.",
                    details={"segment": " ".join(segment)[:200]},
                )
            if words and Path(words[0]).name in ("cd", "pushd"):
                dest = words[1] if len(words) > 1 else ""
                inside_protected = bool(_PROTECTED.search(dest)) or (inside_protected and not dest.startswith(("/", "~")) and dest not in ("", ".."))
        segment = []
    return {"allowed": True, "reason": "No write to DevStatus state detected."}


def check_delivery(store: ProjectStore, task_id: str, action: str) -> None:
    """A task never grants permission to send code to another branch or service."""
    state = TaskJournal(store, task_id).show()["state"]
    for row in state["history"]:
        if row["active"] and row["kind"] == "LIMIT" and row.get("action", "all") in ("all", action):
            raise BlockedError("ACTIVE_LIMIT", f"Blocked {action} on {task_id}: {row['text']}")
    raise BlockedError("DELIVERY_NOT_GRANTED", f"Task {task_id} does not authorize {action}. Check separate host approval.")


def check_shell_action(store: ProjectStore, task_id: Optional[str], command: str) -> Dict[str, Any]:
    """Only forward structured, bounded operations. Shell programs need host authorization."""
    result = check_bash_guard(store, command)
    words = _tokenize(command)
    if words and words[0] in {"devstatus", "./devstatus"} and len(words) > 1 and task_id:
        if not any(c in command for c in "$`<>\n;&|()") and "-C" not in words and "--cwd" not in words:
            if words[1] in {"brief", "status", "resume", "handoff", "history", "diff", "verify"}:
                if words[2:] in ([], [task_id], ["-t", task_id]):
                    return result
            if words[1:3] == ["guard", "--write"] and len(words) == 4 and not words[3].startswith("-"):
                return result
            if words[1:] == ["handoff", task_id, "--unbounded"]:
                return result
            if words[1:3] == ["verify", "--base"] and len(words) == 5 and words[4] == task_id and not words[3].startswith("-"):
                return result
            if words[1:] in (["acceptance", "show", task_id], ["capture", task_id, "--show"]):
                return result
            if words[1:4] == ["acceptance", "plan", task_id]:
                options = words[4:]
                if (len(options) % 2 == 0 and "--check" in options[::2] and "--by" in options[::2]
                        and set(options[::2]) <= {"--by", "--check", "--map", "--test-file"}):
                    return result
            if words[1] == "log" and not any(t.startswith(("--task", "-t")) for t in words[2:]):
                # The log stays on the selected task: no other task ID as an option value or as the message.
                others = set(store.list_task_ids()) - {task_id}
                if not any(t.split("=", 1)[-1] in others for t in words[2:]):
                    return result
    raise BlockedError("SHELL_APPROVAL_REQUIRED", "Use a guarded tool or request explicit host approval for this shell operation.")


def check_stop_guard(store: ProjectStore, task_id: Optional[str]) -> Dict[str, Any]:
    """Completion gate for Stop hooks: allow stopping if PAUSED, block premature finish if verification is STALE/FAILED."""
    if task_id is None:
        return {"allowed": True, "reason": "No active task bound."}

    task = load_task(store, task_id)
    if task.control.state in ("PAUSED", "CLOSED"):
        return {"allowed": True, "task_id": task_id, "reason": f"Task is {task.control.state}."}

    if any(pin.get("withdrawn") for pin in material_pins(store, task_id).values()):
        raise BlockedError("MATERIAL_WITHDRAWN", "Ask the owner to replace the withdrawn task input.")
    has_receipt = store.receipt_file(task_id).is_file()
    if not has_receipt and not task.verify_cmd and not needs_plan(store, task, inspect_specs(store, task_id)):
        if task.required_specs and inspect_specs(store, task_id, required_purposes=list(task.required_specs))["issues"]:
            raise BlockedError("SPEC_INCOMPLETE", "Required specifications are incomplete.")
        return {"allowed": True, "task_id": task_id, "reason": "No verification gate configured."}

    snap = capture_workspace(
        store,
        scope_rules=task.scope or None,
        required_repos=task.repositories,
    )
    spec_view = inspect_specs(store, task_id, required_purposes=list(task.required_specs))
    ver = evaluate_receipt(store, task, snap, spec_view)

    if ver.status != "VALID_PASS":
        hint = (f"Run `devstatus verify {task_id}` before stopping." if task.verify_cmd
                else "Ask the owner to pin the verification command.")
        if ver.acceptance.get("coverage_required") and ver.acceptance.get("review") != "REVIEWED":
            hint = f"Check coverage with `devstatus acceptance show {task_id}`."
        reasons = "; ".join(ver.stale_reasons) or f"{ver.verdict}/{ver.applicability}"
        raise BlockedError(
            "VERIFICATION_REQUIRED_BEFORE_STOP",
            f"Cannot finish turn with unverified changes on task '{task_id}' ({reasons}). "
            f"{hint}",
            details={"verification": ver.to_dict(include_receipt=False)},
        )

    return {"allowed": True, "task_id": task_id, "verification": ver.status, "snapshot_warning": ver.snapshot_warning}
