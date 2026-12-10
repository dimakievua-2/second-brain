"""Fixed registry of job kinds. A kind that is not registered fails at once (never guessed)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from secondbrain.modules.jobs.store import JobRecord


class JobError(Exception):
    """A handler failure with a fixed reason code (safe for `last_error`). Retried with backoff."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PermanentJobError(JobError):
    """A handler failure that retrying cannot fix: the job ends `failed` at once."""


class JobContinue(Exception):  # noqa: N818 - a signal, not an error
    """Raised by a handler that stopped at a safe point and wants to run again.

    Not a failure: no backoff, no `last_error`, attempts net unchanged, no failure hook.
    `after` delays the next run (default: due at once). While it is not due, other jobs run.
    """

    def __init__(self, after: timedelta = timedelta(0)) -> None:
        super().__init__()
        if after < timedelta(0):
            raise ValueError("after must not be negative")
        self.after = after


Handler = Callable[[dict[str, Any]], None]
FinalFailureHook = Callable[[JobRecord], None]  # receives ids only


@dataclass(frozen=True)
class JobKind:
    handler: Handler
    on_final_failure: FinalFailureHook | None = None


Registry = dict[str, JobKind]
