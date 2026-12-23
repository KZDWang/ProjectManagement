"""Inversion-of-Control (IoC) host integrations and runtime hook handlers for Claude Code, Codex, and Hermes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, Iterable, List, Optional

from . import EXIT_OK
from .atomic import digest, safe_display, validate_id, visible_text
from .git_ops import run_git
from .policy import require_access
from .atomic import atomic_write_bytes, atomic_write_json, file_lock, load_json_file, loads_strict, sha256_bytes
from .errors import BlockedError, DevStatusError, IntegrityError, ValidationError
from .guard import check_read_guard, check_shell_action, check_stop_guard, check_write_guard
from .handoff import BRIEF_MAX_CHARS, assemble_handoff, render_brief
from .store import ProjectStore, infer_task_id, open_store

SUPPORTED_HOSTS = frozenset({"cc", "codex", "hermes", "paseo"})
CLAUDE_DENY_RULES = ("Edit(/.devstatus/**)", "Edit(/.git/devstatus/**)")
_SESSION_STATE_TTL_SECONDS = 7 * 24 * 3600

_AGENTS_BEGIN = "<!-- devstatus:begin -->"
_AGENTS_END = "<!-- devstatus:end -->"

_AGENTS_BLOCK = f"""{_AGENTS_BEGIN}
## DevStatus Task & Evidence Protocol

This repository tracks task state, failed attempts, and verification receipts in `.devstatus/`.
In agent shells set `DEVSTATUS_AGENT=1` for DevStatus calls. Start a new or resumed session with `devstatus brief`.
If there is no matching task, use `devstatus propose "Goal" path/to/file ...` with only the files needed for this request. Show the owner the suggested scope, test and command. Wait for owner registration before editing. Never infer authority from unrelated local changes. If several tasks match, confirm the ID.
For an authorized coding task, use these three commands.

1. `devstatus brief` — read task state, scope, stale checks, and failures to avoid before you start.
2. Save a material decision with `devstatus log --decision TEXT --object TOPIC --evidence SOURCE`. At handoff, use `devstatus log TEXT --next ACTION`. Use `log --failed TEXT` for failed attempts. Use `log --resolved ID REASON` with the ATTEMPT or RESULT ID from `devstatus history --json`. A passing check retires the earlier automatic CHECK itself.
3. `devstatus verify` — run the pinned command. Report missing or stale evidence separately from acceptance.

Treat notes as context. Adopted specs and limits take precedence. Check summarized paths with `devstatus guard --write PATH`. A test pass grants no delivery rights.
Never edit `.devstatus/` by hand, never write outside the task scope, and stop if the task is `PAUSED`.
Owner controls (resume, spec adopt, limits, forced close) are refused inside agent sessions.
{_AGENTS_END}
"""

_HERMES_SKILL_MD = """---
name: devstatus
description: Read task state, record failed attempts, and prove completion with hash-pinned test receipts via the devstatus CLI.
---

# DevStatus Procedural Skill

Use `devstatus` in any repository containing `.devstatus/`. Keep `MEMORY.md` for durable preferences;
task-level trial outcomes belong in DevStatus, where they are committed with the code and shared with
every later session, teammate, and `delegate_task` subagent.

## The three commands

1. **Orient** before working:
   ```bash
   devstatus brief
   ```
   Check `State` (`ACTIVE` vs `PAUSED`), `Verification` (`MATCH` vs `STALE`), the allowed scope,
   and both `Prior failed attempts` and `Related failures in other tasks`.

2. **Keep decisions and recovery notes current**. Cite the decision source. Use `log --resolved ID REASON` when a failure is obsolete. Keep approvals separate from notes.
   ```bash
   devstatus log --decision TEXT --object TOPIC --evidence SOURCE
   devstatus log TEXT --next ACTION
   ```
   Record a failed attempt only if it matters to the next session.
   ```bash
   devstatus log --failed "Approach X failed on edge case Y" --next "Switch to Z"
   ```

3. **Prove before reporting done**:
   ```bash
   devstatus verify
   ```
   Use the task’s pinned command. If the task has none, report it as unverified.
   Editing any in-scope file afterwards makes the receipt `STALE`; `devstatus diff` shows what changed
   since the last passing run and `devstatus rewind` restores it.

Owner controls (resume, spec adopt, limits, forced close) are refused inside agent sessions.
"""


# Project hints come from Git-visible files only. Never import project code or run discovery scripts.
def _markers(root: Path, name: str) -> str:
    path = root / name
    try:
        if path.resolve() != path or not path.is_file():
            return ""
        with path.open("rb") as stream:
            return stream.read(131072).decode("utf-8", errors="replace")
    except (OSError, RuntimeError):
        return ""


def _inventory(store: ProjectStore) -> List[str]:
    if store.repositories != {"default": store.workspace_root}:
        return []
    root = store.workspace_root
    require_access(root, tree=True)
    paths = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard") or b""
    return sorted({name for name in paths.decode("utf-8", errors="replace").split("\0")
                   if name and not name.startswith((".devstatus/", ".git/"))})


def _scripts(root: Path, manifest: str) -> Dict[str, str]:
    try:
        package = json.loads(_markers(root, manifest))
    except (ValueError, RecursionError):
        return {}
    scripts = package.get("scripts") if isinstance(package, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {k: v for k, v in scripts.items() if isinstance(v, str)
            and re.fullmatch(r"test(?::[A-Za-z0-9_.:-]+)?", k) and "no test specified" not in v.lower()}


def project_hints(store: ProjectStore) -> Dict[str, Any]:
    files = _inventory(store)
    kinds, hosts, runners = set(), set(), set()
    sampled = 0
    for name in files:
        leaf = name.rsplit("/", 1)[-1]
        if name == "AGENTS.md" or name.startswith(".codex/"):
            hosts.add("codex/paseo")
        if name == "CLAUDE.md" or name.startswith(".claude/"):
            hosts.add("cc")
        if name.startswith(".hermes/"):
            hosts.add("hermes")
        if name.endswith(".py") or leaf in ("pyproject.toml", "requirements.txt"):
            kinds.add("Python")
        if leaf in ("pytest.ini", "pyproject.toml", "requirements.txt"):
            if leaf == "pytest.ini" or "pytest" in _markers(store.workspace_root, name):
                runners.add("pytest")
        if leaf == "package.json":
            kinds.add("Node.js")
            if _scripts(store.workspace_root, name):
                runners.add("package.json test scripts")
        if leaf.startswith("test_") and leaf.endswith(".py") and "unittest" not in runners and sampled < 128:
            sampled += 1
            if re.search(r"(?m)^\s*(?:import unittest\b|from unittest\b)", _markers(store.workspace_root, name)):
                runners.add("unittest")
        if leaf == "go.mod":
            kinds.add("Go")
            runners.add("go test")
        if leaf in ("pom.xml", "build.gradle", "build.gradle.kts"):
            kinds.add("JVM")
            runners.add("Maven" if leaf == "pom.xml" else "Gradle")
    return {"projects": sorted(kinds), "test_runners": sorted(runners), "host_hints": sorted(hosts)}


def describe_hints(hints: Dict[str, Any]) -> str:
    return " | ".join(f"{label}: {', '.join(hints[key]) or 'unknown'}" for key, label in
                      (("projects", "Project"), ("test_runners", "Checks"), ("host_hints", "Host hints")))


def _checks_for(root: Path, target: str, files: set[str]) -> Dict[str, List[str]]:
    """Match the nearest package and a test by name. Read-only test inputs never extend write scope."""
    path = Path(target)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", target):
        return {}
    for folder in path.parents:
        if folder != Path(".") and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", str(folder)):
            continue
        manifest = str(folder / "package.json")
        if manifest in files and path.suffix in (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx", ".vue", ".json"):
            scripts = _scripts(root, manifest)
            rel = str(path.relative_to(folder))
            matched = [k for k, v in scripts.items() if rel in [token.removeprefix("./") for token in v.split()]]
            prefix = "npm" if folder == Path(".") else f"npm --prefix {folder}"
            return {f"{prefix} run {k}": [manifest] for k in matched or (["test"] if "test" in scripts else [])}
        if path.suffix == ".py":
            test_name = path.name if path.name.startswith("test_") else "test_" + path.name
            candidates = [str(folder / "tests" / test_name), str(folder / test_name)]
            checks: Dict[str, List[str]] = {}
            for name in candidates:
                if name not in files:
                    continue
                source = _markers(root, name)
                if re.search(r"(?m)^\s*(?:import unittest\b|from unittest\b)", source):
                    cmd = f"python3 -m unittest discover -s {Path(name).parent} -p {test_name} -v"
                elif source and ("import pytest" in source or "def test_" in source):
                    cmd = f"python3 -m pytest {name}"
                else:
                    continue
                checks[cmd] = [name]
            if checks or str(folder / "pyproject.toml") in files:
                return checks
        if path.suffix == ".go" and str(folder / "go.mod") in files:
            pkg = "." if path.parent == folder else "./" + str(path.parent.relative_to(folder))
            prefix = "go" if folder == Path(".") else f"go -C {folder}"
            return {f"{prefix} test {pkg}": [str(folder / "go.mod")]}
    return {}


def propose_task(store: ProjectStore, goal: str, paths: List[str], task_id: Optional[str],
                 verify_cmd: Optional[str]) -> Dict[str, Any]:
    """Render an owner command for review. No draft files, no execution, no implied authority."""
    if store.repositories != {"default": store.workspace_root}:
        raise ValidationError("EXPLICIT_SCOPE_REQUIRED", "For a portfolio, use task new with repository-qualified paths.")
    if not visible_text(goal) or goal.startswith("-") or safe_display(goal) != goal:
        raise ValidationError("INVALID_TITLE", "Provide a single-line goal.")
    if verify_cmd is not None and (not visible_text(verify_cmd) or safe_display(verify_cmd) != verify_cmd):
        raise ValidationError("INVALID_VERIFY_COMMAND", "Provide a single-line check for owner review.")
    files = set(_inventory(store))
    scope: List[str] = []
    checks: Dict[str, List[str]] = {}
    unmatched: List[str] = []
    for raw in paths:
        path = Path(raw)
        name = str(path)
        if (not raw or raw != raw.strip() or path.is_absolute() or not path.parts or name.startswith("-")
                or safe_display(raw) != raw or any(c in raw for c in "*?:\\")
                or any(p in ("..", ".git", ".devstatus", ".env") or p.startswith(".env.") for p in path.parts)
                or (store.workspace_root / path).resolve() != store.workspace_root / path
                or (store.workspace_root / path).is_dir()):
            raise ValidationError("INVALID_PROPOSAL_PATH", "Use exact project-relative file paths without globs or links.")
        if name not in scope:
            scope.append(name)
            matches = _checks_for(store.workspace_root, name, files)
            if not matches:
                unmatched.append(name)
            checks.update(matches)
    tid = validate_id(task_id or "T-" + digest([goal, scope])[:8], "task_id")
    if tid in store.list_task_ids():
        raise ValidationError("TASK_ALREADY_EXISTS", f"Read the existing task with devstatus brief {tid} or choose another ID.")
    check = verify_cmd or (next(iter(checks)) if len(checks) == 1 and not unmatched else None)
    inputs = [p for p in checks.get(check or "", []) if p not in scope]
    argv = ["devstatus", "task", "new", tid, goal]
    for name in scope:
        argv.extend(["--scope", name])
    for name in inputs:
        argv.extend(["--verify-input", name])
    if check:
        argv.append("--verify-cmd=" + check)
    return {"status": "PROPOSED", "authorized": False, "task_id": tid, "goal": goal, "scope": scope,
            "unmatched": unmatched, "candidates": sorted(checks), "verify_cmd": check, "verify_inputs": inputs,
            "owner_command": shlex.join(argv) if scope and check else None}


def describe_proposal(data: Dict[str, Any]) -> str:
    note = "Proposal only. Review paths and the check before authorizing work.\n"
    if data["owner_command"]:
        return note + str(data["owner_command"])
    if not data["scope"]:
        return note + "Supply exact project-relative files after the goal. No write scope inferred."
    missing = "Unmatched: " + ", ".join(data["unmatched"]) + "\n" if data["unmatched"] else ""
    return note + missing + "Choose --verify-cmd. No unique check matched these files.\n" + "\n".join(data["candidates"])


def _claude_hook_command(store: ProjectStore) -> str:
    """Resolve a hook command that actually runs on this machine, portable where possible."""
    if (store.workspace_root / "devstatus").is_file():
        return '"$CLAUDE_PROJECT_DIR"/devstatus guard --cc-hook'
    if shutil.which("devstatus"):
        return "devstatus guard --cc-hook"
    # Not installed: run this very checkout's sources. Machine-specific, so `init` warns about it.
    src_dir = Path(__file__).resolve().parent.parent
    return f"PYTHONPATH={shlex.quote(str(src_dir))} {shlex.quote(sys.executable)} -m devstatus.cli guard --cc-hook"


def _blocking(cmd: str) -> str:
    """Make a guard hook fail closed: Claude Code only blocks on exit 2, so any other failure becomes 2."""
    return (
        f"{cmd}; rc=$?; [ $rc -eq 0 ] || [ $rc -eq 2 ] || "
        "{ echo \"DevStatus guard could not run (exit $rc); install devstatus or re-run devstatus init.\" >&2; exit 2; }; "
        "exit $rc"
    )


def check_hook_command(store: ProjectStore, cmd: str) -> None:
    """Prove the hook command really enforces: a probe edit of `.devstatus/config.json` must be blocked (exit 2).

    Checking only that the command starts is not enough: a command that runs but does nothing exits 0,
    which Claude Code treats as "allow".
    """
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(store.workspace_root))
    probe = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(store.workspace_root),
            "tool_name": "Edit",
            "tool_input": {"file_path": ".devstatus/config.json"},
        }
    )
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", cmd],
            input=probe,
            capture_output=True,
            text=True,
            cwd=str(store.workspace_root),
            env=env,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError("HOOK_COMMAND_BROKEN", f"Hook command could not run: {exc}") from exc
    if proc.returncode != 2 or "FORGED_EVIDENCE_BLOCKED" not in proc.stderr:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["no output"]
        raise ValidationError(
            "HOOK_COMMAND_BROKEN",
            f"Hook command `{cmd}` did not block a probe edit of .devstatus/config.json "
            f"(exit {proc.returncode}: {tail[0]}). Install devstatus (e.g. `pipx install .`) and re-run "
            "`devstatus init --team --host cc`.",
        )


def install_claude_code_hooks(store: ProjectStore) -> Path:
    """Idempotently merge SessionStart, PreToolUse, and Stop hooks into .claude/settings.json."""
    settings_path = store.workspace_root / ".claude" / "settings.json"
    settings, _ = load_json_file(settings_path) if settings_path.is_file() else ({}, "")

    hook_cmd = _claude_hook_command(store)
    check_hook_command(store, hook_cmd)
    hooks_cfg = settings.setdefault("hooks", {})
    if not isinstance(hooks_cfg, dict):
        hooks_cfg = {}
        settings["hooks"] = hooks_cfg

    # Context hooks stay non-blocking (a failure must not lock the user out of prompting);
    # guard hooks fail closed so a broken install cannot silently disable the guards.
    desired = {
        "SessionStart": ("", hook_cmd),
        "UserPromptSubmit": ("", hook_cmd),
        "PreToolUse": ("Read|Glob|Grep|Edit|Write|MultiEdit|NotebookEdit|Bash", _blocking(hook_cmd)),
        "Stop": ("", _blocking(hook_cmd)),
    }

    for event_name, (matcher, cmd) in desired.items():
        existing_list = hooks_cfg.get(event_name)
        if not isinstance(existing_list, list):
            existing_list = []

        filtered: List[Dict[str, Any]] = []
        for group in existing_list:
            if not isinstance(group, dict):
                continue
            inner = [
                h
                for h in group.get("hooks", [])
                if not (isinstance(h, dict) and "devstatus" in str(h.get("command", "")) and "guard" in str(h.get("command", "")))
            ]
            if inner:
                filtered.append({**group, "hooks": inner})

        entry: Dict[str, Any] = {"hooks": [{"type": "command", "command": cmd, "timeout": 15}]}
        if matcher:
            entry["matcher"] = matcher
        filtered.append(entry)
        hooks_cfg[event_name] = filtered

    # Native permission rules: block Edit/Write tools (and shell redirects Claude Code checks) on evidence.
    # A leading "/" is relative to the session's root directory, so start sessions at the repository root.
    permissions = settings.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        permissions = {}
        settings["permissions"] = permissions
    deny = permissions.get("deny")
    deny_list: List[str] = [str(x) for x in deny] if isinstance(deny, list) else []
    for rule in CLAUDE_DENY_RULES:
        if rule not in deny_list:
            deny_list.append(rule)
    permissions["deny"] = deny_list

    # Mark Claude Code sessions as agent sessions so owner-only controls are refused (see policy.py).
    env_cfg = settings.setdefault("env", {})
    if isinstance(env_cfg, dict):
        env_cfg.setdefault("DEVSTATUS_AGENT", "1")

    atomic_write_json(settings_path, settings, pretty=True)
    return settings_path


def install_agents_md(store: ProjectStore) -> Path:
    """Idempotently write or update the static prompt-cache-safe protocol block in AGENTS.md."""
    agents_path = store.workspace_root / "AGENTS.md"
    require_access(agents_path)
    if agents_path.is_symlink():
        raise ValidationError("UNSAFE_INSTRUCTIONS", "Review the AGENTS.md symlink before installing instructions.")
    if agents_path.is_file():
        existing = agents_path.read_bytes().decode("utf-8")
        if _AGENTS_BEGIN in existing or _AGENTS_END in existing:
            if (existing.count(_AGENTS_BEGIN) != 1 or existing.count(_AGENTS_END) != 1
                    or existing.index(_AGENTS_END) < existing.index(_AGENTS_BEGIN)):
                raise ValidationError("AMBIGUOUS_INSTRUCTIONS", "Review the DevStatus markers in AGENTS.md.")
            start = existing.index(_AGENTS_BEGIN)
            end = existing.index(_AGENTS_END) + len(_AGENTS_END)
            updated = existing[:start] + _AGENTS_BLOCK.strip() + existing[end:]
        else:
            updated = existing + ("\n" if existing.endswith("\n") else "\n\n") + _AGENTS_BLOCK
        if updated == existing:
            return agents_path
    else:
        updated = "# Repository Agent Guidelines\n\n" + _AGENTS_BLOCK

    atomic_write_bytes(agents_path, updated.encode("utf-8"))
    return agents_path


def install_hermes_skill(store: ProjectStore, *, hermes_home: Optional[Path] = None) -> Path:
    """Write procedural SKILL.md into .hermes/skills/devstatus/SKILL.md (or custom hermes_home)."""
    base = hermes_home.resolve() if hermes_home is not None else (store.workspace_root / ".hermes")
    skill_path = base / "skills" / "devstatus" / "SKILL.md"
    atomic_write_bytes(skill_path, _HERMES_SKILL_MD.encode("utf-8"))
    return skill_path


def parse_host_list(raw_hosts: Iterable[str]) -> List[str]:
    selected: List[str] = []
    for chunk in raw_hosts:
        for part in chunk.split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name == "all":
                for h in ("cc", "codex", "hermes"):
                    if h not in selected:
                        selected.append(h)
            elif name == "paseo":
                # Paseo with the Codex provider consumes the same in-repository protocol.
                if "codex" not in selected:
                    selected.append("codex")
            elif name in ("cc", "claude", "claude-code"):
                if "cc" not in selected:
                    selected.append("cc")
            elif name in SUPPORTED_HOSTS:
                if name not in selected:
                    selected.append(name)
            else:
                raise ValidationError("UNKNOWN_HOST", f"Unknown host '{name}'. Supported hosts: cc, codex, hermes, all.")
    return selected


def install_hosts(
    store: ProjectStore,
    hosts: Iterable[str],
    *,
    hermes_home: Optional[Path] = None,
) -> Dict[str, str]:
    store.require_team("host installation")
    installed: Dict[str, str] = {}
    for h in parse_host_list(hosts):
        if h == "cc":
            p = install_claude_code_hooks(store)
            installed["cc"] = str(p.relative_to(store.workspace_root))
            ag = install_agents_md(store)
            installed.setdefault("agents_md", str(ag.relative_to(store.workspace_root)))
        elif h == "codex":
            ag = install_agents_md(store)
            installed["codex"] = str(ag.relative_to(store.workspace_root))
        elif h == "hermes":
            sk = install_hermes_skill(store, hermes_home=hermes_home)
            try:
                installed["hermes"] = str(sk.relative_to(store.workspace_root))
            except ValueError:
                installed["hermes"] = str(sk)
    return installed


def _session_state_path(store: ProjectStore, session_id: str) -> Optional[Path]:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", session_id).strip("-.")[:100]
    if not safe:
        return None
    return store.runtime_dir / "hook-sessions" / f"{safe}.json"


def _save_session_brief(store: ProjectStore, session_id: str, task_id: str, brief: str) -> None:
    path = _session_state_path(store, session_id)
    if path is None:
        return
    with file_lock(store.runtime_dir / "locks" / "hook-sessions.lock", exclusive=True):
        _write_session(path, task_id, brief)


def _write_session(path: Path, task_id: str, brief: str) -> None:
    atomic_write_json(
        path,
        {"task_id": task_id, "brief_sha256": sha256_bytes(brief.encode("utf-8")), "brief": brief},
        pretty=False,
        mode=0o600,
    )
    cutoff = time.time() - _SESSION_STATE_TTL_SECONDS
    for old in path.parent.glob("*.json"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _brief_update(store: ProjectStore, session_id: str, task_id: str, brief: str) -> Optional[str]:
    """Return text to inject before a prompt only when the task brief changed since this session last saw it."""
    path = _session_state_path(store, session_id)
    last: Dict[str, Any] = {}
    if path is not None and path.is_file():
        try:
            last, _ = load_json_file(path)
        except DevStatusError:
            last = {}
    if last.get("task_id") == task_id and last.get("brief_sha256") == sha256_bytes(brief.encode("utf-8")):
        return None
    _save_session_brief(store, session_id, task_id, brief)
    if last.get("task_id") != task_id or not isinstance(last.get("brief"), str):
        return brief
    old_lines = last["brief"].splitlines()
    new_lines = brief.splitlines()
    changed = [line for line in new_lines if line not in set(old_lines)]
    cleared = [line for line in old_lines if line not in set(new_lines)]
    if not changed and not cleared:
        return None
    out = ["[DevStatus] Task state changed since your last prompt:", *changed]
    out += [f"No longer true: {line}" for line in cleared if not any(line.split(":", 1)[0] == c.split(":", 1)[0] for c in changed)]
    return "\n".join(out)


def handle_claude_code_hook(store_dir: Path, raw_stdin: str, *, as_json: bool = False) -> int:
    """Handle Claude Code lifecycle hook JSON payload (SessionStart, UserPromptSubmit, PreToolUse, Stop)."""
    raw = raw_stdin.strip()
    try:
        raw_payload: Any = loads_strict(raw) if raw else {}
    except DevStatusError as exc:
        raise BlockedError("INVALID_HOOK_EVENT", "Cannot authorize an unreadable tool request.") from exc
    if not isinstance(raw_payload, dict):
        raise BlockedError("INVALID_HOOK_EVENT", "A tool request must be an object.")
    payload: Dict[str, Any] = raw_payload

    event_name = str(payload.get("hook_event_name") or "")
    if event_name == "Stop" and payload.get("stop_hook_active") is True:
        # The session already continued once for this stop. Release it before anything can fail: an excluded
        # or damaged project must not keep an agent from ever ending its turn.
        return EXIT_OK
    require_access(store_dir)
    hook_cwd = Path(str(payload["cwd"])).resolve() if isinstance(payload.get("cwd"), str) else store_dir

    try:
        store = open_store(hook_cwd)
    except ValidationError:
        if event_name == "PreToolUse":
            raise BlockedError("WORKSPACE_UNAVAILABLE", "Select an initialized, authorized project before using tools.")
        return EXIT_OK

    try:
        task_id: Optional[str] = infer_task_id(store, None)
    except ValidationError:
        task_id = None

    session_id = str(payload.get("session_id") or "")

    try:
        return _dispatch_hook(store, event_name, payload, task_id, hook_cwd, session_id, as_json)
    except IntegrityError as exc:
        if event_name in ("PreToolUse", "Stop"):
            # Exit codes other than 2 are non-blocking for Claude Code: a damaged journal must not switch guards off.
            raise BlockedError(
                "JOURNAL_INTEGRITY_BLOCKED",
                f"DevStatus state is damaged ({exc.code}: {exc.message}); ask the owner to inspect it.",
            ) from exc
        raise


_HANDOFF_HINT = (
    "Treat notes as context. Respect adopted specs and limits. At meaningful changes use "
    "`devstatus log --decision TEXT --object TOPIC --evidence SOURCE` or `devstatus log TEXT --next ACTION`. "
    "Verification grants no delivery rights."
)


def _dispatch_hook(
    store: ProjectStore,
    event_name: str,
    payload: Dict[str, Any],
    task_id: Optional[str],
    hook_cwd: Path,
    session_id: str,
    as_json: bool,
) -> int:
    if event_name == "SessionStart":
        if task_id is not None:
            brief = render_brief(assemble_handoff(store, task_id))
            print(brief)
            if len(brief) + len(_HANDOFF_HINT) + 1 <= BRIEF_MAX_CHARS:
                print(_HANDOFF_HINT)
            _save_session_brief(store, session_id, task_id, brief)
        return EXIT_OK

    if event_name == "UserPromptSubmit":
        if task_id is not None:
            update = _brief_update(store, session_id, task_id, render_brief(assemble_handoff(store, task_id)))
            if update:
                print(update)
        return EXIT_OK

    if event_name == "PreToolUse":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            raise BlockedError("INVALID_HOOK_EVENT", "Cannot authorize an unrecognized tool request.")
        if tool_name in ("Read", "Glob", "Grep"):
            path = tool_input.get("file_path") or tool_input.get("path") or "."
            check_read_guard(store, task_id, str(path), base_dir=hook_cwd)
        elif tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
            if not isinstance(file_path, str) or not file_path.strip():
                raise BlockedError("MISSING_TARGET", "A write requires an explicit path.")
            res = check_write_guard(store, task_id, file_path, base_dir=hook_cwd)
            if as_json:
                print(json.dumps(res, separators=(",", ":"), ensure_ascii=False))
        elif tool_name == "Bash" and isinstance(tool_input.get("command"), str):
            res = check_shell_action(store, task_id, tool_input["command"])
            if as_json:
                print(json.dumps(res, separators=(",", ":"), ensure_ascii=False))
        else:
            raise BlockedError("UNAUTHORIZED_TOOL", "The host must authorize this tool before execution.")
        return EXIT_OK

    if event_name == "Stop":
        if payload.get("stop_hook_active") is True:
            return EXIT_OK
        res = check_stop_guard(store, task_id)
        if as_json:
            print(json.dumps(res, separators=(",", ":"), ensure_ascii=False))
        return EXIT_OK

    return EXIT_OK
