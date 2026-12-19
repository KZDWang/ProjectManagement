# DevStatus

**Git tracks what changed. Trackers track what's planned. DevStatus proves whether the next coding agent can safely continue.**

When an AI coding agent resumes a task across sessions or parallel `git worktree`s, self-reported Markdown checkboxes lie:
- Tests passed two hours ago, **before** `src/export.py` was edited.
- A draft v3 spec exists, while only **v2** is formally adopted.
- Another agent in a sibling `git worktree` already claimed `src/export/**`.
- A human owner **paused** the task waiting on an upstream API decision.

`devstatus` is a **zero-dependency, local-first CLI** (Python 3.9+ standard library + built-in SQLite WAL/FTS5) that turns task state, spec adoption, test receipts, and worktree claims into **deterministic, proof-carrying handoffs and pre-tool guardrails** for Claude Code, OpenAI Codex, Hermes Agent, and human developers.

---

## Why DevStatus?

| Capability | Markdown TODOs / OpenSpec | Issue Graphs (`bd` / `td`) | Agent Memory (`MEMORY.md`) | **DevStatus** |
| --- | --- | --- | --- | --- |
| **Detects post-test code edits (`STALE`)** | No | No (self-reported `done`) | No | **Yes — pins file SHA-256 & names exact changed files** |
| **Separates adopted spec vs agent draft** | No | No | No | **Yes — hash-chained `ADOPT` vs `DRAFT`/`CHOOSE`** |
| **Zero binary Git merge conflicts** | Yes | Often uses binary DBs | Outside repo | **Yes — clean per-task JSON/MD in `.devstatus/`** |
| **Shared across parallel `git worktree`s** | Diverges per branch | Requires sync/daemon | Machine-global | **Yes — live claims & cache in `<git-common-dir>/devstatus/`** |
| **Prompt-cache-safe context + hard hooks** | Advisory text | Manual CLI calls | Frozen prefix | **Static `AGENTS.md` + ≤400-token capsule + exit-2 `guard`** |

---

## 60-Second Quickstart

Install globally with `pipx` / `uv` (or run `./devstatus` directly — zero third-party packages required):

```bash
uv tool install .
# or: pip install -e .
```

Inside any Git repository:

```bash
# 1. Initialize .devstatus/ and install Claude Code / Codex / Hermes integrations
devstatus init --host all

# 2. Create and claim a scoped task
devstatus task new T-01 "Quote-safe CSV export" \
  --scope "src/export/**" --scope "tests/**" \
  --require-spec spec \
  --verify-cmd "pytest tests/test_export.py" \
  --claim

# 3. Formally adopt a specification (checks Markdown links & heading anchors)
devstatus spec adopt docs/export-spec.md

# 4. Log a failed hypothesis so the next session never repeats it
devstatus log --failed "str.split(',') breaks on quoted titles" --next "Use csv.reader"

# 5. Run tests and emit a hash-pinned receipt.json
devstatus verify -- pytest tests/test_export.py

# 6. Inspect the <=400-token handoff capsule
devstatus brief

# 7. See (or undo) what changed since the last passing verify
devstatus diff
devstatus rewind          # dry run; add --yes to restore (current state is backed up to a local ref)

# 8. In CI: receipts of open tasks must match the checkout and re-pass
devstatus ci
# Before a release, include closed tasks too
devstatus ci --all
```

Output of `devstatus brief` after someone edits `src/export/csv.py` without re-running tests:

```text
[DevStatus] Task T-01: Quote-safe CSV export | State: ACTIVE | Branch: main | Claimed: agent @ this worktree
Adopted specs: spec=v1 (MATCH, .devstatus/tasks/T-01/specs/spec-v1.md)
Verification: PASS / STALE (`pytest tests/test_export.py`) — Inputs changed since receipt: src/export/csv.py
Allowed write scope: src/export/**, tests/**
Prior failed attempts (do not repeat): [attempt-a1b2] str.split(',') breaks on quoted titles
Next step: Keep csv.reader
```

---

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
  - `PreToolUse` (`Edit|Write|MultiEdit|NotebookEdit|Bash`): Blocks writes with exit code `2` when the task is `PAUSED`, claimed by another worktree, out of `scope`, or targeting DevStatus evidence; shell commands that write `.devstatus/` are blocked on a best-effort basis.
  - `Stop`: Blocks premature turn completion with exit code `2` if code changed after the last passing `devstatus verify`.
  - `permissions.deny` gets `Edit(/.devstatus/**)` and `Edit(/.git/devstatus/**)`, and `env.DEVSTATUS_AGENT=1` marks sessions as agent sessions so owner-only controls (resume, spec adopt, limits, forced close) are refused.
- **OpenAI Codex (`--host codex`)**: Installs an invariant 12-line protocol block in `AGENTS.md` (preserving prefix prompt cache) while `.git/devstatus/claims.json` prevents parallel `--worktree` threads from colliding.
- **Hermes Agent (`--host hermes`)**: Generates `.hermes/skills/devstatus/SKILL.md` so Hermes keeps `MEMORY.md` lean while delegating verified task state and FTS5 pitfall search (`devstatus search`) to DevStatus.

---

## What Is and Is Not Proof

Local receipts are claims. Hooks and deny rules stop casual forgery, but an agent with a shell can always
work around local checks. The proof is `devstatus ci`: on a clean CI checkout it requires the receipt of every
open task (every task, with `--all`) to match the checked-out files and re-runs its pinned verification command.
Work that was never registered as a task is not covered.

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
- [Contributing](CONTRIBUTING.md)

Licensed under [Apache 2.0](LICENSE).
