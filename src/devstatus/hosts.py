"""Inversion-of-Control (IoC) host integrations and runtime hook handlers for Claude Code, Codex, and Hermes."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import Any, Dict, Iterable, List, Optional

from . import EXIT_OK
from .atomic import atomic_write_bytes, atomic_write_json, load_json_file, loads_strict
from .errors import DevStatusError, ValidationError
from .guard import check_stop_guard, check_write_guard
from .handoff import assemble_handoff, render_brief
from .store import ProjectStore, infer_task_id, open_store

SUPPORTED_HOSTS = frozenset({"cc", "codex", "hermes"})

_AGENTS_BEGIN = "<!-- devstatus:begin -->"
_AGENTS_END = "<!-- devstatus:end -->"

_AGENTS_BLOCK = f"""{_AGENTS_BEGIN}
## DevStatus Task & Evidence Protocol

This repository tracks task handoffs, adopted specs, and verification receipts in `.devstatus/`.

1. **Start / Resume**: Run `devstatus brief` to inspect active task state, adopted specs, stale checks, and prior failed attempts.
2. **Worktrees**: Before editing in a parallel worktree, run `devstatus task claim <TASK_ID>` to prevent scope collisions.
3. **Respect Stops**: Never edit files outside the task's allowed `scope`, and stop immediately if a task is `PAUSED`.
4. **Log Pitfalls**: Record failed approaches with `devstatus log -t <TASK_ID> --failed "<what broke>" --next "<next plan>"`.
5. **Prove Before Done**: Never claim completion without a fresh receipt from `devstatus verify -t <TASK_ID> -- <test-command>`.
{_AGENTS_END}
"""

_HERMES_SKILL_MD = """---
name: devstatus
description: Manage proof-carrying coding tasks, cross-worktree claims, adopted specs, and hash-pinned test receipts via the devstatus CLI.
---

# DevStatus Procedural Skill

Use `devstatus` whenever working in a repository containing `.devstatus/` so handoffs across sessions and `delegate_task` subagents rely on verified file hashes rather than unverified notes.

## Routine

1. **Orient (`SessionStart`)**:
   ```bash
   devstatus brief
   ```
   Check `State` (`ACTIVE` vs `PAUSED`), `Adopted specs`, `Verification` (`MATCH` vs `STALE`), and `Prior failed attempts`.

2. **Claim Before Parallel Subagent Work**:
   When delegating or working in a Git worktree, claim the task atomically:
   ```bash
   devstatus task claim <TASK_ID> --owner hermes
   ```

3. **Record Failed Hypotheses & Decisions**:
   Keep `MEMORY.md` lean for durable preferences; write task-level trial outcomes to DevStatus:
   ```bash
   devstatus log -t <TASK_ID> --failed "Approach X failed on edge case Y" --next "Switch to Z"
   ```
   Search past pitfalls across tasks in <1ms:
   ```bash
   devstatus search "edge case keyword"
   ```

4. **Verify With Hash-Pinned Receipt**:
   Before reporting completion, run tests through `devstatus verify`:
   ```bash
   devstatus verify -t <TASK_ID> -- <pytest / npm test / cargo test>
   ```
   If any scoped file is edited afterward, the receipt automatically becomes `STALE` and must be re-verified.
"""


def _claude_hook_command(store: ProjectStore) -> str:
    """Resolve a subdirectory-safe command string for Claude Code settings.json."""
    if (store.workspace_root / "devstatus").is_file():
        return '"$CLAUDE_PROJECT_DIR"/devstatus guard --cc-hook'
    if shutil.which("devstatus"):
        return "devstatus guard --cc-hook"
    return "python3 -m devstatus.cli guard --cc-hook"


def install_claude_code_hooks(store: ProjectStore) -> Path:
    """Idempotently merge SessionStart, PreToolUse, and Stop hooks into .claude/settings.json."""
    settings_path = store.workspace_root / ".claude" / "settings.json"
    settings, _ = load_json_file(settings_path) if settings_path.is_file() else ({}, "")

    hook_cmd = _claude_hook_command(store)
    hooks_cfg = settings.setdefault("hooks", {})
    if not isinstance(hooks_cfg, dict):
        hooks_cfg = {}
        settings["hooks"] = hooks_cfg

    desired = {
        "SessionStart": ("", hook_cmd),
        "PreToolUse": ("Edit|Write|MultiEdit|NotebookEdit", hook_cmd),
        "Stop": ("", hook_cmd),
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

    atomic_write_json(settings_path, settings, pretty=True)
    return settings_path


def install_agents_md(store: ProjectStore) -> Path:
    """Idempotently write or update the static prompt-cache-safe protocol block in AGENTS.md."""
    agents_path = store.workspace_root / "AGENTS.md"
    if agents_path.is_file():
        existing = agents_path.read_text(encoding="utf-8")
        if _AGENTS_BEGIN in existing and _AGENTS_END in existing:
            start = existing.index(_AGENTS_BEGIN)
            end = existing.index(_AGENTS_END) + len(_AGENTS_END)
            pieces = [p for p in (existing[:start].rstrip(), _AGENTS_BLOCK.strip(), existing[end:].lstrip()) if p]
            updated = "\n\n".join(pieces) + "\n"
        else:
            updated = existing.rstrip() + "\n\n" + _AGENTS_BLOCK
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


def handle_claude_code_hook(store_dir: Path, raw_stdin: str, *, as_json: bool = False) -> int:
    """Handle Claude Code lifecycle hook JSON payload (SessionStart, PreToolUse, Stop)."""
    raw = raw_stdin.strip()
    try:
        raw_payload: Any = loads_strict(raw) if raw else {}
    except DevStatusError:
        return EXIT_OK
    if not isinstance(raw_payload, dict):
        return EXIT_OK
    payload: Dict[str, Any] = raw_payload

    event_name = str(payload.get("hook_event_name") or "")
    hook_cwd = Path(str(payload["cwd"])).resolve() if isinstance(payload.get("cwd"), str) else store_dir

    try:
        store = open_store(hook_cwd)
    except ValidationError:
        return EXIT_OK

    try:
        task_id: Optional[str] = infer_task_id(store, None)
    except ValidationError:
        task_id = None

    if event_name == "SessionStart":
        if task_id is not None:
            print(render_brief(assemble_handoff(store, task_id)))
        return EXIT_OK

    if event_name == "PreToolUse":
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") or {}
        if tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit") and isinstance(tool_input, dict):
            file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
            if isinstance(file_path, str) and file_path.strip():
                res = check_write_guard(store, task_id, file_path, base_dir=hook_cwd)
                if as_json:
                    print(json.dumps(res, separators=(",", ":"), ensure_ascii=False))
        return EXIT_OK

    if event_name == "Stop":
        if payload.get("stop_hook_active") is True:
            return EXIT_OK
        res = check_stop_guard(store, task_id)
        if as_json:
            print(json.dumps(res, separators=(",", ":"), ensure_ascii=False))
        return EXIT_OK

    return EXIT_OK
