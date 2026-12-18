# Contributing to DevStatus

Use synthetic examples to describe a reproducible behavior. Include the project and task ID, the command, the expected result, the actual result and a control case. A report should make it possible to tell whether the problem concerns selection, evidence, a decision or recovery.

## Local development

Use Python 3.9 or later, Git and a POSIX environment. Install Node.js for the independent reader checks. Read [the workspace rules](AGENTS.md) before modifying the maintained checkout. The ordinary sample walkthrough requires no changes to Git configuration.

For an authorized maintainer checkout named `DevStatus` on `main`, review [the guard](repo) before running `./repo install`. It installs local hooks, binds the checkout and origin, restricts transports and records the approved file inventory. It is specific to the upstream repository. Existing hook policies and unrelated worktrees are outside its scope.

## Run tests

The tests live under `tests/`. Run individual modules from the root.

```sh
/usr/bin/python3 -IB tests/test_documents.py
/usr/bin/python3 -IB tests/test_context.py
```

The full suite includes startup checks that use an installed, reviewed inventory. Some repository policy tests configure a mock remote in a disposable fixture. They simulate transport locally. Run only the tests permitted in your workspace.

```sh
/usr/bin/python3 -B -m unittest discover -s tests -p 'test_*.py'
```

See [Verification](docs/verification.md) for the difference between unit tests, offline reader comparisons and handoff reproduction.

## What belongs in the repository

- Keep user-facing documentation, examples, tests, comments and command output in English.
- Keep the executable entry points at the root. Document new interfaces in [the command reference](docs/cli.md).
- Use generated data without remotes for demonstrations. Never include live workspace bindings, personal data, credentials, raw receipts, development notes or partner archives.
- Keep local notes and generated examples under the ignored `.local/` directory. Treat any file proposed for publication as public.
- For a change in behavior, include both the case that should work and a case that should stop. Do not weaken a version, scope or permission check to make an example pass.
