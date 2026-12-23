# Command Reference

All subcommands accept `-C <dir>` / `--cwd <dir>` before the subcommand and `--json` for structured machine output. When `[TASK_ID]` is omitted, DevStatus infers it from:
1. Active claim for the current `git worktree`
2. Current Git branch name (e.g. `feat/T-01-export` -> `T-01`)
3. Sole open task in the project

## Everyday handoff

In a single Git repository, `devstatus init --preview [--json]` reports project, test runner and client hints without writing config or running scripts. Plain `init` creates external personal state for a new single repository. Shared contracts take precedence. Project integrations and multi-repository setup require `--team`.

Use `devstatus propose GOAL FILE... [--id ID] [--verify-cmd CMD] [--json]` for an owner-reviewed task. Suggestions support conventional Python test names, Node package test scripts and Go modules. The command reads exact paths and returns a proposal only. `owner_command` is empty when the write targets or a single check cannot be established. Review any command before execution. Use `task new` directly for custom scopes or portfolios.

For an authorized task, use `devstatus brief`, `devstatus log --failed "…" --next "…"` when needed and `devstatus verify` to run the pinned command. The owner sets that command at registration or with `devstatus task set-verify TASK_ID --verify-cmd CMD`. See [product scope](product-scope.md).

When a pinned check fails, is stale or has yet to run, the brief pairs the current journal suggestion with the required verification command. Pauses, write restrictions, dependencies and mandatory reviews take priority. A suggestion grants no permission.

## Release checks

Personal mode disables Git recovery snapshots, `diff`, `rewind`, `impact`, `ci` and `verify --base`.

See the [authorization, coverage and change audit walkthrough](release-checks.md), [versioned records](legacy-interfaces.md) and [protected migration](migration.md). Owner operations include initialization, task registration, changing the base command, defining criteria, reviewing coverage, changing impact policy and recording materials or deployments.

## Owner-Only Operations

Inside an agent session (`DEVSTATUS_AGENT=1`, or Claude Code's `CLAUDECODE=1`) these are refused with exit `2`
(`HUMAN_ONLY_OPERATION`): `capture --paseo`, `capture --clear`, `task resume`, `task reopen`, `task close --force`, `task claim/release --force`,
`spec adopt`, `task close` while the task is `PAUSED`, and `log --limit` / `--kind WITHDRAW|REVOKE`. `rewind --yes` obeys the same pause, claim, and limit checks as an edit. Events logged from agent sessions are always
recorded with origin `AGENT`, whatever `--actor` says. Agents need only `brief`, `log --failed/--next`, and `verify`.

## JSON Output on Failure

With `--json`, a failing command prints one error document: `{"ok": false, "error_code": ..., "details": {...}}`.
`verify` puts its report in `details.report`; `ci` puts all task reports in `details.reports` (on success they are under `reports`).

## Subcommands

| Command | Purpose |
| --- | --- |
| `devstatus init [--project NAME]` | Set up private records outside the repository, or use an existing team configuration. |
| `devstatus init --team [--repo ID=PATH ...] [--host NAME]` | Explicitly create repository contracts and optionally install a host integration. |
| `devstatus connect [TASK_ID] [--host codex / cc]` | Preview local [startup and activity hooks](agent-integration.md#automatic-handoff-for-one-task) for one task. Prints JSON and installs nothing. |
| `devstatus capture TASK_ID [--hook / --paseo AGENT_ID / --show / --clear]` | Read a live Codex JSON stream or one hook, follow [one Paseo conversation](agent-integration.md#follow-a-paseo-conversation) as owner, inspect observations or clear them as owner. |
| `devstatus resume [TASK_ID] [--json]` | Produce a read-only prompt with the task brief for an authorized agent. Check worktree, branch, task ID, allowed actions, blockers and can_continue. No task returns a policy block. |
| `devstatus task new <ID> <TITLE> [--scope GLOB ...] [--verify-input GLOB ...] [--depends-on ID ...] [--require-spec PURPOSE ...] [--verify-cmd CMD] [--claim]` | Create a task in the active store. |
| `devstatus task new ID TITLE --scope-from BASE` | Owner shortcut for a reviewed committed diff in a single repository. Inspect the changed paths first. |
| `devstatus task list` | List all tasks, verification states, and active worktree claims. |
| `devstatus task show [TASK_ID]` | Display current task status (human capsule or `--json` packet). |
| `devstatus task claim [TASK_ID] [--owner NAME] [--force]` | Atomically claim task in `<git-common-dir>/devstatus/claims.json` and check for cross-worktree scope collisions. |
| `devstatus task release [TASK_ID] [--force]` | Release worktree claim. |
| `devstatus task pause [TASK_ID] -r <REASON> [--by NAME]` | Pause task; blocks further writes via `guard`. |
| `devstatus task resume [TASK_ID] [-r REASON]` | Lift pause and return task to `ACTIVE`. |
| `devstatus task close [TASK_ID] [-r REASON] [--force]` | `devstatus close` is an alias with the same arguments and checks. Both record `by=agent` in a marked agent session, even with `--by owner`. Ordinary closure respects another worktree’s claim. Refused while any direct or indirect dependency is not done (e.g. an upstream task was reopened). Requires a `VALID_PASS` receipt when a verify command is set; tasks with no verification close with `[closed without verification]` in the reason. `--force` overrides (owner only). |
| `devstatus task reopen [TASK_ID] [-r REASON]` | Reopen a closed task. |
| `devstatus spec adopt [-t TASK_ID] <FILE> [--purpose NAME] [--version VER] [--no-copy]` | Validate Markdown links/anchors and formally adopt specification version. |
| `devstatus spec draft [-t TASK_ID] <FILE> [--purpose NAME] [--version VER]` | Record a draft specification without overriding adopted versions. A version number always names one content: re-using it with different content is refused (`SPEC_VERSION_EXISTS`). |
| `devstatus spec show [TASK_ID] [--as-of TS] [--known-at TS]` | Inspect spec adoption chain with optional bi-temporal cutoffs. |
| `devstatus log [-t TASK_ID] [MSG] [--failed TXT] [--choice TXT] [--decision TXT] [--limit ACTION] [--next TXT] [--path FILE ...]` | Append notes, failed attempts, or working choices as a new `journal/<event_id>.json`. Failed attempts record the in-scope files being worked on (uncommitted changes, else the last commit) for recall in other tasks. `--limit` accepts `all`, `write`, `edit`, `merge`, `commit`, `push`, `publish` or `deploy`; any other word is refused (`UNKNOWN_LIMIT_ACTION`). Options must be spelled in full. |
| `devstatus log TEXT --next ACTION` | Keep the latest checkpoint for this subject and work round. Use `--object "DOC-27 本地链接回归"` for separate notes. Topics accept up to 128 letters, numbers, spaces and `_.-`, starting with a letter or number. Task and event IDs still require ASCII. |
| `devstatus log --resolved ID REASON` | Retire that failure and matching earlier reminders. Preserves history and all verification gates. |
| `devstatus guard --action merge` | Explain the active restriction or missing delivery authorization. Exit 2 in either case. |
| `devstatus verify [--base REF] [TASK_ID] [--json]` or `devstatus verify [-t TASK_ID] [--timeout SEC] [-- CMD ...]` | Run test command with before/after file hashing and write `receipt.json`. With `--base`, also register committed edits after success. |
| `devstatus brief [TASK_ID] [--if-changed SHA256]` | Output ≤1,500-char (~400-token) prompt-cache-safe capsule. |
| `devstatus handoff [TASK_ID] [--if-changed SHA256] [--unbounded]` | Output ≤32 KiB proof-carrying handoff JSON packet. |
| `devstatus guard [-t TASK_ID] [--read PATH] [--write PATH] [--stop] [--cc-hook]` | Enforce pause, scope, worktree claim, forged-evidence, and completion gates. |
| `devstatus search <QUERY> [-t TASK_ID] [--limit N]` | Sub-millisecond SQLite FTS5 search across failed attempts and decisions. |
| `devstatus diff [TASK_ID] [--stat]` | Show in-scope changes made since the last saved passing snapshot. |
| `devstatus rewind [TASK_ID] [--yes]` | Restore in-scope files to the last saved passing snapshot (dry run without `--yes`; backs up the current state first). |
| `devstatus ci [--base REF] [TASK_ID ...] [--no-run] [--all] [--allow-unpinned]` | Audit registration and document requirements, replay receipts and run mandatory and affected feature checks. |
| `devstatus acceptance define/update/plan/review/show TASK_ID` | Use `update --criterion ID=TEXT` or `update --remove ID` for a single item. Share a planned check with `--map CHECK=A,B`. `show` lists current gaps, versions and historical evaluations. |
| `devstatus impact register TASK_ID --base REF` | Bind committed edits within an authorized task to the PR base. Commit the resulting task record before CI. |
| `devstatus impact show/watch/document/exempt/baseline` | Audit an explicit diff or record an owner-approved rule. |
| `devstatus material add/adopt/withdraw/rollback/read/show NAME` | Manage versioned UTF-8 task materials. Read prints the archived bytes. |
| `devstatus deployment source/observe/show ENV` | Register an environment source or inspect historical evidence. |
| `devstatus migration plan/stage/audit/rollback --target PATH` | Rehearse protected upgrades in a separate candidate. |
| `devstatus history [TASK_ID] [--as-of TS] [--known-at TS]` | Inspect ordered journal events and bi-temporal projections. |
