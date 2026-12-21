# Contributing to DevStatus

Contributions are welcome! DevStatus is designed to stay fast, deterministic, and dependency-free.

## Local Setup

1. Requires **Python 3.9+** and **Git** on macOS or Linux.
2. Optional editable install:
   ```bash
   pip install -e .
   ```
   Or invoke `./devstatus` directly from the checkout root.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
python3 examples/demo_walkthrough.py
```

## Design Rules for Pull Requests

Start with [the four handoff questions](docs/product-scope.md). Explain which decision becomes safer or which missing evidence becomes visible. Keep the everyday agent workflow usable without optional records or services.

- **No third-party runtime dependencies** in `pyproject.toml`.
- **Test both positive and blocked paths**: Every new guardrail or state transition should test both the permitted case (`EXIT_OK = 0`) and the blocked/tampered case (`EXIT_BLOCKED = 2` or `EXIT_CORRUPTED = 5`).
- **Keep Git-tracked artifacts human-diffable**: Files under `.devstatus/` must remain deterministic, sorted-key JSON or plain Markdown; binary caches and verbose logs belong under `<git-common-dir>/devstatus/` (or `.devstatus/local/`).
