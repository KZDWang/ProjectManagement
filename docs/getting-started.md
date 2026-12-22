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

### Personal use

With a new single repository, the default stores records under `~/.local/state/devstatus`. To use another location, set `DEVSTATUS_HOME` to an absolute, private directory outside Git repositories (mode 0700). Use the same directory and account in the agent's command environment. Setup does not edit the project, Git metadata, client or shell settings. Preview uses Git-visible names and bounded reads of test and package files.

Personal tasks belong to the local checkout and branch. A linked worktree, another clone or a different branch gets separate records. Return to the original worktree and branch to resume. Moving or recreating a checkout can invalidate its binding. The owner's terminal and the agent must run on the same execution machine. For a remote bridge, this means the machine where file operations run.

### Team opt-in

An existing team configuration takes priority. Independent Git repositories nested under a team workspace only join it if explicitly registered. To create one, explicitly run `devstatus init --team`. It creates `.devstatus/config.json` and Git-local runtime state. Only records deliberately added to Git travel with the branch. Personal notes, controls and receipts stay separate. Register the approved scope and verify again in the team context.

For an approved project integration add `--host paseo` or `--host codex` to `init --team`. Both edit `AGENTS.md`. Claude Code also changes `.claude/settings.json`. See [host integrations](agent-integration.md).

For a multi-repository umbrella directory without a single root Git repo:

```bash
devstatus init --team --project my-platform --repo api=services/api --repo web=apps/web
```

## 3. Ask for a task proposal

Give the agent a goal. The agent identifies the smallest set of files it intends to edit and proposes a check. For example, in a repository with `scripts/tests/test_validate_docs.py`:

```sh
devstatus propose "Fix local link lookup" scripts/validate_docs.py --id DOC-27
```

The proposal prints a suggested owner command. Review the files, dependencies and test command before running it from the project root in an owner terminal. A matched test outside the proposed write scope is a read-only verification input. If the check is ambiguous or missing, provide `--verify-cmd`. Without exact file paths DevStatus asks for them and grants no access. It never treats the current dirty tree as an assignment.

A new agent starts with `devstatus brief`. With no task, it sees a setup hint. Once registered, the same command shows the goal, restrictions, evidence and next action. Use a task ID when selection is ambiguous. For an explicit, client-neutral handoff ask the agent to run `devstatus resume TASK_ID`. Give the host access to this checkout and set `DEVSTATUS_AGENT=1` only in its command environment. Without an integration, the client needs this explicit entry point.

## 4. Daily Workflow

The owner should review a check before pinning it. It runs with the caller's environment in the project and can generate files. Use an isolated checkout for side-effecting checks. Personal mode pins specification source files in place, so editing an adopted source invalidates prior evidence.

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
