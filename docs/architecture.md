# How DevStatus builds a handoff

A task is identified by a project and a change ID. Within that scope, a document has a purpose, a working choice belongs to an object, and each test refers to a specific input. The handoff combines those facts at read time.

```text
project + change
    |
    +-- Git inputs and receipts ---------> previous result and applicability
    +-- document originals + decisions --> current version by purpose
    +-- change plan + check results ----> missing or invalid evidence
    |                                      |
    +--------------------------------------> handoff
    |                                          |
    +-- ordered task events ------------------> agent view
```

## Evidence sources

| Code | Responsibility |
| --- | --- |
| `devstatus.py`, `portfolio.py` | Resolve an explicit scope, inspect allowed Git inputs and verify the referenced evidence. |
| `documents.py`, `materials.py` | Read originals and decision chains. The materials API describes versioned read-only downloads. No server starts during a query. |
| `impact_git.py`, `impact.py` | Compare base, HEAD, index and working files. Check registered references, required tests and evidence digests. |
| `handoff.py`, `recovery.py` | Assemble the handoff, reproduce it in an empty directory and exercise local recovery scenarios. |
| `journal.py` | Verify ordered events and derive the current or historical task view. |
| `task_context.py`, `context_eval.py` | Select evidence for one request, enforce response budgets and evaluate synthetic scenarios. |

## Version and time

A passing result belongs to the inputs that were checked. A change can make that result stale without erasing the original record. A newer document becomes current only through a valid adoption. A working choice records an experiment and cannot adopt a specification.

The journal distinguishes when an event was recorded from when it takes effect. A historical query can ask what was effective at a particular instant or what was known by then. The ordered originals, their digests and the checkpoint support reconstruction. A derived index can be rebuilt when it is missing.

## Cost of a long session

A long-lived process can reuse matching file digests and verified prefixes of the task journal. Cache entries are bounded and local to the process. The reader still checks current files and journal originals. The cost of reading and validating a growing history can increase even when the reply stays small.

An agent host can replace the previous selection with a fresh one or keep it after a validated unchanged response. This limits repeated tool output. Total model input also depends on host behavior. See [Agent integration](agent-integration.md).

## Limits

- Examples run against an explicit, synthetic registry. Discovery and classification of an arbitrary document tree are outside the preview.
- Coverage depends on declared paths and dependencies. A missing declaration can hide an impact.
- Project names, task references and English commands should be explicit. Confirm the returned scope before acting. Complex negation, reopened tasks and dependency changes need human review.
- Synthetic actors model roles. They cannot establish real identities, authorize deployment, or prove what is running on a remote service.
