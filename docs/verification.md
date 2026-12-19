# Verification & Exit Codes

## How Receipt Freshness Works

`devstatus verify [TASK_ID] -- <cmd>` executes four steps:

1. **Pre-run snapshot**: Hashes every file in the task's declared `scope` (or the entire workspace outside `.devstatus/` if unscoped) and records active `ADOPT`ed specification hashes (`spec_pins`).
2. **Command execution**: Runs `<cmd>` with `DEVSTATUS_TASK=<TASK_ID>` and captures combined `stdout`/`stderr` to `<git-common-dir>/devstatus/logs/<TASK_ID>/`.
3. **Post-run snapshot**: Re-hashes inputs immediately after `<cmd>` exits. If files mutated during the test run (`input_sha256 != end_input_sha256`), the receipt is marked `unstable: true` and `FAIL`.
4. **Git-clean receipt**: Writes `.devstatus/tasks/<TASK_ID>/receipt.json` containing the file manifest, spec pins, exit code, and a compact `failure_tail` (on failure).
5. **Last-green snapshot (PASS only)**: Writes the passing working tree as a Git tree object (from a copy of the index, so your index and HEAD are untouched), pins it at `refs/devstatus/green/<TASK_ID>`, and stores its IDs in `receipt.last_green`. A failing run keeps the previous `last_green`. Snapshots live only in the local clone.

On subsequent `brief`, `handoff`, `guard --stop`, or `task close` calls:
- **`VALID_PASS`** (`PASS / MATCH`): Exit code was `0`, `input_sha256` matches current files, and `spec_pins` match currently adopted specs.
- **`STALE_PASS`** (`PASS / STALE`): Files were added, modified, or deleted after the test ran, or an adopted spec version changed. DevStatus names the exact changed files.
- **`FAILED`**: Last run exited non-zero or mutated files mid-run.

## Using the Last-Green Snapshot

- `devstatus diff [--stat]`: in-scope changes since the last passing run, including new and deleted files.
- `devstatus rewind [--yes]`: restores those files. Without `--yes` it only lists them. With `--yes` it checks the task is writable (not paused, not claimed elsewhere, no write limit), pins the current state to `refs/devstatus/backup/<TASK_ID>`, and prints an undo command limited to the rewound paths (it runs from any directory).
- Only the latest snapshot is kept reachable, so `git gc` can reclaim older ones. Files ignored by your global `core.excludesFile` are never snapshotted.

## CI: Receipts Are Claims, CI Is Proof

`devstatus ci` runs on a clean checkout and never writes to the working tree or `.devstatus/` (only local caches and locks under the Git directory). For every non-closed task with a verification gate it:

1. Recomputes the input hash and requires `VALID_PASS` against the committed receipt (`--no-run` stops here).
2. Re-runs the task's `verify_cmd` exactly as recorded (argv or shell) and requires exit `0` with no file mutations.
3. Fails tasks that have a receipt but no pinned `verify_cmd`, because then the receipt names its own command (`--allow-unpinned` downgrades this to a warning).

A task that errors (for example, a missing tool) is reported as failed; the other tasks are still checked.

Unscoped tasks hash the whole workspace, including untracked files, so their receipts only match in CI when the work was committed without stray local files. Prefer scoped tasks.

## Exit Code Contract

| Code | Name | Meaning | Agent / Caller Action |
| --- | --- | --- | --- |
| `0` | `EXIT_OK` | Command succeeded / guard allowed | Proceed |
| `2` | `EXIT_BLOCKED` | Policy or verification block (`PAUSED`, `STALE`, out-of-scope, worktree claim conflict) | Stop or run required `verify` / ask human |
| `3` | `EXIT_RETRYABLE` | Optimistic journal `cursor` mismatch or concurrent Git index update | Refresh state and retry automatically |
| `4` | `EXIT_INVALID_ARGS` | Unknown task, missing argument, or invalid CLI flag | Fix CLI invocation |
| `5` | `EXIT_CORRUPTED` | Broken spec hash chain, corrupted machine-local journal mirror, or malformed JSON | Halt and inspect corrupted file |
