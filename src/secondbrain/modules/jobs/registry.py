"""Fixed registry of job kinds. A kind that is not registered fails at once (never guessed)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from secondbrain.modules.jobs.store import JobRecord


class JobError(Exception):
    """A handler failure with a fixed reason code (safe for `last_error`). Retried with backoff."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PermanentJobError(JobError):
    """A handler failure that retrying cannot fix: the job ends `failed` at once."""


Handler = Callable[[dict[str, Any]], None]
FinalFailureHook = Callable[[JobRecord], None]  # receives ids only


@dataclass(frozen=True)
class JobKind:
    handler: Handler
    on_final_failure: FinalFailureHook | None = None


Registry = dict[str, JobKind]
