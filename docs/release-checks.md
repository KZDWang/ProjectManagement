# Task authorization and acceptance

## 01 · Establish scope before reading

The host must turn user exclusions into project roots **before** running DevStatus or injecting a brief. Pass absolute paths in `DEVSTATUS_ALLOW_ROOTS` and `DEVSTATUS_DENY_ROOTS`, separated by the platform path separator. Exclusions win. An empty allow list permits no roots. A portfolio sharing a task index is refused as a unit when a member is excluded. Use standalone roots to isolate independent projects.

Select the task explicitly if the project is ambiguous. For long work, establish the objective, write scope, exclusions and acceptance criteria with the owner. Reuse an existing authorization while its conditions hold. Configure `DEVSTATUS_AGENT=1` for coding sessions. The owner initializes the workspace and registers authorized task scopes. An agent cannot create a broader scope. File writes without a task are refused.

```sh
devstatus guard -t T --read src/export.py
devstatus guard -t T --write src/export.py
```

Register disjoint repository roots. Use `task new --repo ID` to list allowed repositories. With a qualified scope such as `api:src/**`, the scanner infers the repository if no explicit list is supplied. An unscoped task covers its whole selected repository. The write glob does not confine all reads within a repository. Host sandboxing must enforce finer restrictions, including subprocesses. The CLI does not interpret natural-language denials.

## 02, 05 and 08 · Record coverage before running checks

The owner defines versioned criteria. A planner supplies one or more check IDs per criterion and names the test sources to pin. An independent human reviewer examines those sources against the requirements and records their decision. Use distinct reviewer and planner IDs. Identity strings and local environment markers are self-declared. Enforce reviewer identity and protect changes to the task contracts through repository review.

```sh
devstatus task new T "Sort exports" --scope 'src/**' --scope 'tests/**' \
  --require-spec spec --verify-cmd "python3 -m unittest discover -s tests"
devstatus spec adopt -t T docs/export.md --version v1
devstatus acceptance define T --by owner --criterion 'sort=Sort exports by numeric ID' \
  --criterion 'ties=Preserve the input order for equal IDs'
devstatus acceptance plan T --by author --test-file tests/test_sort.py \
  --check 'sort.order=python3 -m unittest tests.test_sort.Order' \
  --check 'stable=python3 -m unittest tests.test_sort.Ties' --map stable=sort,ties
devstatus acceptance review T --by reviewer
devstatus verify T
devstatus acceptance show T
```

The order check uses its ID prefix. The stable-order check runs once and supplies evidence for both criteria. Each criterion requires every linked check. Review the actual assertions before confirming coverage.

Use `devstatus acceptance update T --by owner --criterion 'sort=Sort by descending numeric ID'` to revise one item. A new ID adds an item. Use `--remove ties` to retire one, keeping at least one criterion. Only the recorded owner may change the list. `define` replaces the full list and clears the test plan. An update preserves links for active items and clears the coverage review. Refresh the plan if needed, review it and verify again. A planner cannot silently drop a required link.

DevStatus automatically pins the local script for direct invocations such as `python3 tests/check.py`. For module discovery, test runners, wrappers and helpers, list the reviewed implementation files with repeated `--test-file`. Reviewers should check the declared set against what the command actually runs. A command such as `test -f output.csv` carries its own assertion. A review with no identifiable test implementation requires a new plan. If only application code changes, re-run the checks. If the test implementation changes, refresh the plan and obtain a new review.

Define the checklist before accepting results. Each command runs as an argument vector. A missing, duplicate, failing or stale item prevents acceptance. A planner can add checks. Only an owner can redefine the standard to remove items. A change to an adopted version, a pinned test file, the base command or the plan invalidates old evidence. The owner can change the base command with `task set-verify T --verify-cmd "…"`. Re-plan affected checks and review coverage after a requirement change. A reviewer judges whether the tests cover the standard. Command success alone cannot answer that question.

The brief reports work state, base test verdict, coverage review and acceptance separately. A closed task without a gate retains the unverified annotation. A first-version task without criteria remains compatible with command verification and shows NOT_ACCEPTED. A replacement spec requires a reviewed plan. Prior receipts are archived under `tasks/T/runs/` inside the contract directory. A command mismatch or incomplete coverage cannot move the last-green ref.

## 03 and 06 · Check the complete change in CI

Use a full checkout and pass a trusted PR base. Without an explicit base, CI tries `DEVSTATUS_BASE`, `CI_MERGE_REQUEST_DIFF_BASE_SHA` or `origin/$GITHUB_BASE_REF`, falling back locally to the last commit. The last-commit fallback cannot cover earlier commits in a multi-commit change.

```sh
devstatus impact baseline --value 'unit=python3 -m unittest discover -s tests'
devstatus impact watch T --value 'shared/sort/**'
devstatus impact show --base origin/main
devstatus ci --base origin/main --json
```

### Register the change

A task's scope limits where edits are allowed. The change registration associates specific edits with that task. A newly committed task that lists exact file names registers those names in its first PR. For an existing task or a wildcard scope, commit the code first. Then run the following commands with the same base as CI, before closing the task.

```sh
devstatus impact register T --base origin/main
git add .devstatus/tasks/T/changes.json
git commit -m "Register the changes for T"
devstatus impact show --base origin/main
devstatus ci --base origin/main --json
```

For an existing grant, `devstatus verify --base origin/main T` can perform verification and registration together. It registers only committed in-scope changes, never stages anything and never expands permissions. Worktree verification may include pending code edits, so review the final diff before submitting. For a first task in one repository, the owner can review `git diff --no-renames --name-only origin/main...HEAD` and supply `--scope-from origin/main` to `task new`. This authorizes the reviewed paths as scope rules including deletions. Avoid that shortcut for a branch containing unrelated edits.

Review the paths before committing. The record covers the committed diff within the task scope. It binds each path to the merge base, old and new Git object IDs and modes, scope and work round. Changed content or a different merge base requires fresh registration. A new record remains unrecognized until committed. For portfolios without a shared Git root, keep the records available locally alongside the member repositories. A single member checkout cannot recover the shared index.

CI checks both sides of renames against task scopes. It excludes internal DevStatus records from registration. A paused task or an old closed scope alone cannot cover a new edit. A newly completed task retains its normal verification requirements. Repeating a close operation on a historical task cannot register new changes. Unregistered paths block the run. Correct an authorized omission by registering its task and rechecking. Obtain new authorization separately for any wider scope. Existing project CI jobs remain required. Run checks only in an isolated job without production credentials. Task-defined commands can execute project code.

Default CI replays open verification gates, runs mandatory baseline commands and re-tests closed features touched by direct changes or explicit watch paths. An impacted closed task without a pinned check reports a gap. Re-tests leave historical receipts unchanged. `ci --all` additionally requires closed receipts to match. `--no-run` inspects evidence only. Review the JSON impact report for file-to-task matches, triggers and unknowns. Inspect relevant interfaces, tests and requirements when the index is inconclusive. Dynamic and unregistered indirect dependencies are outside this analysis.

## 04 · Reopen with history

Reopening starts a new round. Current decisions and unexpired limits persist. Working choices, pending attempts and suggested next steps from older rounds stay historical. A late RESULT follows its original START. Use `devstatus log -t T --round 1 --failed "Earlier attempt"` to backfill. A backfilled decision from an earlier round cannot replace a decision from a newer round. Reopening does not renew expired authorizations.

## 08 · Conditional document exceptions

Only configure a document rule when the project actually requires it. Register the documentation path within an authorized task scope. The source change and any document update must be committed for this comparison.

```sh
devstatus impact document T --value docs/export.md
devstatus impact exempt T --base origin/main --by owner --reason "Internal refactor preserves exported fields"
```

The exception records the owner, time, reason, revisions, changed paths and content identity. It expires when the covered diff, scope, matching rules, acceptance criteria, adopted materials, specification or work round change. Deleting the required document fails the check. It cannot exempt registration, verification or required checks. Commit the approved policy and task records with the work.
