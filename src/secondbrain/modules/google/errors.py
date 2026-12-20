"""Error classes shared by the Google modules. `code` is a fixed word, safe to print and store."""

from __future__ import annotations

HTTP_TIMEOUT = 20.0
READ_TIMEOUT = 8.0  # reads: the owner is waiting for the reply


class GoogleError(Exception):
    """Base class. `code` is a fixed word, safe to print and to store."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AuthExpired(GoogleError):
    """Access is denied (bad or missing key, calendar not shared, token refused)."""


class GoogleTemporary(GoogleError):
    """Network trouble, 5xx or 429: retry later."""
