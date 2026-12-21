# DevStatus

**Resume a coding task with its decisions, allowed scope, failed attempts and test evidence.**

DevStatus is a local Python CLI for coding agents and developers. It uses Git and the Python 3.9+ standard library. Keep your existing issue tracker, review process and CI. You can reuse an issue ID as the task ID. No account, server or background worker is required.

## Try it in another repository

Install once with `uv tool install .` or `pipx install .`. From the target repository run `devstatus init --preview` to inspect project and client hints without changing files. The owner runs `devstatus init` and chooses the integration, or uses `devstatus init --host paseo` for Paseo with Codex.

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

On a new machine, fetch the branch with the task records and run `devstatus brief`. In a checkout of this project use `./devstatus`. Read the current goal, constraints, evidence, and next action before opening files. Inspect a summarized scope using `devstatus handoff` and check the actual target using `devstatus guard --write PATH`.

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

Install with `uv tool install .` or `pipx install .`. From the checkout you can run `./devstatus` directly. See [Getting Started](docs/getting-started.md) for host setup and [product scope](docs/product-scope.md) for the design boundary.

## When you need more evidence

| Need | Command |
| --- | --- |
| Inspect the full handoff or the reasons for a decision | `handoff`, `history`, `search` |
| Check a proposed edit or recover from a failing change | `guard`, `diff`, `rewind` |
| Adopt a specification or review a required checklist | `spec`, `acceptance` |
| [Register committed edits](docs/release-checks.md#register-the-change) and check the PR | `impact register TASK --base origin/main`, `ci --base origin/main` |

Existing requirements still apply. A new task can use a pinned test command without setting up formal acceptance. A passing command alone leaves acceptance at `NOT_ACCEPTED`. Add [historical records](docs/legacy-interfaces.md) only when a task uses them. [Legacy migration](docs/migration.md) is a separate offline rehearsal.

## Architecture: Git-Clean Contracts + Worktree-Shared Runtime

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

## Host Integrations (`devstatus init --host all`)

- **Claude Code (`--host cc`)**: Non-destructively configures `.claude/settings.json`:
  - `SessionStart`: Injects `devstatus brief` on start, `--resume`, `/clear`, and after compaction.
  - `UserPromptSubmit`: Re-injects only the brief lines that changed since the session last saw them (silent otherwise).
  - `PreToolUse` checks `Read`, `Glob` and `Grep` against project authorization. It blocks writes with exit code `2` when the task is `PAUSED`, claimed by another worktree, out of `scope`, or targeting DevStatus evidence. The Bash hook permits a narrow set of DevStatus operations. Other shell operations need a separately authorized host path.
  - `Stop`: Blocks premature turn completion with exit code `2` if code changed after the last passing `devstatus verify`.
  - `permissions.deny` gets `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)`, and `env.DEVSTATUS_AGENT=1` marks sessions as agent sessions so owner-only controls (resume, spec adopt, limits, forced close) are refused.
- **OpenAI Codex (`--host codex`)**: Installs an invariant 12-line protocol block in `AGENTS.md` (preserving prefix prompt cache) while `.git/devstatus/claims.json` prevents parallel `--worktree` threads from colliding.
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
