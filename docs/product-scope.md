# What belongs in DevStatus

**Goal** — A developer or coding agent can resume one authorized change, tell what is settled, see the remaining risks and reproduce the evidence. A repository, Git and Python are enough.

## Four questions at handoff

| Question | Evidence to keep |
| --- | --- |
| What was decided? | Adopted specification and version, applicable constraints, working decisions and discarded attempts with their origin. A working note cannot replace an adopted specification. |
| What can I do now? | Selected task, repository, scope, pause, claim, dependencies and active restrictions. The host enforces access before reading. Check the specific operation with the guard. |
| What was checked? | Pinned command, input hashes, result and stale reasons. Report outstanding required checks, coverage review and acceptance separately. |
| What should the next session do? | One actionable next step, the relevant previous failure and a way to retrieve details. |

## Boundaries

- **Planning stays in the existing tracker.** Reuse a task ID and a short objective. Keep backlog ordering, schedules, estimates, team assignments and progress reporting there. A claim coordinates edits between worktrees.
- **Authorization stays with the owner and host.** Use an existing grant while its scope and conditions hold. Ask when the task is ambiguous, requirements conflict, access must expand or a protected operation needs approval. Returning to the same approved task does not require a new sign-off.
- **Verification stays reproducible locally.** An ordinary task with an authorized command needs only `brief`, `log` and `verify` in the agent session. Use formal acceptance for defined criteria and changed requirements. A verified command does not establish independent acceptance or release authority.
- **Delivery stays in existing services.** CI executes checks. Repository review protects policy changes and reviewer identity. Deployment tooling publishes builds. DevStatus can retain the last sourced observation and always labels current deployment unknown.

## Optional inputs

An adopted material is part of the task's evidence. Changing, withdrawing or losing it invalidates prior proof. A deployment observation is historical context. Missing or oversized deployment history must leave task controls and verification usable. Keep optional command handlers out of the daily execution path. Use the separate migration command only for an isolated copy of the legacy workspace.

## Review a proposed feature

Identify the handoff question it answers, the evidence it consumes and a failure that a regression test can reproduce. Check that ordinary work still runs without new accounts, optional records or approvals. If a tracker or deployment service already owns the operation, keep only the relevant reference or evidence here.

The daily workflow and isolation cases run in [the release tests](../tests/test_release_gates.py). The [walkthrough](../examples/demo_walkthrough.py) shows an owner and an agent working in a temporary repository.

## One-minute handoff exercise

Use a fresh session with no transcript. Start timing when the new client opens the authorized checkout. Ask it to explain the goal, one decision and its source, restrictions on delivery, current evidence, and the next concrete action. Compare its answer with the original constraints. A fast but incorrect answer fails.

1. Record the current gap with `devstatus log TEXT --next ACTION`. Keep decisions, their rationale and source in separate topics. The CLI does not import private conversations.
2. Start another client against the same task. Within 60 seconds it should answer all five questions using `brief` and the project alone. For another machine share reviewed Git records first. Local claims, hooks, logs and recovery refs stay local.
3. Interrupt a recorded START. The next session should inspect the pending operation before retrying it. A new round retains valid controls and clears old checkpoints.
4. Change a requirement or test input. Check that stale evidence stops completion. A new specification needs current coverage.
5. Check a forbidden merge with `devstatus guard --action merge`. The host or repository must enforce actual delivery permissions.

Keep the three everyday commands usable without a planning system, a deployment service, a migration, or individual approval of routine test runs. Measure whether a change reduces repeated explanation or prevents an incorrect action.
