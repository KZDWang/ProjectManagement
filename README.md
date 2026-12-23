# DevStatus

**Resume a coding task with its decisions, allowed scope, failed attempts and test evidence.**

DevStatus is a local Python CLI for coding agents and developers. It uses Git and the Python 3.9+ standard library. Keep your existing issue tracker, review process and CI. You can reuse an issue ID as the task ID. No account, server or background worker is required.

## Try it in another repository

Install once with `uv tool install .` or `pipx install .`. Run `devstatus init --preview` to inspect project hints. In a new single repository, `devstatus init` keeps your records outside the checkout. It leaves the working tree, Git metadata, agent instructions and shell configuration alone. Existing shared projects stay shared.

To hand off without installing hooks, give a fresh agent an explicit instruction to run `devstatus resume` in the authorized checkout. It returns a read-only briefing. The agent should explain the goal, a decision and its source, restrictions, verification status and one next action. Review what will be shared before passing a briefing to another client.

Ask your agent to propose a task with `devstatus propose "Goal" path/to/file`. Review the suggested scope and check before running the printed owner command. On reconnect, run `devstatus brief`. See the [walkthrough](docs/getting-started.md).

## Start with one task

Try the [self-contained demo](examples/demo_walkthrough.py) with `python3 examples/demo_walkthrough.py`. It creates a temporary Git repository, makes a test receipt stale and checks that an owner pause blocks edits.

In a project with an existing Python test suite, the owner sets up an authorized task once. Adjust the scope and command to match your project.

```sh
devstatus init
devstatus task new EXP-1 "Quote CSV fields containing commas" \
  --scope 'src/**' --scope 'tests/**' \
  --verify-cmd 'python3 -m unittest discover -s tests' --claim
```

### Three commands for the agent

```sh
devstatus brief
devstatus log "Quoted fields still need a regression test" --next "Test a comma inside quotes"
devstatus verify
```

Personal state stays on the execution machine and is isolated by checkout and branch. For a shared project, fetch the branch with the team records and run `devstatus brief`. In a checkout of this project use `./devstatus`. Read the current goal, constraints, evidence, and next action before opening files. Inspect a summarized scope using `devstatus handoff` and check the actual target using `devstatus guard --write PATH`.

Use `log` when there is something worth handing off. The command and limits travel with the task. The next session can run `devstatus brief` again. After a file changes, the previous result stays in history and the brief identifies the stale input.

```text
[DevStatus] Task EXP-1: Quote CSV fields containing commas | State: ACTIVE | Round: 1 | Branch: main | Claimed: agent @ this worktree
Task actions: read, edit_in_scope, verify, log | Delivery: NOT_GRANTED
Verification: PASS / STALE (`python3 -m unittest discover -s tests`) — Inputs changed since receipt: src/exporter.py
Work: ACTIVE | Test: STALE | Coverage review: NOT_REVIEWED | Acceptance: NOT_ACCEPTED
Task scope: src/**, tests/**
Checkpoint (task): Quoted fields still need a regression test [AGENT]
Verification inputs: scope + known configs/scripts. Other dependencies unassessed.
Next step: Verification is PASS/STALE. Run `devstatus verify EXP-1`.
```

Cite the source of important working decisions with `devstatus log --decision TEXT --object TOPIC --evidence SOURCE`. Save an obstacle with `log --failed TEXT` and retire its reminder with `log --resolved ID REASON`. The complete history remains available. See the [one-minute handoff exercise](docs/product-scope.md#one-minute-handoff-exercise).

A task can depend on files it cannot edit. Include each [additional verification input](docs/verification.md#read-only-dependencies) with `--verify-input`. Verification grants no permission to merge, push, or release.

See [Getting Started](docs/getting-started.md) for host setup and [product scope](docs/product-scope.md) for the design boundary.

## Resume before a commit

To supply context automatically, preview `devstatus connect EXP-1` for Codex or `devstatus connect EXP-1 --host cc` for Claude Code. After owner review, the client can load the task on startup, refresh it when it changes, and record supported tool attempts. [Set up one checkout](docs/agent-integration.md#automatic-handoff-for-one-task) without editing project instructions. For another client, pass `devstatus resume EXP-1 --json` to its authorized startup adapter. A current list of pending paths is available even without event capture.

When working on an authorized task, forward one live Codex session from the same checkout. The pipeline consumes the agent's JSON output and prints a capture summary.

```sh
set -o pipefail
DEVSTATUS_AGENT=1 codex exec --json "Inspect the CSV export tests without editing" | devstatus capture EXP-1
devstatus resume EXP-1
```

For Paseo, the owner can run `devstatus capture EXP-1 --paseo <full-agent-uuid>` in the same directory on the execution machine. Wait for the ready message, then work in that conversation across turns. Ctrl+C stops the subscription. See [Paseo setup](docs/agent-integration.md#follow-a-paseo-conversation) for the supported tools and reconnect behavior.

The next session sees reported failures, interrupted operations, candidate decisions and pending paths when available. Only the verifier can produce a verification receipt. See [optional session capture](docs/agent-integration.md#optional-session-capture) for privacy, limits and host setup.

## Evaluate the agreed behavior

Give each acceptance criterion an ID. Map the tests that demonstrate it, have a different person review coverage, then run `devstatus verify`. A shared test runs once for all linked criteria. `devstatus acceptance show TASK` shows what passed at the time and what still needs evidence today. See the [worked example](docs/release-checks.md).

## When you need more evidence

| Need | Command |
| --- | --- |
| Inspect the full handoff or the reasons for a decision | `handoff`, `history`, `search` |
| Check a proposed edit or recover from a failing change (team snapshots) | `guard`, `diff`, `rewind` |
| Adopt a specification or review a required checklist | `spec`, `acceptance` |
| [Register committed edits](docs/release-checks.md#register-the-change) and check the PR | `impact register TASK --base origin/main`, `ci --base origin/main` |

Existing requirements still apply. A new task can use a pinned test command without setting up formal acceptance. A passing command alone leaves acceptance at `NOT_ACCEPTED`. Add [historical records](docs/legacy-interfaces.md) only when a task uses them. [Legacy migration](docs/migration.md) is a separate offline rehearsal.

## Where the records live

Personal mode uses `~/.local/state/devstatus` or a dedicated absolute `DEVSTATUS_HOME` outside repositories. Test commands still run in the checkout and can produce files. Personal mode skips Git snapshots. Diff, rewind and PR checks require team mode.

Only use `devstatus init --team` when you want repository contracts. It does not publish your personal records or import a local PASS. The following layout applies to team mode.

```text
<your-repo>/
├── .devstatus/                        # Committed to Git (human-reviewable in PRs, zero binary conflicts)
│   ├── config.json                    # Single-repo (default) or multi-repo portfolio mapping
│   └── tasks/T-01/
│       ├── task.json                  # Scope globs, dependencies, ACTIVE / PAUSED / CLOSED control state
│       ├── specs/                     # Versioned adopted specs
│       ├── decisions.jsonl            # Hash-chained spec adoption ledger + witness
│       ├── journal/<event_id>.json    # Failed attempts, decisions, next steps: one immutable file per event
│       └── receipt.json               # Hash-pinned verification receipt + last-green snapshot pointer
│
└── .git/devstatus/                    # Shared automatically by ALL `git worktree`s on this machine!
    │                                  # (+ refs/devstatus/green/<task>: local tree of the last passing run)
    ├── claims.json                    # Atomic cross-worktree task & scope locks (auto-reaps deleted worktrees)
    ├── controls.json                  # Live PAUSED/CLOSED overlay visible to every local worktree
    ├── journal-events/T-01/           # Mirror of every event written on this machine (wins over edited copies)
    ├── state.sqlite                   # Racy-git-safe stat SHA-256 cache + FTS5 sub-ms pitfall search
    └── logs/T-01/                     # Full captured test stdout/stderr
```

---

## Host Integrations (`devstatus init --team --host all`)

- **Claude Code (`--host cc`)**: Non-destructively configures `.claude/settings.json`:
  - `SessionStart`: Injects `devstatus brief` on start, `--resume`, `/clear`, and after compaction.
  - `UserPromptSubmit`: Re-injects only the brief lines that changed since the session last saw them (silent otherwise).
  - `PreToolUse` checks `Read`, `Glob` and `Grep` against project authorization. It blocks writes with exit code `2` when the task is `PAUSED`, claimed by another worktree, out of `scope`, or targeting DevStatus evidence. The Bash hook runs only a [short list of DevStatus commands](docs/agent-integration.md#claude-code-lifecycle-hooks). Every other shell command exits `2`, including `git status` and test runners. Claude Code shows no approval prompt for that, so the owner runs those commands in a separate terminal.
  - `Stop`: Blocks premature turn completion with exit code `2` if code changed after the last passing `devstatus verify`.
  - `permissions.deny` gets `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)`, and `env.DEVSTATUS_AGENT=1` marks sessions as agent sessions so owner-only controls (resume, spec adopt, limits, forced close) are refused. Treat that refusal as a speed bump. The pinned verify command runs project code with the session's own rights, and that code can call `devstatus` without the marker. Rely on host isolation and repository review for anything that must hold.
- **OpenAI Codex (`--host codex`)**: Installs a managed protocol block in `AGENTS.md` (preserving prefix prompt cache) while `.git/devstatus/claims.json` prevents parallel `--worktree` threads from colliding.
- **Hermes Agent (`--host hermes`)**: Generates `.hermes/skills/devstatus/SKILL.md` so Hermes keeps `MEMORY.md` lean while delegating verified task state and FTS5 pitfall search (`devstatus search`) to DevStatus.

---

## What Is and Is Not Proof

The brief reports work, tests, coverage review and acceptance separately. Review [task authorization and acceptance](docs/release-checks.md) before relying on these results. A successful base command can still leave required checks incomplete. Only reviewed evidence for every required check marks acceptance.

The host must apply allowed and excluded roots before the first read. Configure `DEVSTATUS_ALLOW_ROOTS` and `DEVSTATUS_DENY_ROOTS` as appropriate. Host isolation and repository review remain essential because local actors can modify their own environment and files.

CI checks registration against the supplied Git base. It also runs project baseline checks and selectively re-tests affected closed features. Indirect dependencies outside the configured watch paths remain unassessed. Use an isolated CI runner without production secrets.

## Deterministic Exit Codes

| Exit Code | Constant | Meaning |
| --- | --- | --- |
| `0` | `EXIT_OK` | Success / guard permitted |
| `2` | `EXIT_BLOCKED` | Business block (`PAUSED`, `STALE` stop gate, out-of-scope write, worktree collision) — matches Claude Code hook block code |
| `3` | `EXIT_RETRYABLE` | Concurrent journal cursor advance or Git index contention — safe for automatic retry |
| `4` | `EXIT_INVALID_ARGS` | CLI usage error, missing task, or malformed parameter |
| `5` | `EXIT_CORRUPTED` | Broken hash chain, truncated journal, or malformed JSON |

---

## Documentation

- [Getting Started](docs/getting-started.md)
- [Command Reference](docs/cli.md)
- [Architecture](docs/architecture.md)
- [Agent Integration](docs/agent-integration.md)
- [Verification & Exit Codes](docs/verification.md)
- [Task authorization, CI and acceptance](docs/release-checks.md)
- [Materials and deployment observations](docs/legacy-interfaces.md)
- [Protected workspace migration rehearsal](docs/migration.md)
- [Contributing](CONTRIBUTING.md)

Licensed under [Apache 2.0](LICENSE).
