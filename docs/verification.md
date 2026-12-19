# Verification & Exit Codes

## How Receipt Freshness Works

`devstatus verify [TASK_ID] -- <cmd>` executes four steps:

1. **Pre-run snapshot**: Hashes every file in the task's declared `scope` (or the entire workspace outside `.devstatus/` if unscoped) and records active `ADOPT`ed specification hashes (`spec_pins`).
2. **Command execution**: Runs `<cmd>` with `DEVSTATUS_TASK=<TASK_ID>` and captures combined `stdout`/`stderr` to `<git-common-dir>/devstatus/logs/<TASK_ID>/`.
3. **Post-run snapshot**: Re-hashes inputs immediately after `<cmd>` exits. If files mutated during the test run (`input_sha256 != end_input_sha256`), the receipt is marked `unstable: true` and `FAIL`.
4. **Git-clean receipt**: Writes `.devstatus/tasks/<TASK_ID>/receipt.json` containing the file manifest, spec pins, exit code, and a compact `failure_tail` (on failure).

On subsequent `brief`, `handoff`, `guard --stop`, or `task close` calls:
- **`VALID_PASS`** (`PASS / MATCH`): Exit code was `0`, `input_sha256` matches current files, and `spec_pins` match currently adopted specs.
- **`STALE_PASS`** (`PASS / STALE`): Files were added, modified, or deleted after the test ran, or an adopted spec version changed. DevStatus names the exact changed files.
- **`FAILED`**: Last run exited non-zero or mutated files mid-run.

## Exit Code Contract

| Code | Name | Meaning | Agent / Caller Action |
| --- | --- | --- | --- |
| `0` | `EXIT_OK` | Command succeeded / guard allowed | Proceed |
| `2` | `EXIT_BLOCKED` | Policy or verification block (`PAUSED`, `STALE`, out-of-scope, worktree claim conflict) | Stop or run required `verify` / ask human |
| `3` | `EXIT_RETRYABLE` | Optimistic journal `cursor` mismatch or concurrent Git index update | Refresh state and retry automatically |
| `4` | `EXIT_INVALID_ARGS` | Unknown task, missing argument, or invalid CLI flag | Fix CLI invocation |
| `5` | `EXIT_CORRUPTED` | Broken hash chain, truncated `events.jsonl` vs external anchor, or malformed JSON | Halt and inspect corrupted file |
