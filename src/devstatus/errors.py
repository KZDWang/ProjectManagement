"""Structured error taxonomy and machine-readable exit codes."""
from __future__ import annotations

from typing import Any, Dict, Optional

from . import (
    EXIT_BLOCKED,
    EXIT_CORRUPTED,
    EXIT_INVALID_ARGS,
    EXIT_RETRYABLE,
)


class DevStatusError(Exception):
    """Base error carrying a stable code, CLI exit code, and retry hint."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = EXIT_INVALID_ARGS,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.retryable = retryable
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "error_code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "exit_code": self.exit_code,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class BlockedError(DevStatusError):
    """Action denied by task pause, scope boundary, active worktree claim, or stale check."""

    def __init__(self, code: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, exit_code=EXIT_BLOCKED, retryable=False, details=details)


class RetryableError(DevStatusError):
    """Transient state change during read/write (e.g. stale journal cursor or concurrent edit)."""

    def __init__(self, code: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, exit_code=EXIT_RETRYABLE, retryable=True, details=details)


class ValidationError(DevStatusError):
    """Invalid user/agent parameter, missing identifier, or unsupported operation."""

    def __init__(self, code: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, exit_code=EXIT_INVALID_ARGS, retryable=False, details=details)


class IntegrityError(DevStatusError):
    """Tampered hash chain, corrupted machine-local journal mirror, or damaged JSON record."""

    def __init__(self, code: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, exit_code=EXIT_CORRUPTED, retryable=False, details=details)


def require(condition: Any, message: str, *, code: str = "INVALID_INPUT") -> None:
    if not condition:
        raise ValidationError(code, message)
