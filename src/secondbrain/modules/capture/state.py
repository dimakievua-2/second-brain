"""Pure decisions of the capture flow: no I/O, no clock."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from secondbrain.modules.ai.schema import Intent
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


def decide(intent: Intent, has_draft: bool) -> Action:
    """The intent table of the plan (D-D)."""
    if intent is Intent.question:
        return Action.QUESTION
    if intent is Intent.other:
        return Action.NOTED
    if intent is Intent.new_event:
        return Action.REPLACE if has_draft else Action.CREATE
    return Action.UPDATE if has_draft else Action.NO_DRAFT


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
