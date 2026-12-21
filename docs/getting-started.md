# Getting Started

DevStatus runs on macOS and Linux with Git and Python 3.9+. It requires no API keys, servers, or external Python packages.

## 1. Install

```bash
uv tool install .
# or: pipx install .
# or run ./devstatus directly from a clone
```

## 2. Initialize a Repository

From inside any existing Git repository:

```bash
devstatus init
```

- Creates `.devstatus/config.json` (ready to commit to Git).
- Stores local caches, full test logs, and cross-worktree claims under `.git/devstatus/` (shared across all `git worktree`s of this repo).

Host setup is optional. Use `devstatus init --host cc`, `--host codex`, `--host hermes` or `--host all` to install [the selected integrations](agent-integration.md).

For a multi-repository umbrella directory without a single root Git repo:

```bash
devstatus init --project my-platform --repo api=services/api --repo web=apps/web
```

## 3. Daily Workflow

```bash
# The owner creates and claims an authorized task
devstatus task new T-01 "Add refresh token rotation" \
  --scope "src/auth/**" --scope "tests/**" \
  --verify-cmd "pytest tests/test_auth.py" \
  --claim

# Optional owner step when the work uses a specification
devstatus spec adopt docs/auth-spec.md

# The agent reads the handoff, records failures as needed and runs the pinned command
devstatus brief
devstatus log --failed "In-memory blacklist lost state across workers" --next "Store family ID in DB"

# Run verification and write receipt.json
devstatus verify

# View compact handoff capsule
devstatus brief

# The owner can close this task once the required checks pass
devstatus task close -r "All rotation tests green"
```

Set `DEVSTATUS_AGENT=1` in agent sessions. When there are several matching tasks, select one explicitly. Refer to [product scope](product-scope.md) for when formal review, change auditing and historical records apply.
