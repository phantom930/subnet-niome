"""Errors with stable codes and the CLI exit code each one maps to (doc §9.3)."""

from __future__ import annotations

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_NOT_READY = 3
EXIT_REJECTED = 4
EXIT_CHAIN = 5
EXIT_DECLINED = 6


class NiomeError(Exception):
    """An error with a stable machine code, a CLI exit code and an optional fix hint."""

    exit_code = EXIT_UNEXPECTED

    def __init__(self, code: str, message: str, *, exit_code: int | None = None,
                 hint: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        if exit_code is not None:
            self.exit_code = exit_code
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        if self.details:
            out["details"] = self.details
        return out


class ConfigError(NiomeError):
    exit_code = EXIT_USAGE


class NotReady(NiomeError):
    exit_code = EXIT_NOT_READY


class Rejected(NiomeError):
    exit_code = EXIT_REJECTED


class ChainFailure(NiomeError):
    """Chain or network error that can be retried. `code` reuses bt.ErrorCode names."""

    exit_code = EXIT_CHAIN


class Declined(NiomeError):
    exit_code = EXIT_DECLINED

    def __init__(self, message: str = "declined at the confirmation prompt"):
        super().__init__("DECLINED", message)
