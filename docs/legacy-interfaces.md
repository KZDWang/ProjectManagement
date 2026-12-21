# 07 · Material and deployment consumers

The repository review on 2026-12-21 covers main at `b5a5e6a` and PR #1 at `816ada5`. Both legacy interfaces disappeared from the PR in `d4f3e0c`. Commit dates show when code changed. Neither interface has an established last production use in the available evidence.

| Interface | Evidence in the old tree | Last confirmed external use |
| --- | --- | --- |
| 07A / F08 | `materials.py:73-106` exposes a read-only WSGI download API. `tests/test_materials.py:40` invokes it in process. `documents.py:388` and `recovery.py:128` use local files. | Unverified. Check access logs for successful version downloads, timestamps and client identity separately from index listing. |
| 07B / F09 | `devstatus.py:545-549` loads previous observations. `handoff.py:159-164` displays them. `portfolio_reader.js:26-28` reads a JSON response. `portfolio_check.py:295` reports real clients as NOT_RUN. | Unverified. Check consumer-side job logs for the last successful read, environment, consumer and record identity. |

Keep both compatibility decisions open until operational evidence is available. No server starts as part of the new CLI. It provides local version retrieval and historical observations. It does not serve the old HTTP API or claim wire compatibility with the old reader.

## Materials

Use relative paths under the workspace root. Material bytes and their hashes are part of the committed task contract. Keep sensitive and unapproved content out of the repository.

```sh
devstatus material add guide -t T --version v1 --file docs/guide.md
devstatus material adopt guide -t T --version v1
devstatus material show guide -t T
devstatus material read guide -t T --version v1
devstatus material add guide -t T --version v2 --file docs/guide-new.md
devstatus material adopt guide -t T --version v2
devstatus material withdraw guide -t T --version v2 --reason "Recalled upstream"
devstatus material rollback guide -t T --version v1
```

Only a previously adopted version that has not been withdrawn can be a rollback target. Each adoption changes the receipt pins. A withdrawal preserves the archive for audit and prevents further retrieval through the CLI. Existing Git history remains readable.

## Deployment observations

A missing observation has no effect on the task. An unreadable deployment record produces an explicit warning in the handoff. Oversized observations remain available in `handoff --unbounded`. The compact handoff reserves space for the task and its controls first.

An owner first checks the source for each environment and records why it is trusted. The input file is a local export, for example

```json
{"environment":"prod","version":"v4","observed_at":"2026-12-18T08:00:00Z","evidence":"release/384"}
```

```sh
devstatus deployment source prod -t T --file release.json --by owner --reason "Checked against the release job"
devstatus deployment observe prod -t T --by owner
devstatus deployment show prod -t T
```

Observation records include the file hash, source registration, environment, version, observation time, recording time and evidence. Wrong environments, future timestamps and older or repeated observations are refused. A handoff always reports current deployment as UNKNOWN beside the last observation. A file export cannot establish a live connection to a deployment platform.
