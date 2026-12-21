# 09 · Rehearsing a protected workspace upgrade

The original checkout stays authoritative. The rehearsal stages a separate, disposable candidate and keeps it frozen. It never changes the source Git configuration, hooks, index, refs or task files. The candidate cannot be promoted by this CLI. Production cutover and its date require a separate decision.

## Protection mapping

| Legacy requirement | Candidate control | Remaining production work |
| --- | --- | --- |
| Registered physical root, single worktree, main and origin | Check independent roots, branches, repository identity, legacy guard copies and remote URLs. Bind both HEADs and local config hashes to the reviewed plan. | Decide which additional branches and worktrees to authorize. |
| Only registered files and reviewed versions | Verify the source baseline, file modes and tracked set. Reject a dirty candidate, local changes and an outstanding legacy lock. | Port the full content filter, exact path inventory, Git metadata checks and per-commit history inspection. |
| Read and write isolation | Host root filters, task repository selection, read and write guards. Candidate stays paused. | Enforce the same boundary for every host, arbitrary shell and external service. Direct operating system access remains outside the CLI. |
| Pause and task ownership | Import DS-01 as PAUSED, including when prior status is unknown. Do not import credentials, grants or a passing verdict. | Review each permission before granting access. Other legacy layouts require an explicit mapping. |
| Commit authorization | The rehearsal refuses commits using private Git hooks. | Require a separate approval bound to the exact index tree and approved paths before enabling commits. |
| Sync and release authorization | Freeze Git transports, pre-push, and the candidate CLI. No release command runs. | Require independent push, deployment and release approvals. Test the authorized fast-forward path and the actual deployment host. |
| Historical evidence | Hash the legacy `.local/` files and copy them byte-for-byte into private candidate storage. Recheck each copy. Original hooks and baseline remain in place. | Validate records with the legacy reader and map fields before enabling any new consumers. |

## Operator procedure

Use a reviewed, installed build of the new CLI. Run the original `./repo check` before starting. The example uses shell variables containing the absolute roots of two approved checkout fixtures. Use a dedicated **disposable** candidate outside every existing DevStatus workspace on main with no active hooks, approved legacy origin, no previous DevStatus state and no unrelated data. A plan can contain private paths. Keep it local.

```sh
devstatus -C "$LEGACY" migration plan --target "$CANDIDATE"
# Review the exact source, candidate, revisions, record inventory and protection mapping.
devstatus -C "$LEGACY" migration stage --target "$CANDIDATE" --approve "$REVIEWED_DIGEST"
devstatus -C "$LEGACY" migration audit --target "$CANDIDATE"
devstatus -C "$CANDIDATE" brief DS-01
devstatus -C "$LEGACY" migration rollback --target "$CANDIDATE"
```

Staging installs blocking hooks and local transport restrictions only on the candidate. Private archives are under `.git/devstatus/backup/.local/`. Compare the task state and verify negative read, write, resume, commit and pre-push cases. The full suite includes an offline rehearsal with synthetic repositories in `tests/test_migration_rehearsal.py`.

Rollback verifies the original identity and record digests, records the retirement of the candidate and leaves its Git restrictions in place. Return the host to the untouched original and repeat the original `./repo check`. Retain the candidate for investigation if any check fails. If the source changed, pause both workspaces and review the discrepancy. Never disable the original hooks to make a test pass.

For the PR review, a temporary checkout populated from `b5a5e6a` also ran the original `./repo install` and `./repo check`. A synthetic paused DS-01 survived staging. The candidate rejected cross-project reads, edits, resume and pre-push. The original check returned identical output after rollback. No production workspace, live remote or release was exercised.
