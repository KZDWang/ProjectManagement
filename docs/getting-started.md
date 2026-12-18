# Getting started

Use the checkout directory named `DevStatus` as your working directory. The launchers use `/usr/bin/python3` and a local Git executable. The examples require a POSIX filesystem. macOS is the tested environment.

## Prepare the examples

On a new checkout, run these commands in order.

```sh
/usr/bin/python3 --version
git --version
/usr/bin/python3 -IB portfolio_demo.py
/usr/bin/python3 -IB documents_demo.py
/usr/bin/python3 -IB impact_demo.py
```

The first script creates four projects with five small local Git repositories. The second supplies document versions, decisions and trial evidence. The third supplies a test plan and recorded results. The repositories have no remotes. All three scripts use files inside the checkout.

The preview keeps example data in `.local/portfolio-demo-v3/`. If a step reports that its files already exist, inspect the existing example before proceeding. Repeating setup can obscure the history you are trying to understand. Older sample directories and exercise permissions are left untouched.

## Compare project boundaries

| Project and task | What to look for |
| --- | --- |
| `reports T-01` | The specification and implementation live in different repositories. The implementation has changed since a passing test. Work is paused. |
| `templates T-01` | The same task ID belongs to another project. Its specification, decision and verification remain independent. |
| `manuals DOC-9` | The recorded failure applies to the selected task. A change outside the task scope does not erase it. |
| `lab NEW-7` | There is a draft but no commit or test record. Missing evidence cannot establish a pass. |

```sh
./project-status reports T-01 --text
./project-status templates T-01 --text
./project-status manuals DOC-9 --text
./project-status lab NEW-7 --text
```

## Read a decision in context

```sh
./project-docs reports T-01 spec v1 --text
./project-docs reports T-01 spec --text
./project-docs templates T-01 spec --text
```

The report started as a single title column. Decision D2 added the date to distinguish reports with the same title. The proposed notes column was rejected. The sorting proposal remained a draft. Reading the original v1 leaves the current selection at v2. Templates retain their own v1.

## Hand off a blocked task

```sh
./project-handoff reports T-01 --text
./project-rehearse reports T-01 --text
```

Look for `Restored MATCH`, `Strict check BLOCKED` and `Decision PAUSED` together. The rehearsal rebuilt the same state from its sources. The person taking over still has to respect the pause.

## Troubleshooting

- **Unknown project or change** — use the exact pair in the table. Check that setup completed in this checkout.
- **No catalog or test plan** — the document and check scripts follow portfolio setup. A missing registration stays visible until supplied.
- **No permission to write** — ordinary queries are read-only. The synthetic trial has separate controls documented in the [command reference](cli.md).
- **No automatic agent updates** — the host has to call DevStatus. Start with the [Python example](agent-integration.md).

For the meaning of status fields and exit codes, see [Verification](verification.md).
