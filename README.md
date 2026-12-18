# DevStatus

**Give a coding agent the evidence it needs to pick up a task.**

A test passed yesterday. Today the implementation has changed, the owner has paused work, and two checks are missing. An agent reading the last test result alone could easily continue. DevStatus checks the files, decisions and test records together and tells the next agent where to stop.

DevStatus is a local command-line tool with JSON output. This preview runs on four bundled synthetic projects. Queries run offline, with no model account, server or API key. Connecting an arbitrary repository and automatically capturing a host's conversations are outside this release.

## Try it

Use a fresh checkout on macOS with Git and Python 3.9 or later at `/usr/bin/python3`. The command-line tools use the Python standard library. Node.js is optional for cross-reader tests.

```sh
git clone https://github.com/KZDWang/ProjectManagement.git DevStatus
cd DevStatus
/usr/bin/python3 -IB portfolio_demo.py
/usr/bin/python3 -IB documents_demo.py
/usr/bin/python3 -IB impact_demo.py
```

Run the setup scripts once. They write local examples under `.local/portfolio-demo-v3/` and refuse to overwrite an existing setup.

Two projects both have a task called `T-01`. Check each one.

```sh
./project-check templates T-01 --text
./project-check reports T-01 --text
```

The template task passes. The report task deliberately exits with code `2` and prints the reason.

```text
reports · T-01  BLOCKED
Decision PAUSED  Previous verification PASS / STALE  A check grants no permission to resume or release.
app/export.py  worktree/MODIFIED  spec, acceptance
Passing checks 8/10  Version match yes
MISSING_TEST  test=original
MISSING_TEST  test=one-decision
```

The eight recorded checks match their inputs. Two required checks are absent, and the earlier passing run describes an older workspace. A pause remains in force independently of both results.

## Follow the evidence

| Question | Command |
| --- | --- |
| Which inputs changed since the last run? | `./project-status reports T-01 --text` |
| Why is v2 current when a v4 draft exists? | `./project-docs reports T-01 spec --text` |
| What does a replacement agent need to know? | `./project-handoff reports T-01 --text` |
| Can a fresh directory reproduce that conclusion? | `./project-rehearse reports T-01 --text` |

Omit `--text` for JSON. A handoff can reproduce a blocked decision exactly. Reproduction, test coverage and permission to act are separate results.

## Use it in an agent loop

```sh
printf '%s\n' '{"request":"resume reports T-01 [spec]"}' | ./project-work ask
```

The response identifies the task and its evidence, including `strict`, `pending`, `next_step` and `execution`. A host can keep one `ask-loop` process open and use `AgentSlot` to replace the current context when evidence changes. The host controls how much conversation history it sends to the model.

## Documentation

- [Getting started](docs/getting-started.md) walks through the four sample projects and common setup issues.
- [Agent integration](docs/agent-integration.md) includes a working Python polling client and bounded evidence retrieval.
- [Command reference](docs/cli.md) covers queries, task history, synthetic previews and write boundaries.
- [Architecture](docs/architecture.md) explains how evidence moves from Git and the journal to an agent.
- [Verification](docs/verification.md) describes what each check proves and how to reproduce it.
- [Contributing](CONTRIBUTING.md) covers development, testing and repository controls.

Licensed under [Apache 2.0](LICENSE).
