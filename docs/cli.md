# Command reference

Run commands from the DevStatus root. Begin with [the four local examples](getting-started.md). The supported portfolio contains only registered synthetic projects.

## Inspect a project

| Command | Result |
| --- | --- |
| `./status` | JSON for the single checkout binding in `binding.json` and `projects.json`. The optional local record follows `receipt.schema.json`. |
| `./project-status PROJECT CHANGE` | Current inputs, historical verification, decisions, observed runtime and access scope. |
| `./project-docs PROJECT CHANGE [PURPOSE [VERSION]]` | Current and previous versions, decisions, source integrity and trial records. A purpose filter limits coverage. |
| `./project-check PROJECT CHANGE` | Independent check of changed files, declared dependencies and required test evidence. |
| `./project-handoff PROJECT CHANGE` | A read-only summary built from original records. |
| `./project-rehearse PROJECT CHANGE` | Rebuild the handoff in a temporary directory, compare it, then dispose of that directory. |

The five project commands above also accept a trailing `--text`. Check both the exit code and the result fields. See [Verification](verification.md).

## Work with a journal

```sh
./project-work reports T-01 show
printf '%s\n' '{"request":"resume templates T-01 [spec]"}' | ./project-work ask
```

`ask` reads one JSON object and `ask-loop` accepts a stream. See [Agent integration](agent-integration.md) for polling, read budgets and the retention policy.

The following operations use `./project-work PROJECT CHANGE OPERATION`. Except for `show`, pass one JSON object on standard input. Do not send the sample placeholders literally.

| Operation | Input and effect |
| --- | --- |
| `show` | No input. Return the full view, cursor, head and current control state. |
| `at` | `{"as_of":"2026-01-02T12:00:00Z"}` selects effective time. Supply `known_at` to limit what was recorded by a given time. |
| `event` | `{"id":"s1","head":"<head>"}` selects one visible event at a checked head. |
| `append` | Supply a fresh `cursor` and an `item`. Creates an ordered local record after validation. |
| `rebuild` | Supply the current `cursor`. Rebuild derived state from the original records. |
| `adopt` | Supply a current `cursor` and an explicit `approval` for a synthetic document. |

### Event example

Only use authorized synthetic data. Read the cursor from the latest successful view. On a conflict, inspect the new view before deciding what to do.

```json
{
  "cursor": "<cursor>",
  "item": {
    "id": "r1",
    "actor": "registrar",
    "kind": "REGISTER",
    "object": "preview",
    "text": "Preview two columns locally"
  }
}
```

A registrar defines objects and goals. A worker can record a choice, attempt or check. A paired `START` and `RESULT` connects a result to its original attempt. Verify the receipt for an unresolved attempt before retrying. An owner sets decisions and limits or withdraws them by reference. The journal validates actor, event type, scope, input version and references. These roles model a local exercise.

Document approval is separate. A synthetic approval includes the exact `handoff.scope`, owner, authority, author, decision ID, purpose, track, version, text, quote, reason and predecessor. For example, the following is an approval shape for an unused demo purpose.

```json
{
  "cursor": "<cursor>",
  "approval": {
    "scope": {"project": "templates", "change": "T-01", "target": "templates-local"},
    "actor": "owner", "authority": "SYNTHETIC_B_APPROVAL", "by": "sample-owner",
    "id": "format1", "purpose": "format", "track": "demo", "version": "v1",
    "body": "Show the number in column two.",
    "quote": "Use a number in the preview.", "reason": "Distinguish similar records.",
    "supersedes": null
  }
}
```

A later approval must identify the end of the replacement chain. Optional effective and expiry times narrow its validity. Expiry does not restore an earlier decision. A draft or working choice does not change the adopted version.

## Isolated CSV exercise

This optional exercise uses a separately initialized local profile. It requires an installed, verified repository guard with no active maintenance task. Initializing a profile creates a new exercise and changes the active binding. Do this only with the maintainer's permission. Profiles from older releases are not reused.

| Mode | Record events | Run a local CSV trial |
| --- | --- | --- |
| `READ` | No | No |
| `READ_TRIAL` | No | Yes |
| `CAPTURE` | Yes | No |
| `CAPTURE_TRIAL` | Yes | Yes |

The following example writes synthetic records and runs a local trial. The first split fails on the comma inside the title. The retry uses a CSV reader on the same row.

```sh
./project-work drill-init CAPTURE_TRIAL "Harbor Reports"
printf '%s\n' 'Harbor Reports, use number in the preview. Do not publish. Try a comma split with title "Cloud,South".' | ./project-work drill
printf '%s\n' 'Harbor Reports, retest the same row with a standard CSV reader.' | ./project-work drill
./project-work drill-readonly
```

Omit the business argument during authorized initialization to include both Harbor Reports and Spruce Templates. Name the business in each request when both are enabled. Use plain English and quote example titles. The limited exercise grammar recognizes explicit choices, pauses, questions and retention restrictions. It cannot authorize changes to the main version or an external release. Inspect the returned proof and permissions before proceeding.
