"""Inversion-of-Control (IoC) host integrations for Claude Code, OpenAI Codex, and Hermes Agent."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .atomic import atomic_write_bytes, atomic_write_json, load_json_file
from .errors import ValidationError
from .store import ProjectStore

SUPPORTED_HOSTS = frozenset({"cc", "codex", "hermes"})

_AGENTS_BEGIN = "<!-- devstatus:begin -->"
_AGENTS_END = "<!-- devstatus:end -->"

# Static, zero-timestamp Tier-0 protocol block — 100% prompt-cache friendly!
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
    local_launcher = store.workspace_root / "devstatus"
    if local_launcher.is_file():
        return '"$CLAUDE_PROJECT_DIR"/devstatus guard --cc-hook'
    if shutil.which("devstatus"):
        return "devstatus guard --cc-hook"
    return "python3 -m devstatus.cli guard --cc-hook"


def install_claude_code_hooks(store: ProjectStore) -> Path:
    """Idempotently merge SessionStart, PreToolUse, and Stop hooks into .claude/settings.json."""
    settings_path = store.workspace_root / ".claude" / "settings.json"
    if settings_path.is_file():
        settings, _ = load_json_file(settings_path)
    else:
        settings = {}

    hook_cmd = _claude_hook_command(store)
    hooks_cfg = settings.setdefault("hooks", {})
    if not isinstance(hooks_cfg, dict):
        hooks_cfg = {}
        settings["hooks"] = hooks_cfg

    desired = {
        "SessionStart": {
            "matcher": "",
            "command": hook_cmd,
        },
        "PreToolUse": {
            "matcher": "Edit|Write|MultiEdit|NotebookEdit",
            "command": hook_cmd,
        },
        "Stop": {
            "matcher": "",
            "command": hook_cmd,
        },
    }

    for event_name, spec in desired.items():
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

        entry: Dict[str, Any] = {
            "hooks": [
                {
                    "type": "command",
                    "command": spec["command"],
                    "timeout": 15,
                }
            ]
        }
        if spec["matcher"]:
            entry["matcher"] = spec["matcher"]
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
            before_part = existing[:start].rstrip()
            after_part = existing[end:].lstrip()
            pieces = [p for p in (before_part, _AGENTS_BLOCK.strip(), after_part) if p]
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
                raise ValidationError(
                    "UNKNOWN_HOST",
                    f"Unknown host '{name}'. Supported hosts: cc, codex, hermes, all.",
                )
    return selected


def install_hosts(
    store: ProjectStore,
    hosts: Iterable[str],
    *,
    hermes_home: Optional[Path] = None,
) -> Dict[str, str]:
    installed: Dict[str, str] = {}
    resolved = parse_host_list(hosts)
    for h in resolved:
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
