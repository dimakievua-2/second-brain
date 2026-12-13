"""One-time: give already confirmed captures their event (D-F). Counts only, never text."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from secondbrain.modules.events.plan import PlannedReminder, plan_reminders
from secondbrain.modules.events.repo import BackfillCapture


class BackfillRepo(Protocol):
    def captures_without_event(self) -> list[BackfillCapture]: ...
    def save(self, capture_id: uuid.UUID, now: datetime) -> list[PlannedReminder] | None: ...


@dataclass(frozen=True)
class BackfillResult:
    events: int = 0
    reminders: int = 0
    skipped_no_date: int = 0

    def render(self) -> str:
        return (
            f"events: {self.events}, reminders: {self.reminders}, "
            f"skipped (no date): {self.skipped_no_date}"
        )


def run_backfill(
    repo: BackfillRepo, timezone: str, now: datetime, *, dry_run: bool
) -> BackfillResult:
    """Each capture is saved in its own transaction; `dry_run` only counts."""
    events = reminders = skipped = 0
    for cap in repo.captures_without_event():
        if cap.starts_at is None:
            skipped += 1
            continue
        if dry_run:
            planned: list[PlannedReminder] | None = plan_reminders(
                cap.starts_at, cap.all_day, timezone, now
            )
        else:
            planned = repo.save(cap.id, now)
        if planned is None:
            skipped += 1
            continue
        events += 1
        reminders += len(planned)
    return BackfillResult(events, reminders, skipped)
