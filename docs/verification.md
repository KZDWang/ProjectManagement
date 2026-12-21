# Verification & Exit Codes

## Personal evidence

Personal verification writes logs and receipts to the external user store and disables Git recovery snapshots. It pins the original specification source by hash. A change to that source invalidates the evidence. The command itself runs in the checkout with the caller's permissions. DevStatus requests that Python skip bytecode generation, but a test runner can still write files. Review commands and use isolation where required.

## How Receipt Freshness Works

`devstatus verify [TASK_ID] -- <cmd>` executes five steps:

1. **Pre-run snapshot**: Hashes every file in the task's declared `scope` (or the entire workspace outside `.devstatus/` if unscoped) and records active `ADOPT`ed specification hashes (`spec_pins`).
2. **Command execution**: Runs `<cmd>` with `DEVSTATUS_TASK=<TASK_ID>` and captures combined `stdout`/`stderr` to the active runtime log directory.
3. **Post-run snapshot**: Re-hashes inputs immediately after `<cmd>` exits. If files mutated during the test run (`input_sha256 != end_input_sha256`), the receipt is marked `unstable: true` and `FAIL`.
4. **Git-clean receipt**: Writes the active task’s `receipt.json` containing the file manifest, spec pins, exit code, and a compact `failure_tail` (on failure).
5. **Last-green snapshot (team mode, VALID_PASS only)**: Writes the passing working tree as a Git tree object (from a copy of the index, so your index and HEAD are untouched), pins it at `refs/devstatus/green/<TASK_ID>`, and stores its IDs in `receipt.last_green`. A failing run keeps the previous `last_green`. Snapshots live only in the local clone.

If a sandbox prevents Git from saving a snapshot, the test evidence keeps its own verdict. Check `snapshot_warning` in the verification report, brief or handoff verification section, and `green_error` in the receipt for the cause. CI lists the warning separately. With no saved snapshot, diff and rewind are unavailable. If the receipt references an older snapshot, these commands still target that older run and require its objects in this clone. A later successful snapshot clears the warning.

On subsequent `brief`, `handoff`, `guard --stop`, or `task close` calls:
- **`VALID_PASS`** (`PASS / MATCH`): Exit code was `0`, `input_sha256` matches current files, and `spec_pins` match currently adopted specs.
- **`STALE_PASS`** (`PASS / STALE`): Files were added, modified, or deleted after the test ran, or an adopted spec version changed. DevStatus names the exact changed files.
- **`FAILED`**: Last run exited non-zero or mutated files mid-run.

## Read-only dependencies

Keep the write scope narrow. For a scoped task DevStatus adds the repository's root `config/` and `configs/` trees, standard Python and Node manifests listed in `workspace.py`, and recognizable local script operands of the pinned command to the receipt. This conservative selection can invalidate a result when an unrelated configuration changes. Existing receipts that did not record these files require one fresh run.

Declare other dependencies explicitly. For example, the owner can run

```sh
devstatus task new EXP-1 "Export shipping labels" --scope 'src/export/**' \
  --verify-input 'shared/schema.json' --verify-input 'fixtures/**' \
  --verify-cmd 'python3 tests/export.py'
```

Each explicit pattern must match a file in the selected repositories. Repeat `--verify-input` on `task set-verify` to replace that list. Omitting the flag preserves it. A changed dependency invalidates the receipt and can trigger a closed feature's regression test. This does not expand edit permissions, claim scope, change registration or rewind. `impact watch` remains a separate trigger for additional regression tests.

Use `--verify-input '**'` for all visible files of the default repository or `--verify-input '*:**'` across the selected repositories. The manifest covers the scanner's Git-visible files. Ignored files, runtime environment, external services and dynamically loaded inputs outside the manifest remain unverified. Reproduce the test in isolation before relying on it for release.

## Using the Last-Green Snapshot

- `devstatus diff [--stat]`: in-scope changes since the last passing run, including new and deleted files.
- `devstatus rewind [--yes]`: restores those files. Without `--yes` it only lists them. With `--yes` it checks the task is writable (not paused, not claimed elsewhere, no write limit), pins the current state to `refs/devstatus/backup/<TASK_ID>`, and prints an undo command limited to the rewound paths (it runs from any directory).
- Only the latest snapshot is kept reachable, so `git gc` can reclaim older ones. Files ignored by your global `core.excludesFile` are never snapshotted.

## Inspect one run against its original requirements

`devstatus acceptance show TASK` reports the current `status.criteria` and `status.gaps` separately from the recorded `evaluations`. Match each run's `plan_revision` to the corresponding entry in `versions` to read the text, mappings and reviewer at that time. Each run refers to the exact plan by digest. A criterion revision counts changes to its wording or membership. Plan revisions also include planning and review events.

The verifier records the base command and exit code, per-check results, input and output hashes, and up to 40 in-scope paths reported as pending by Git at the start. Those files can include earlier edits by other people. An agent-session marker reflects the caller's environment. Older runs may have no recorded evaluation. Historical summaries describe recorded outcomes only. Current acceptance is recomputed from the live inputs, reviewed plan and latest evidence. A changed plan requires fresh review and verification even for shared checks.

## Change and acceptance checks

See [release checks](release-checks.md) for owner-defined criteria, required checks, review and document exceptions. The receipt keeps the base command verdict separately from `verification_outcome`. History and the task list report the combined result. A base command may pass while coverage is incomplete. The CLI blocks that result, leaves the previous green snapshot in place and reports the outstanding items. Missing or drifted required specs, withdrawn materials, or stale test pins also block verification.

## CI

The repository's `DevStatus PR checks` job fetches full history, checks out the submitted revision and uses the pull request's base commit. It requires a committed project configuration and [task registrations](release-checks.md#register-the-change). Repository administrators control whether a successful job is required for merging.

Use `devstatus ci --base origin/main` on an isolated full checkout. It checks task registration for the diff, configured document requirements, mandatory checks and affected closed tasks. Replay itself writes only to local runtime storage. Project commands may modify the working tree. For each selected verification gate, CI performs these checks.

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
