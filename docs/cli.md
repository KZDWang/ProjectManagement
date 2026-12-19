# Command Reference

All subcommands accept `-C <dir>` / `--cwd <dir>` before the subcommand and `--json` for structured machine output. When `[TASK_ID]` is omitted, DevStatus infers it from:
1. Active claim for the current `git worktree`
2. Current Git branch name (e.g. `feat/T-01-export` -> `T-01`)
3. Sole open task in the project

## Subcommands

| Command | Purpose |
| --- | --- |
| `devstatus init [--project NAME] [--repo ID=PATH ...] [--host cc,codex,hermes\|all]` | Initialize `.devstatus/` and optionally install host hooks/skills. |
| `devstatus task new <ID> <TITLE> [--scope GLOB ...] [--depends-on ID ...] [--require-spec PURPOSE ...] [--verify-cmd CMD] [--claim]` | Create a task contract in `.devstatus/tasks/<ID>/task.json`. |
| `devstatus task list` | List all tasks, verification states, and active worktree claims. |
| `devstatus task show [TASK_ID]` | Display current task status (human capsule or `--json` packet). |
| `devstatus task claim [TASK_ID] [--owner NAME] [--force]` | Atomically claim task in `<git-common-dir>/devstatus/claims.json` and check for cross-worktree scope collisions. |
| `devstatus task release [TASK_ID] [--force]` | Release worktree claim. |
| `devstatus task pause [TASK_ID] -r <REASON> [--by NAME]` | Pause task; blocks further writes via `guard`. |
| `devstatus task resume [TASK_ID] [-r REASON]` | Lift pause and return task to `ACTIVE`. |
| `devstatus task close [TASK_ID] [-r REASON] [--force]` | Close task (requires `VALID_PASS` receipt unless `--force`). |
| `devstatus task reopen [TASK_ID] [-r REASON]` | Reopen a closed task. |
| `devstatus spec adopt [-t TASK_ID] <FILE> [--purpose NAME] [--version VER] [--no-copy]` | Validate Markdown links/anchors and formally adopt specification version. |
| `devstatus spec draft [-t TASK_ID] <FILE> [--purpose NAME] [--version VER]` | Record a draft specification without overriding adopted versions. |
| `devstatus spec show [TASK_ID] [--as-of TS] [--known-at TS]` | Inspect spec adoption chain with optional bi-temporal cutoffs. |
| `devstatus log [-t TASK_ID] [MSG] [--failed TXT] [--choice TXT] [--decision TXT] [--limit ACTION] [--next TXT]` | Append progress notes, failed attempts, working choices, or restrictions to `events.jsonl`. |
| `devstatus verify [-t TASK_ID] [--timeout SEC] [-- CMD ...]` | Run test command with before/after file hashing and write `receipt.json`. |
| `devstatus brief [TASK_ID] [--if-changed SHA256]` | Output ≤1,500-char (~400-token) prompt-cache-safe capsule. |
| `devstatus handoff [TASK_ID] [--if-changed SHA256] [--unbounded]` | Output ≤32 KiB proof-carrying handoff JSON packet. |
| `devstatus guard [-t TASK_ID] [--write PATH] [--stop] [--cc-hook]` | Enforce pause, scope, worktree claim, forged-evidence, and completion gates. |
| `devstatus search <QUERY> [-t TASK_ID] [--limit N]` | Sub-millisecond SQLite FTS5 search across failed attempts and decisions. |
| `devstatus history [TASK_ID] [--as-of TS] [--known-at TS]` | Inspect ordered journal events and bi-temporal projections. |
