# Agent Integration

DevStatus uses an **Inversion-of-Control (IoC)** design tailored for prompt-cache stability and deterministic enforcement across Claude Code, OpenAI Codex, and Hermes Agent.

## Three-Tier Context Budget

1. **Tier 0 — Invariant Protocol (`AGENTS.md`)**: 12 static lines with zero timestamps so prefix KV prompt caches remain 100% intact across turns.
2. **Tier 1 — 400-Token Capsule (`devstatus brief`)**: Hard-capped at 1,500 characters. Injected on `SessionStart` (including `--resume` and post-`/clear`) or polled with `--if-changed <state_sha256>`.
3. **Tier 2 — On-Demand Detail (`devstatus handoff` / `devstatus search`)**: Bounded to 32 KiB (preserving failed attempts, pending runs, and limits while truncating old notes), backed by local SQLite FTS5 keyword search.

## Claude Code Lifecycle Hooks

`devstatus init --host cc` writes three handlers into `.claude/settings.json`:

- **`SessionStart`**: Runs `devstatus guard --cc-hook` -> prints `devstatus brief` to `stdout` so Claude receives verified task facts immediately.
- **`PreToolUse` (`Edit|Write|MultiEdit`)**: Runs `devstatus guard --cc-hook` -> reads `tool_input.file_path` from `stdin` and exits with code **`2`** (`EXIT_BLOCKED`) if:
  - The task is `PAUSED` or `CLOSED`
  - Another live `git worktree` holds the claim on the task
  - The target file falls outside the task's `scope`
  - The agent attempts to directly edit `receipt.json` or `decisions.jsonl`
- **`Stop`**: Runs `devstatus guard --cc-hook` -> blocks premature turn completion with exit code **`2`** if verification is `STALE` or `FAILED`, instructing Claude to run `devstatus verify` first.

## OpenAI Codex & Multi-Worktree Orchestration

When running parallel Codex threads (`codex --worktree`), all worktrees share `<git-common-dir>/devstatus/`. Running `devstatus task claim <TASK_ID> --owner codex` prevents two worktree agents from claiming the same task or editing overlapping `scope` paths.

## Hermes Agent Procedural Skill

`devstatus init --host hermes` writes `.hermes/skills/devstatus/SKILL.md` (or use `--hermes-home ~/.hermes` for user-global installation), pairing Hermes's curated `MEMORY.md` with DevStatus's hash-verified task receipts and FTS5 pitfall index.
