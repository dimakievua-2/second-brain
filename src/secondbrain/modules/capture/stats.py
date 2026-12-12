"""`capture-stats`: the owner's measurement of the capture flow. Numbers only, never text."""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import Text, cast, func, select
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import AiExecution, Capture, ChannelMessage, Job, MessageDocument
from secondbrain.modules.capture import state


@dataclass(frozen=True)
class StatRow:
    status: str
    revision: int
    seconds_to_card: float | None  # message received -> first model call recorded
    is_file: bool = False
    prompt_tokens: int | None = None  # max over this capture's first-try-valid calls


@dataclass(frozen=True)
class Stats:
    total: int  # without `ignored`
    ignored: int
    first_try: int
    corrected: int
    rejected: int
    failed: int
    other: int  # received, extracting, awaiting_confirmation, superseded
    median_seconds: float | None
    files: int = 0  # file captures, without `ignored`
    max_prompt_tokens: int | None = None


def compute(rows: list[StatRow]) -> Stats:
    counted = [r for r in rows if r.status != state.IGNORED]
    by = Counter(r.status for r in counted)
    confirmed = [r for r in counted if r.status == state.CONFIRMED]
    first_try = sum(1 for r in confirmed if r.revision == 0)
    seconds = [
        r.seconds_to_card
        for r in counted
        if r.seconds_to_card is not None and r.status != state.FAILED
    ]
    tokens = [r.prompt_tokens for r in rows if r.prompt_tokens is not None]
    return Stats(
        total=len(counted),
        ignored=len(rows) - len(counted),
        first_try=first_try,
        corrected=len(confirmed) - first_try,
        rejected=by[state.REJECTED],
        failed=by[state.FAILED],
        other=len(counted) - len(confirmed) - by[state.REJECTED] - by[state.FAILED],
        median_seconds=statistics.median(seconds) if seconds else None,
        files=sum(1 for r in counted if r.is_file),
        max_prompt_tokens=max(tokens) if tokens else None,
    )


def render(s: Stats) -> str:
    median = "n/a" if s.median_seconds is None else f"{s.median_seconds:.0f}"
    tokens = "n/a" if s.max_prompt_tokens is None else str(s.max_prompt_tokens)
    return "\n".join(
        [
            f"captures (without ignored): {s.total}",
            f"first-try correct: {s.first_try} of {s.total}",
            f"corrected, then confirmed: {s.corrected}",
            f"rejected: {s.rejected}",
            f"failed: {s.failed}",
            f"open or superseded: {s.other}",
            f"ignored (corrections, questions, notes): {s.ignored}",
            f"median seconds, message to card: {median}",
            f"file captures: {s.files}",
            f"max prompt tokens: {tokens}",
        ]
    )


def since_utc(day: str, tz: str = "Europe/Berlin") -> datetime:
    """`YYYY-MM-DD` as local midnight in UTC. ValueError on a bad date."""
    parsed = datetime.strptime(day, "%Y-%m-%d").date()
    return datetime.combine(parsed, time.min, tzinfo=ZoneInfo(tz)).astimezone(UTC)


def fetch_rows(factory: sessionmaker[Session], since: datetime | None) -> list[StatRow]:
    first_call = func.min(AiExecution.created_at)
    max_tokens = func.max(AiExecution.prompt_tokens).filter(AiExecution.first_try_valid.is_(True))
    is_file = (
        ChannelMessage.file_name.is_not(None)
        | select(MessageDocument.message_id)
        .where(MessageDocument.message_id == ChannelMessage.id)
        .exists()
        | select(Job.id)
        .where(
            Job.kind == "ingest_file",
            Job.payload["message_id"].astext == cast(ChannelMessage.id, Text),
        )
        .exists()
    )
    stmt = (
        select(
            Capture.status,
            Capture.revision,
            ChannelMessage.received_at,
            first_call,
            is_file,
            max_tokens,
        )
        .join(ChannelMessage, ChannelMessage.id == Capture.message_id)
        .outerjoin(AiExecution, AiExecution.capture_id == Capture.id)
        .where(Capture.deleted_at.is_(None))
        .group_by(
            Capture.id, ChannelMessage.id, ChannelMessage.received_at, ChannelMessage.file_name
        )
    )
    if since is not None:
        stmt = stmt.where(ChannelMessage.received_at >= since)
    with factory() as s:
        return [
            StatRow(
                status,
                revision,
                (called - received).total_seconds() if called is not None else None,
                bool(file_flag),
                int(tokens) if tokens is not None else None,
            )
            for status, revision, received, called, file_flag, tokens in s.execute(stmt).all()
        ]
