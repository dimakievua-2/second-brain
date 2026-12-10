"""Extraction schema v0.1. The model fills it; it never computes dates (see `when.py`)."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


class Intent(StrEnum):
    new_event = "new_event"
    question = "question"
    correction = "correction"
    confirmation = "confirmation"
    other = "other"


class Weekday(StrEnum):
    mon = "mon"
    tue = "tue"
    wed = "wed"
    thu = "thu"
    fri = "fri"
    sat = "sat"
    sun = "sun"


class When(BaseModel):
    """Date parts copied from the message. All optional; Python does the arithmetic."""

    model_config = ConfigDict(extra="forbid")

    day: int | None = Field(default=None, ge=1, le=31)
    month: int | None = Field(default=None, ge=1, le=12)
    year: int | None = Field(default=None, ge=2000, le=2100)
    weekday: Weekday | None = None
    week_offset: int | None = Field(default=None, ge=0, le=8)
    day_offset: int | None = Field(default=None, ge=0, le=14)
    time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    @field_validator("time", "end_time")
    @classmethod
    def _hhmm(cls, value: str | None) -> str | None:
        if value is not None and not _TIME.fullmatch(value):
            raise ValueError("must be HH:MM, 24 h")
        return value


class Extraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Intent
    title: str | None = None
    location: str | None = None
    organisation: str | None = None
    prep_items: list[str] = Field(default_factory=list)
    document_role: str | None = None
    duration_min: int | None = Field(default=None, ge=1, le=1440)
    uncertain_fields: list[str] = Field(default_factory=list)
    when_text: str | None = None
    when: When = Field(default_factory=When)


def extraction_json_schema() -> dict[str, Any]:
    """The schema passed to Ollama's `format`: one source, the Pydantic models."""
    return Extraction.model_json_schema()
