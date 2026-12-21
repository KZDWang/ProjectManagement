# Agent Integration

Provide the authorized project roots before starting any host. Use `devstatus brief` at session start and after reconnecting. Record decisions with a topic, rationale and source. Save one checkpoint with an actionable next step when handing off. Working notes carry provenance and never authorize operations. Read the full handoff before acting on a shortened scope.

On a read-only checkout, `brief`, `status`, `handoff`, `history`, `task show` and direct guard checks read the committed records and any existing local controls. They hash files in memory and leave the runtime directory untouched. A new machine sees only records shared through Git. Host session hooks that remember the last injected prompt need local runtime storage.

## Context budget

The startup brief has a 1,500-character limit. Long path lists collapse to a count. When restrictions cannot fit safely, the brief instructs the reader to stop and retrieve the unbounded handoff. The ordinary JSON handoff budgets 32 KiB for the current state and selected history. Use `history` for older events and `brief --if-changed STATE_HASH` when polling.

## Paseo with a Codex provider

`devstatus init --host paseo` installs the same in-repository AGENTS.md instructions as `--host codex`. Select the working directory on the machine that executes file operations. After reconnecting, confirm the same task and working tree before resuming. The instructions do not install a daemon, modify remote connections or enforce a sandbox. Set `DEVSTATUS_AGENT=1` in the provider's command environment. Claude Code can consume the same task through its startup hook, and Hermes can follow its skill. A harness can call `devstatus guard --action merge` to see why task verification alone cannot authorize delivery.

## Claude Code Lifecycle Hooks

On an authorized task the agent can use `devstatus brief`, `devstatus log --failed "…" --next "…"` and `devstatus verify`. The last command runs the pinned check without requesting a new approval. Use `devstatus acceptance show TASK_ID` to inspect the checklist. The selected task also accepts `devstatus acceptance plan TASK_ID --by NAME --check ID=COMMAND` and optional `--test-file` arguments. Planning cannot approve a review or run the proposed command.

`devstatus init --host cc` writes four handlers into `.claude/settings.json`:

- **`SessionStart`**: Runs `devstatus guard --cc-hook` -> prints `devstatus brief` to `stdout` so Claude receives verified task facts immediately. This also fires after compaction (`source: "compact"`), so the facts survive a lossy summary.
- **`UserPromptSubmit`**: Prints nothing unless the brief changed since this session last saw it; then prints only the changed lines (for example `Verification: PASS / STALE`). State per session lives in `<git-common-dir>/devstatus/hook-sessions/`.
- **PreToolUse** guards reads and writes using a selected task. The host supplies [allowed and excluded roots](release-checks.md) before any inspection. The Bash hook permits bounded DevStatus queries, logging and pinned verification. Other shell operations need explicit authorization through the host. File tools are blocked when any of these conditions holds.
  - A write targets a `PAUSED` or `CLOSED` task, or no task is selected
  - Another live `git worktree` holds the claim on the task
  - The write falls outside the task scope or the read targets a different repository
  - The agent attempts to directly edit `receipt.json` or `decisions.jsonl`
- **`Stop`**: Runs `devstatus guard --cc-hook` -> blocks premature turn completion with exit code **`2`** if verification is `STALE` or `FAILED`, instructing Claude to run `devstatus verify` first.

`init` runs the hook command once and refuses to install one that cannot start. The `PreToolUse` and `Stop` hooks fail closed: if DevStatus cannot run (not installed after a fresh clone, broken config), the hook exits `2` with a message instead of silently allowing the action. `SessionStart` and `UserPromptSubmit` stay non-blocking.

It also adds `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)` to `permissions.deny` (a leading `/` is relative to the session's root directory, so start Claude Code at the repository root) and sets `env.DEVSTATUS_AGENT=1` so owner-only controls are refused. If you enable Claude Code's Bash sandbox, Edit deny rules also restrict sandboxed writes, which blocks `devstatus` itself from writing receipts; let `devstatus` run outside the sandbox.

## OpenAI Codex & Multi-Worktree Orchestration

When running parallel Codex threads (`codex --worktree`), all worktrees share `<git-common-dir>/devstatus/`, and each worktree reads its siblings' journal files live. Codex has no session `env` hook here, so set `DEVSTATUS_AGENT=1` in its shell environment policy if you want owner-only controls refused. Running `devstatus task claim <TASK_ID> --owner codex` prevents two worktree agents from claiming the same task or editing overlapping `scope` paths.

## Hermes Agent Procedural Skill

`devstatus init --host hermes` writes `.hermes/skills/devstatus/SKILL.md` (or use `--hermes-home ~/.hermes` for user-global installation), pairing Hermes's curated `MEMORY.md` with DevStatus's hash-verified task receipts and FTS5 pitfall index.
