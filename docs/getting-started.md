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
devstatus init --host all
```

- Creates `.devstatus/config.json` (ready to commit to Git).
- Stores local caches, full test logs, and cross-worktree claims under `.git/devstatus/` (shared across all `git worktree`s of this repo).
- Installs host hooks/skills for Claude Code (`.claude/settings.json`), Codex (`AGENTS.md`), and Hermes (`.hermes/skills/devstatus/SKILL.md`).

For a multi-repository umbrella directory without a single root Git repo:

```bash
devstatus init --project my-platform --repo api=services/api --repo web=apps/web
```

## 3. Daily Workflow

```bash
# Create & claim a task
devstatus task new T-01 "Add refresh token rotation" \
  --scope "src/auth/**" --scope "tests/**" \
  --verify-cmd "pytest tests/test_auth.py" \
  --claim

# Adopt a specification
devstatus spec adopt docs/auth-spec.md

# Log a failed attempt so future sessions don't repeat it
devstatus log --failed "In-memory blacklist lost state across workers" --next "Store family ID in DB"

# Run verification and write receipt.json
devstatus verify -- pytest tests/test_auth.py

# View compact handoff capsule
devstatus brief

# Close task (enforces a fresh VALID_PASS receipt)
devstatus task close -r "All rotation tests green"
```
