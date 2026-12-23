# Agent Integration

Provide the authorized project roots before starting any host. Use `devstatus brief` at session start and after reconnecting. Record decisions with a topic, rationale and source. Save one checkpoint with an actionable next step when handing off. Working notes carry provenance and never authorize operations. Read the full handoff before acting on a shortened scope.

On a read-only checkout, `brief`, `status`, `handoff`, `history`, `task show` and direct guard checks read the committed records and any existing local controls. They hash files in memory and leave the runtime directory untouched. A new machine sees only records shared through Git. Host session hooks that remember the last injected prompt need local runtime storage.

## Personal sessions

Use `devstatus resume TASK_ID` in the authorized working directory as an explicit entry point. The command produces read-only text or JSON. It never launches a client, sends data, modifies instructions or grants rights. Set `DEVSTATUS_AGENT=1` for the agent process. Keep the same local state directory on the execution machine. Re-read after a reconnect. A client must check `can_continue`, the actual checkout, allowed actions and write guard before work. An environment variable cannot authenticate an operator.

## Automatic handoff for one task

Run the following in the exact working directory the client will use. Choose one host. An omitted task ID uses normal task selection and fails on ambiguity.

```sh
devstatus connect T
devstatus connect T --host cc
```

Each command prints a settings fragment. It installs nothing. Review the absolute interpreter and DevStatus installation paths first. Use a trusted installation outside any untrusted checkout. Keep the same private state directory available to the hook process. Enable only one task binding for that directory and use one capture source per session.

* **Codex**. Merge the reviewed event groups into the corresponding arrays of a dedicated client profile's `$CODEX_HOME/hooks.json`. Preserve existing entries. Use [Codex hook review](https://developers.openai.com/codex/hooks) to inspect and trust the exact definitions. Confirm the startup context in a new session. An untrusted definition may appear in the list and never execute.
* **Claude Code**. Supply the reviewed JSON via the client's settings for an authorized session. For example, when the checkout and task are already authorized, use `DEVSTATUS_AGENT=1 claude --settings "$(devstatus connect T --host cc)"`. Review the [hook lifecycle](https://code.claude.com/docs/en/hooks). Keep existing guard hooks enabled.
* **Other clients and remote bridges**. Have the host run `devstatus resume T --json` on the execution machine before the first prompt. Check the exit code, worktree, branch, task ID, blockers, `can_continue` and `allowed_actions`. Inject the `brief` field as context. Surface restrictions even when work cannot continue. Store `state_sha256` per session and use `--if-changed HASH` on subsequent prompts. Always request full context after a reconnect. A remote client needs an explicit route to the execution machine. The [Paseo follower](#follow-a-paseo-conversation) collects events separately.

The host decides which projects and agents may use the connection. An approved fragment applies to matching sessions in that client profile. A hook ignores other working directories. A change of branch, task round, storage or scope requires a new preview. To disconnect, remove only the generated groups or stop passing the session settings. Clear observations separately with `devstatus capture T --clear` if desired. No project instructions, shell settings or global configuration are changed by the CLI.

**What runs automatically**

* `SessionStart` supplies the current handoff even if the client reuses a session ID. `UserPromptSubmit` refreshes changed context. A local cache stores up to 64 pairs of session and context fingerprints. A cache miss can repeat a reminder.
* `PreToolUse` records a reported attempt only with a stable tool ID. A matching completion fills in the outcome. Missing completions stay unknown. A pre-tool event cannot establish that the tool ran. Claude Code's failure event is included in its settings. `Stop` can suggest an unconfirmed decision topic. The observer issues no permission decision. Use separate write, stop and delivery guards.
* Uncommitted paths come from a live, scoped Git check even if no events were forwarded. A fresh session can recover these paths after a disconnect. Recent activity gets space ahead of historical events. With no evidence for a decision or result, the agent should flag the gap.

To exercise this without configuring a client, run `python3 examples/demo_walkthrough.py` in DevStatus. The demo invokes the generated startup command on synthetic input and measures context preparation. The [one-minute exercise](product-scope.md#one-minute-handoff-exercise) also includes the time for a new model to interpret the result.

## Optional session capture

Choose an authorized task before starting the session. Forward one live Codex JSON stream from the task's working directory, starting with `thread.started`. Run both commands against the same checkout. Pipe events directly since the input can contain private content. The pipeline consumes Codex stdout and prints the collector's summary. Use a shell with `pipefail` to surface errors from either process.

```sh
set -o pipefail
DEVSTATUS_AGENT=1 codex exec --json "Inspect the current tests" | devstatus capture T
devstatus capture T --show
devstatus resume T
```

A host can instead pipe one JSON object to `devstatus capture T --hook` for a supported `PreToolUse`, `PostToolUse`, `PostToolUseFailure` or `Stop` event. Supply the absolute `cwd`, a `session_id` and a stable `tool_use_id` when available. Run the adapter in that directory. The adapter is silent on success. Keep capture separate from permission checks and report ingestion errors independently. This command installs no hooks or background watchers. A remote bridge must forward authorized events to the machine that operates on the checkout.

### Follow a Paseo conversation

The owner can follow one conversation across turns from a separate terminal. Use the machine where the tools run, the same working directory as the agent, and a trusted Paseo CLI on PATH outside the checkout. This adapter was exercised with Paseo 0.21.4 and a local daemon. It accepts the Codex and codex-remote providers. Personal mode keeps the records outside the project.

1. Confirm the task with `devstatus brief T`. Get the full agent UUID from Paseo and check the directory with `paseo agent inspect "$AGENT_ID"` after assigning the UUID to `AGENT_ID`.
2. Run `devstatus capture T --paseo "$AGENT_ID"` as the owner. Wait for “Following new Paseo tools” before starting work. Keep this terminal open across turns.
3. Press Ctrl+C to stop. This ends the follower and leaves the agent running. Inspect the retained observations with `devstatus capture T --show`. Use `devstatus resume T` in the next session.

The follower requests new tool updates only. A running operation can finish after subscription. It reads structured shell results and individual apply_patch paths. It ignores messages, so this input cannot suggest decisions. Shell results without an exit code stay unknown unless the host reports failure. An observed edit path cannot establish authorship. Always check the actual diff.

The follower checks the agent ID and directory before subscribing and checks the task, branch and write restrictions before saving observations. A different shell directory stops capture. A reported interruption, malformed event or unexpected end stops the follower. When the original task is still writable, the next handoff shows a capture gap. An abrupt process kill may leave no warning. Inspect the workspace, check the task again and restart explicitly. There is no historical backfill, automatic reconnection or persistent installation.

### What the next session sees

* Local runtime storage holds up to 64 observations per checkout, branch, task and work round. Stable operation IDs connect starts and completions. Interrupted commands remain unknown while retained. The brief samples recent events and current in-scope Git changes. A pending path cannot establish authorship.
* Records include time, an opaque session reference, tool category, available exit code or scoped edit path, and the plan and receipt fingerprints at collection. An exact check command or recognized criterion ID can link an observation to a criterion. Replaying past events cannot recreate their original context. Current acceptance comes from the verifier.
* A limited set of explicit English and Chinese assistant statements can suggest a decision topic. For example, “Decision: use unittest for EC-01” can suggest unittest. Other phrasing may be missed. Inspect the source before relying on a suggestion. A suggestion cannot change a specification, approve a test or authorize delivery.
* Capture discards prompts, assistant prose, raw session IDs, command arguments, patch bodies and command output. Paths and task identifiers can still be sensitive. Forward only authorized sessions. Other clients and verification logs have their own retention rules.
* Individual JSON events are limited to 2 MiB. At most 64 observations from one event are considered. Earlier events remain available after an interruption. Stop forwarding to end capture. The owner can run `devstatus capture T --clear` to clear this round's observations. The task journal and verification receipts remain intact.

## Team integrations

The integrations below require team opt-in. The Claude Code installer updates both settings and `AGENTS.md`. Review project changes before sharing them.

## Context budget

The default `brief` has a 1,500-character limit. A fresh `resume` or connected session can use up to 3,200 characters for the brief plus its instructions. Long path lists collapse to a count. When restrictions cannot fit safely, the brief instructs the reader to stop and retrieve the unbounded handoff. The ordinary JSON handoff budgets 32 KiB for the current state and selected history. Use `history` for older events and `brief --if-changed STATE_HASH` when polling.

## Paseo with a Codex provider

`devstatus init --team --host paseo` installs the same in-repository AGENTS.md instructions as `--host codex`. Select the working directory on the machine that executes file operations. After reconnecting, confirm the same task and working tree before resuming. The instructions do not install a daemon, modify remote connections or enforce a sandbox. Set `DEVSTATUS_AGENT=1` in the provider's command environment. Claude Code can consume the same task through its startup hook, and Hermes can follow its skill. A harness can call `devstatus guard --action merge` to see why task verification alone cannot authorize delivery.

## Claude Code Lifecycle Hooks

On an authorized task the agent can use `devstatus brief`, `devstatus log --failed "…" --next "…"` and `devstatus verify`. The last command runs the pinned check without requesting a new approval. Use `devstatus acceptance show TASK_ID` to inspect the checklist. The selected task also accepts `devstatus acceptance plan TASK_ID --by NAME --check ID=COMMAND` and optional `--test-file` arguments. Planning cannot approve a review or run the proposed command.

`devstatus init --team --host cc` writes four handlers into `.claude/settings.json`:

- **`SessionStart`**: Runs `devstatus guard --cc-hook` -> prints `devstatus brief` to `stdout` so Claude receives verified task facts immediately. This also fires after compaction (`source: "compact"`), so the facts survive a lossy summary.
- **`UserPromptSubmit`**: Prints nothing unless the brief changed since this session last saw it; then prints only the changed lines (for example `Verification: PASS / STALE`). State per session lives in `<git-common-dir>/devstatus/hook-sessions/`.
- **PreToolUse** guards reads and writes using a selected task. The host supplies [allowed and excluded roots](release-checks.md) before any inspection. File tools are blocked when any of these conditions holds.
  - A write targets a `PAUSED` or `CLOSED` task, or no task is selected
  - Another live `git worktree` holds the claim on the task
  - The write falls outside the task scope or the read targets a different repository
  - The agent attempts to directly edit `receipt.json` or `decisions.jsonl`. Protected paths are matched by file identity, so another spelling such as `.DEVSTATUS/` on a case-insensitive volume is blocked too
- **Bash** runs only a short list of DevStatus commands for the selected task: `brief`, `status`, `resume`, `handoff`, `history`, `diff`, `verify`, `log`, `guard --write PATH`, `acceptance show`, `acceptance plan` and `capture --show`. A `log` cannot name another task. Every other shell command exits `2`, including `git status`, `ls`, test runners, `devstatus task list`, `devstatus search` and `devstatus propose`. So does a `log` whose text contains shell punctuation such as `(`, `;` or `$`. With no task selected, or two open tasks and no claim, every read and every shell command is blocked. Claude Code treats exit `2` as a denial with no approval prompt, so the session cannot ask for an exception. The owner runs those commands in a separate terminal.
- **`Stop`**: Runs `devstatus guard --cc-hook` -> blocks premature turn completion with exit code **`2`** if verification is `STALE` or `FAILED`, instructing Claude to run `devstatus verify` first. A stop that Claude Code has already continued once (`stop_hook_active`) is always released, even when the project is excluded or cannot be opened.

`init` runs the hook command once and refuses to install one that cannot start. The `PreToolUse` and `Stop` hooks fail closed: if DevStatus cannot run (not installed after a fresh clone, broken config), the hook exits `2` with a message instead of silently allowing the action. `SessionStart` and `UserPromptSubmit` stay non-blocking.

It also adds `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)` to `permissions.deny` (a leading `/` is relative to the session's root directory, so start Claude Code at the repository root) and sets `env.DEVSTATUS_AGENT=1` so owner-only controls are refused. If you enable Claude Code's Bash sandbox, Edit deny rules also restrict sandboxed writes, which blocks `devstatus` itself from writing receipts; let `devstatus` run outside the sandbox.

## OpenAI Codex & Multi-Worktree Orchestration

When running parallel Codex threads (`codex --worktree`), all worktrees share `<git-common-dir>/devstatus/`, and each worktree reads its siblings' journal files live. Codex has no session `env` hook here, so set `DEVSTATUS_AGENT=1` in its shell environment policy if you want owner-only controls refused. Running `devstatus task claim <TASK_ID> --owner codex` prevents two worktree agents from claiming the same task or editing overlapping `scope` paths.

## Hermes Agent Procedural Skill

`devstatus init --team --host hermes` writes `.hermes/skills/devstatus/SKILL.md` (or use `--hermes-home ~/.hermes` for user-global installation), pairing Hermes's curated `MEMORY.md` with DevStatus's hash-verified task receipts and FTS5 pitfall index.
