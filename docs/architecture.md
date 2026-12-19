# Architecture

DevStatus separates **Git-committed team contracts** from **worktree-shared local runtime state**, assembling proof-carrying handoffs on demand.

```text
.devstatus/ (Git-tracked)                  <git-common-dir>/devstatus/ (Worktree-shared local)
  ├── config.json                            ├── claims.json (atomic cross-worktree locks)
  └── tasks/<ID>/                            ├── controls.json (0ms cross-worktree PAUSED overlay)
      ├── task.json (scope, control)         ├── journals/<ID>/events.jsonl + snapshot.json
      ├── specs/ + decisions.jsonl           ├── anchors/<ID>.anchor.json (truncation witness)
      └── receipt.json (input pins)          ├── state.sqlite (stat SHA-256 cache + FTS5)
                                             └── logs/<ID>/*.log (raw test output)
```

## Module Responsibilities (`src/devstatus/`)

| Module | Responsibility |
| --- | --- |
| `errors.py` | Structured `DevStatusError` hierarchy and deterministic CLI exit codes (`0`, `2`, `3`, `4`, `5`). |
| `models.py` | Frozen `@dataclass` domain records (`TaskControl`, `TaskRecord`, `WorktreeClaim`, `VerificationEval`). |
| `atomic.py` | `fsync` + `os.replace` writes, `flock` file locks, canonical JSON SHA-256 digests, zoned timestamps. |
| `git_ops.py` | Offline Git root, `git-common-dir`, worktree, tracked/untracked, symlink, and gitlink discovery. |
| `cache.py` | Self-healing SQLite WAL store for racy-git-safe file stat hashing and FTS5 event search. |
| `store.py` | Dual-layer path resolution, 0ms cross-worktree control overlay, and branch/claim task ID inference. |
| `workspace.py` | Incremental workspace & task-scope fingerprinting plus exact file-level diffing against receipts. |
| `specs.py` | Hash-chained `ADOPT` vs `DRAFT` spec ledger, bi-temporal queries, and Markdown link/anchor checks. |
| `journal.py` | Decoupled `events.jsonl` log with periodic 50-event projection snapshots and external head anchors. |
| `verify.py` | Before/after input hashing around test execution, mid-run instability detection, and receipt evaluation. |
| `tasks.py` | Task lifecycle transitions (`ACTIVE`/`PAUSED`/`CLOSED`) and cross-worktree scope-collision claims. |
| `handoff.py` | Proof-carrying handoff assembly, ≤32 KiB priority-aware bounding, ≤1,500-char `brief`, and `AgentSlot`. |
| `guard.py` | Deterministic pre-tool write guard (`--write`) and unverified-turn completion gate (`--stop`). |
| `hosts.py` | Idempotent setup and stdin lifecycle hook handler for Claude Code, Codex `AGENTS.md`, and Hermes `SKILL.md`. |
| `cli.py` | Declarative `argparse` parser with per-subcommand handlers (`_cmd_*`) and JSON/human output formatting. |

## Key Invariants

1. **Journal cursor independence**: Editing source files never invalidates the task journal's optimistic concurrency `cursor`; workspace SHA-256 is attached to events as provenance metadata.
2. **Racy-git safety**: `StateCache` re-reads file bytes whenever `mtime` or `ctime` is within 1 second of the scan wall clock.
3. **Retroactive revocation**: A `REVOKE` event scrubs target event payloads across current views, historical `as_of` views, and the SQLite FTS5 index.
