# Getting Started

DevStatus runs on macOS and Linux with Git and Python 3.9+. It requires no API keys, servers, or external Python packages.

## 1. Install

```bash
uv tool install .
# or: pipx install .
# or run ./devstatus directly from a clone
```

## 2. Initialize a Repository

On the machine that runs the commands, open a Git repository. Check that `devstatus --version` works in the agent's shell too. Preview without changing files, then initialize as the project owner.

```bash
devstatus init --preview
devstatus init
```

- Creates `.devstatus/config.json` (ready to commit to Git).
- Stores local caches, full test logs, and cross-worktree claims under `.git/devstatus/` (shared across all `git worktree`s of this repo).

The first interactive initialization offers optional host setup. Press Enter to skip it. A scripted or JSON invocation never prompts and installs only explicitly selected integrations. Hints come from Git-visible filenames and bounded reads of manifests and test files. They cannot confirm which client is active or whether a check will pass.

For Paseo with a Codex provider, use `devstatus init --host paseo`. It adds a managed section to `AGENTS.md`. Set `DEVSTATUS_AGENT=1` for agent commands only. Leave the owner's shell unmarked. No tunnel or daemon changes are required.

Host setup is optional. Use `devstatus init --host cc`, `--host codex`, `--host hermes` or `--host all` to install [the selected integrations](agent-integration.md).

For a multi-repository umbrella directory without a single root Git repo:

```bash
devstatus init --project my-platform --repo api=services/api --repo web=apps/web
```

## 3. Ask for a task proposal

Give the agent a goal. The agent identifies the smallest set of files it intends to edit and proposes a check. For example, in a repository with `scripts/tests/test_validate_docs.py`:

```sh
devstatus propose "Fix local link lookup" scripts/validate_docs.py --id DOC-27
```

The proposal prints a suggested owner command. Review the files, dependencies and test command before running it from the project root in an owner terminal. A matched test outside the proposed write scope is a read-only verification input. If the check is ambiguous or missing, provide `--verify-cmd`. Without exact file paths DevStatus asks for them and grants no access. It never treats the current dirty tree as an assignment.

A new agent starts with `devstatus brief`. With no task, it sees a setup hint. Once registered, the same command shows the goal, restrictions, evidence and next action. Use a task ID when selection is ambiguous. Share the approved records through Git for another checkout.

## 4. Daily Workflow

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
