# Architecture

## Personal storage

The CLI defaults to a private store on new single repositories. Records and runtime data live below a user-owned directory outside Git. Identity combines the canonical Git common directory, checkout and Git directory identities with the branch (or detached commit). Tasks, notes, claims, pauses and receipts are local to that binding. Separate personal stores do not coordinate edits. Use team mode for shared controls. The same handoff reducer checks input fingerprints, task limits and specification integrity in both modes.

A repository contract always takes precedence over personal state. Team initialization imports no personal data. A private receipt records its binding and cannot prove a team check.

## Team storage

DevStatus separates **Git-committed team contracts** from **worktree-shared local runtime state**, assembling proof-carrying handoffs on demand.

```text
.devstatus/ (Git-tracked)                  <git-common-dir>/devstatus/ (Worktree-shared local)
  ├── config.json                            ├── claims.json (atomic cross-worktree locks)
  └── tasks/<ID>/                            ├── controls.json (0ms cross-worktree PAUSED overlay)
      ├── task.json (scope, control)         ├── writers.json (worktree -> writer ID, provenance only)
      ├── journal/<event_id>.json            ├── journal-events/<ID>/ (mirror of locally written events)
      ├── specs/ + decisions.jsonl           ├── journal-cache/<ID>/snapshot.json (replay cache)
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
| `policy.py` | Detects agent sessions (`DEVSTATUS_AGENT`, `CLAUDECODE`) and refuses owner-only controls there. |
| `journal_replay.py` | Pure event validation and replay reducer; merged events that clash are reported as `conflicts`, not fatal. |
| `journal.py` | Git-tracked per-event files unioned with a machine-local mirror, ordered by a hybrid logical clock; local replay snapshots. |
| `snapshots.py` | Last-green working-tree snapshots (temporary index + `write-tree`, pinned by `refs/devstatus/green/<task>`), `diff`, `rewind`. |
| `verify.py` | Before/after input hashing around test execution, last-green pinning, receipt evaluation, and CI replay (`ci`). |
| `tasks.py` | Task lifecycle transitions (`ACTIVE`/`PAUSED`/`CLOSED`) and cross-worktree scope-collision claims. |
| `handoff.py` | Proof-carrying handoff assembly, related-failure recall by scope paths, ≤32 KiB bounding, ≤1,500-char `brief`. |
| `guard.py` | Pre-tool write guard (protected paths matched by file identity), the shell allowlist for the Claude Code Bash hook, and unverified-turn completion gate (`--stop`). |
| `hosts.py` | Idempotent host setup (hooks, deny rules, env) and the Claude Code hook handler, incl. per-session brief deltas. |
| `acceptance.py` | Versioned criteria, executable checks, independent coverage review and result reconciliation. |
| `impact.py` | Merge-base registration, required documents, conditional exceptions and regression selection. |
| `evidence.py` | Read-only material pins and historical observations for the task. Adopted inputs affect verification. Deployment history is informational. |
| `records.py` | Optional commands to archive materials and register observations. |
| `migration.py` | Independent checkout preflight, frozen candidate, backup verification and rollback. |
| `commands.py` | One `cmd_*` handler per subcommand with JSON/human output formatting. |
| `cli.py` | Declarative `argparse` tree, dispatch, and exit-code mapping. |

The [product boundary](product-scope.md) keeps the daily CLI independent of optional command handlers. Record writers, impact analysis and migration are imported only on their respective command paths.

## Key Invariants

1. **Journal cursor independence**: Editing source files never invalidates the task journal's optimistic concurrency `cursor`; workspace SHA-256 is attached to events as provenance metadata.
2. **Racy-git safety**: `StateCache` re-reads file bytes whenever `mtime` or `ctime` is within 1 second of the scan wall clock.
3. **Retroactive revocation**: A `REVOKE` event scrubs target event payloads across current views, historical `as_of` views, and the SQLite FTS5 index. Because journals are committed, the original text stays in Git history; rewrite history if a secret was logged.
4. **One immutable file per event**: `journal/<event_id>.json` is never rewritten, so merges (including squash merges) never conflict. Reads take the union of the checkout and the machine-local mirror: sibling worktrees see each other's events before commit, a checkout of an older branch cannot hide a LIMIT, and an edited copy of a local event is replaced by the mirror copy and reported (`integrity_warnings`). Deleted or edited local event files are rewritten from the mirror on the next append (events from the current branch only). Unreadable or clashing foreign events are reported, never fatal; only a corrupted mirror exits `5`, and in Claude Code hooks that becomes a block (exit `2`) so guards never fail open.
   - Owner controls (`LIMIT`, `WITHDRAW`, `REVOKE`) that were not written on this machine count only when the file is committed at `HEAD` unchanged, so a file dropped into the checkout cannot lift a limit.
   - A `LIMIT` committed at `HEAD` stays in force when its working copy is deleted or edited: the committed content is used and the read reports `LIMIT_RESTORED_FROM_HEAD`. Lifting it takes a committed `WITHDRAW`.
   - An event file that did not come from this machine's mirror must have a lowercase name, and its fields are normalized on read. A file that fails either check is skipped and reported, so a look-alike ID cannot shadow a local event and a wrong field type cannot stop a read.
   - `CHOOSE`/`DECIDE` recorded on another branch (for example a deleted spike) stay local and are not applied; failed attempts, notes, checks, and limits apply everywhere.
   - `REVOKE` replaces the target's stored copies with a redacted stub. A `REVOKE` pulled from another machine redacts this machine's mirror too, on the next append, instead of restoring the original text from it. Text that was already pushed stays in Git history.
   - Skipped files and restored limits appear in the brief next to journal merge conflicts.
5. **Effective time decides the current value**: for a working choice or decision, the value that took effect last is current; back-filling an earlier one changes only historical (`--as-of`) answers. Dependencies count as done only when the whole upstream chain is closed, so reopening a task blocks writes and closing everywhere downstream.
6. **Clock skew cannot future-date local events**: ordering uses a hybrid logical clock (`hlc`), while `at` and default effective times stay on the writer's own wall clock.
7. **Snapshots never touch user state**: last-green trees are built from a copy of the index; `rewind` changes only in-scope working-tree files and pins the pre-rewind state to `refs/devstatus/backup/<task>` first.
