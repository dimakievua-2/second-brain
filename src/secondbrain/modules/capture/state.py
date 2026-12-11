"""Pure decisions of the capture flow: no I/O, no clock."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import ValidationError

from secondbrain.modules.ai.schema import Extraction, Intent, When
from secondbrain.modules.capture import card

# Statuses (the `capture.status` check constraint lists the same).
RECEIVED = "received"
EXTRACTING = "extracting"
AWAITING = "awaiting_confirmation"
CONFIRMED = "confirmed"
REJECTED = "rejected"
SUPERSEDED = "superseded"
FAILED = "failed"
IGNORED = "ignored"

PENDING_STATUSES = (RECEIVED, EXTRACTING)

# A draft left open this long is dropped when the next message arrives.
STALE_DAYS = 7


class Action(StrEnum):
    CREATE = "create"  # no open draft: a new draft from this message
    UPDATE = "update"  # open draft: apply the correction
    REPLACE = "replace"  # open draft, but a different event: re-ask the model without context
    NO_DRAFT = "no_draft"  # a correction/confirmation, but nothing is open
    QUESTION = "question"
    NOTED = "noted"


def _norm(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def _different_title(new_title: str | None, draft_title: str | None) -> bool:
    new, old = _norm(new_title), _norm(draft_title)
    if not new or not old:
        return False
    return new not in old and old not in new


def decide(
    intent: Intent,
    has_draft: bool,
    *,
    needs: str | None = None,
    when_changed: bool = False,
    new_title: str | None = None,
    draft_title: str | None = None,
) -> Action:
    """The intent table of the plan (D-D), plus the open-draft rules of T-018.

    1. A draft that still `needs` something: every reply is an answer (UPDATE), except a
       `new_event` with a clearly different title (REPLACE).
    2. A draft without `needs`: `other`/`question` that changed the date/time updates it.
    """
    if has_draft and needs is not None:
        if intent is Intent.new_event and _different_title(new_title, draft_title):
            return Action.REPLACE
        return Action.UPDATE
    if intent is Intent.question:
        return Action.UPDATE if has_draft and when_changed else Action.QUESTION
    if intent is Intent.other:
        return Action.UPDATE if has_draft and when_changed else Action.NOTED
    if intent is Intent.new_event:
        return Action.REPLACE if has_draft else Action.CREATE
    return Action.UPDATE if has_draft else Action.NO_DRAFT


_WHEN_PARTS = ("day", "month", "weekday", "day_offset", "week_offset", "time", "end_time")
_DATE_PARTS = ("day", "month", "year", "weekday", "week_offset", "day_offset")


def has_when_part(when: When) -> bool:
    return any(getattr(when, f) is not None for f in _WHEN_PARTS)


def has_date_part(when: When) -> bool:
    return any(getattr(when, f) is not None for f in _DATE_PARTS)


def when_changed(old: dict | None, new: Extraction) -> bool:
    """Did the answer bring a `when` that differs from the draft's?"""
    if not has_when_part(new.when):
        return False
    try:
        old_ext = Extraction.model_validate(old)
    except ValidationError:
        return True
    # Compare what the draft would hold after the merge (a time-only "10:00" on a 10:00 draft
    # is not a change).
    return merge_update(old_ext, new).when != old_ext.when


def _blank(value: str | None) -> bool:
    return value is None or not value.strip()


def merge_update(old: Extraction, new: Extraction) -> Extraction:
    """The answer on top of the draft: what the answer leaves empty stays as it was."""
    filled: set[str] = set()
    values: dict[str, Any] = {}
    for field in ("title", "location", "organisation", "document_role"):
        if _blank(getattr(new, field)):
            values[field] = getattr(old, field)
            filled.add(field)
    if new.duration_min is None:
        values["duration_min"] = old.duration_min
        filled.add("duration_min")
    if not any(not _blank(item) for item in new.prep_items):
        values["prep_items"] = old.prep_items
        filled.add("prep_items")

    if not has_when_part(new.when) and not has_date_part(new.when):
        values["when"] = old.when
        values["when_text"] = old.when_text
        filled.update(("when", "when_text"))
    elif not has_date_part(new.when) and has_date_part(old.when):
        # time-only answer: the draft's date stays, the old end time belonged to the old time
        parts = {f: getattr(old.when, f) for f in _DATE_PARTS}
        values["when"] = When(**parts, time=new.when.time, end_time=new.when.end_time)
        values["when_text"] = new.when_text
    uncertain = [f for f in new.uncertain_fields if f not in filled]
    return new.model_copy(update={**values, "uncertain_fields": uncertain})


@dataclass(frozen=True)
class WordOutcome:
    status: str | None  # the draft's new status; None = it stays open
    reply: str


def word_outcome(word: Literal["yes", "no"], needs: str | None) -> WordOutcome:
    """Yes / no on the open draft (D-G). Yes on a draft that still lacks its date re-asks."""
    if word == "no":
        return WordOutcome(REJECTED, card.REPLY_DROPPED)
    if needs is not None:
        return WordOutcome(None, card.QUESTION_WHEN)
    return WordOutcome(CONFIRMED, card.REPLY_SAVED)
