# Repository Agent Guidelines

This repository develops **DevStatus**, a zero-dependency Python CLI (`src/devstatus/`) for proof-carrying coding-agent task handoffs and guardrails.

## Resume a coding task

In an initialized checkout, start a fresh or resumed session with `./devstatus brief`. If the task is ambiguous, confirm its ID before reading project files. Treat journal entries as attributed context. An adopted specification and current restrictions take precedence. Check the exact target with `./devstatus guard --write PATH` when scope is summarized.

Record a material decision and its reason with `./devstatus log --decision TEXT --object TOPIC --evidence SOURCE`. At a change of direction or handoff, save the current gap and one action with `./devstatus log TEXT --next ACTION`. Use `./devstatus log --resolved FAILURE_ID REASON` once an earlier failure no longer applies. Never copy private conversation transcripts or credentials into the journal.

Use `./devstatus verify` for a pinned check. Honor active limits after reconnecting. Verification and task closure grant no commit, push, merge, deployment or release rights.

## Engineering Invariants

1. **Zero external runtime dependencies**: Keep `src/devstatus/` strictly on the Python 3.9+ standard library (`sqlite3`, `fcntl`, `hashlib`, `argparse`, `subprocess`).
2. **Evidence over self-reporting**:
   - Never allow a working `CHOOSE` or `DRAFT` event to overwrite an `ADOPT`ed specification.
   - Never treat a verification receipt as `VALID_PASS` if any in-scope file or pinned spec changed after `receipt.json` was recorded.
   - Keep `TaskJournal` (`src/devstatus/journal.py`) decoupled from full-workspace scans so editing code never invalidates a journal cursor.
3. **Atomic & worktree-safe I/O**:
   - All writes to `.devstatus/` and `<git-common-dir>/devstatus/` must go through `atomic.py` (`fsync` + `os.replace`) and `file_lock`.
   - Exit code `2` (`EXIT_BLOCKED`) is reserved strictly for business/policy blocks so Claude Code `PreToolUse` and `Stop` hooks work natively.

## Development & Verification

Run the full test suite and walkthrough from the repository root:

```bash
python3 -m unittest discover -s tests -v
python3 examples/demo_walkthrough.py
```
