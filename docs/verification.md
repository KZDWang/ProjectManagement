# Verification and recovery

A handoff combines several independent judgments. Keep them separate when deciding what to tell a user.

| Field or output | What it answers |
| --- | --- |
| Previous verification | What did the recorded test run report? |
| Applicability | Does the input digest still describe the selected workspace or task? |
| Evidence status | Can the referenced record be read and verified? |
| Strict check | Are registered changes covered, required checks present and applicable evidence complete? |
| Decision | Has the owner paused or resumed this task? |
| Reproduction | Can the same handoff be reconstructed in an empty directory? |
| Runtime | Does a recorded observation identify a running build? Without current evidence the live state remains unknown. |

## Read the exit code in context

A successful read means the query completed. Inspect the returned facts before taking any action. A strict check exits with `0` on `PASS` and `2` on a blocked check or query error. Inspect the JSON to distinguish missing tests from an input error. A rehearsal can exit successfully after reproducing a blocked handoff.

```sh
./project-check templates T-01 --text
./project-rehearse templates T-01 --text
./project-rehearse reports T-01 --text
```

Reproduction checks content and file modes in temporary storage. It does not run the missing tests, reverse a pause, check a live service or grant release permission.

## Offline evaluations

After [setup](getting-started.md), these commands exercise the project readers. Both use Python and Node.js. A missing reader is reported as `NOT_RUN`. These commands do not assess real agent clients.

```sh
/usr/bin/python3 -IB portfolio_check.py
/usr/bin/python3 -IB portfolio_check.py --frozen
```

The first checks mutable inputs across the batch. Even if all eight reader results pass, observations at different instants cannot establish one shared snapshot. Expect `UNCONFIRMED` and exit code `2` in that case. The second uses one fixed synthetic inventory. Matching results can establish `PASS` for that inventory and exit code `0`. The checks bind each question to a digest and compare the two readers against the same expectations. A changed question without a matching reviewed digest is a harness error.

Additional experiments create their own synthetic data.

| Command | Scope |
| --- | --- |
| `/usr/bin/python3 -IB context_eval.py` | Compare a checklist, full memory and task-specific context across fresh processes. |
| `/usr/bin/python3 -IB context_eval.py --drill` | Compare capture, refusal, pause and CSV trial behavior. |
| `/usr/bin/python3 -IB context_eval.py --method` | Observe failures, compare methods, trace affected tasks and rehearse rollback in memory. |
| `/usr/bin/python3 -IB context_eval.py --method-next` | Compare interpretations of a directive following a quotation. No method is installed. |
| `/usr/bin/python3 -IB tests/test_context.py --measure-loop` | Measure example transport and selection sizes. The measurements cover serialized bytes. Model usage and billing are outside the experiment. |

The methods are controlled local comparisons. They do not measure production reliability, independent human preferences or time saved.

## Additional recovery exercises

- `./project-rehearse --startup` checks the installed runtime inventory and rebuilds a task for a fresh interpreter. An optional runtime SHA-256 pins an expected bundle. Run it only after reviewing and installing the local guard.
- `./project-rehearse --receive` tests a temporary synthetic receiver, including claims, verification, revocation and receipt handling. `--receive-loop` is the line-oriented test driver. Its identities are temporary.
- `./project-rehearse --patrol` compares a local inventory with a read-only inspection of a synthetic receiver. It does not inspect other projects or agent windows.

The public materials contract is in `materials.openapi.json`. The in-process tests cover version selection and download integrity without starting a service.
