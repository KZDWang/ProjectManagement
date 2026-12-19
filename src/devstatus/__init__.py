"""DevStatus: proof-carrying task handoffs and guardrails for coding agents."""
from __future__ import annotations

__version__ = "0.2.0"

EXIT_OK = 0
EXIT_BLOCKED = 2       # Business block (PAUSED, STALE on stop, out-of-scope write) — native Claude Code hook block code
EXIT_RETRYABLE = 3     # Concurrent mutation or lock contention — safe for automatic retry
EXIT_INVALID_ARGS = 4  # Bad CLI usage, unknown task/project, or malformed input
EXIT_CORRUPTED = 5     # Hash-chain mismatch, truncated log, or tampered receipt

__all__ = [
    "__version__",
    "EXIT_OK",
    "EXIT_BLOCKED",
    "EXIT_RETRYABLE",
    "EXIT_INVALID_ARGS",
    "EXIT_CORRUPTED",
]
