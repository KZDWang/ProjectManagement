# Agent Integration

DevStatus uses an **Inversion-of-Control (IoC)** design tailored for prompt-cache stability and deterministic enforcement across Claude Code, OpenAI Codex, and Hermes Agent.

## Three-Tier Context Budget

1. **Tier 0 — Invariant Protocol (`AGENTS.md`)**: 12 static lines with zero timestamps so prefix KV prompt caches remain 100% intact across turns.
2. **Tier 1 — 400-Token Capsule (`devstatus brief`)**: Hard-capped at 1,500 characters. Injected on `SessionStart` (including `--resume` and post-`/clear`) or polled with `--if-changed <state_sha256>`.
3. **Tier 2 — On-Demand Detail (`devstatus handoff` / `devstatus search`)**: Bounded to 32 KiB (preserving failed attempts, pending runs, and limits while truncating old notes), backed by local SQLite FTS5 keyword search.

## Claude Code Lifecycle Hooks

`devstatus init --host cc` writes four handlers into `.claude/settings.json`:

- **`SessionStart`**: Runs `devstatus guard --cc-hook` -> prints `devstatus brief` to `stdout` so Claude receives verified task facts immediately. This also fires after compaction (`source: "compact"`), so the facts survive a lossy summary.
- **`UserPromptSubmit`**: Prints nothing unless the brief changed since this session last saw it; then prints only the changed lines (for example `Verification: PASS / STALE`). State per session lives in `<git-common-dir>/devstatus/hook-sessions/`.
- **`PreToolUse` (`Edit|Write|MultiEdit|NotebookEdit|Bash`)**: Runs `devstatus guard --cc-hook`. For `Bash`, it blocks commands that write `.devstatus/`, `<git-common-dir>/devstatus/`, or `.claude/settings*.json` (including after `cd` into them, and git subcommands such as `checkout`/`restore`/`rm` on those paths), and commands that change `CLAUDECODE`/`DEVSTATUS_AGENT`. Reads and other `git`/`devstatus` invocations are allowed. This is best effort; `devstatus ci` is the real check. For file tools it reads `tool_input.file_path` and exits with code **`2`** (`EXIT_BLOCKED`) if:
  - The task is `PAUSED` or `CLOSED`
  - Another live `git worktree` holds the claim on the task
  - The target file falls outside the task's `scope`
  - The agent attempts to directly edit `receipt.json` or `decisions.jsonl`
- **`Stop`**: Runs `devstatus guard --cc-hook` -> blocks premature turn completion with exit code **`2`** if verification is `STALE` or `FAILED`, instructing Claude to run `devstatus verify` first.

`init` runs the hook command once and refuses to install one that cannot start. The `PreToolUse` and `Stop` hooks fail closed: if DevStatus cannot run (not installed after a fresh clone, broken config), the hook exits `2` with a message instead of silently allowing the action. `SessionStart` and `UserPromptSubmit` stay non-blocking.

It also adds `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)` to `permissions.deny` (a leading `/` is relative to the session's root directory, so start Claude Code at the repository root) and sets `env.DEVSTATUS_AGENT=1` so owner-only controls are refused. If you enable Claude Code's Bash sandbox, Edit deny rules also restrict sandboxed writes, which blocks `devstatus` itself from writing receipts; let `devstatus` run outside the sandbox.

## OpenAI Codex & Multi-Worktree Orchestration

When running parallel Codex threads (`codex --worktree`), all worktrees share `<git-common-dir>/devstatus/`, and each worktree reads its siblings' journal files live. Codex has no session `env` hook here, so set `DEVSTATUS_AGENT=1` in its shell environment policy if you want owner-only controls refused. Running `devstatus task claim <TASK_ID> --owner codex` prevents two worktree agents from claiming the same task or editing overlapping `scope` paths.

## Hermes Agent Procedural Skill

`devstatus init --host hermes` writes `.hermes/skills/devstatus/SKILL.md` (or use `--hermes-home ~/.hermes` for user-global installation), pairing Hermes's curated `MEMORY.md` with DevStatus's hash-verified task receipts and FTS5 pitfall index.
