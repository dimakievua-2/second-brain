import json

import pytest
from pydantic import ValidationError

from secondbrain.modules.ai.schema import Extraction, Intent, When, extraction_json_schema


def test_minimal_extraction_and_enum_values():
    e = Extraction.model_validate({"intent": "new_event"})
    assert e.intent is Intent.new_event and e.prep_items == [] and e.when == When()
    assert {i.value for i in Intent} == {
        "new_event",
        "question",
        "correction",
        "confirmation",
        "other",
    }


@pytest.mark.parametrize(
    "parts",
    [
        {"day": 0},
        {"day": 32},
        {"month": 13},
        {"month": 0},
        {"weekday": "monday"},
        {"week_offset": -1},
        {"day_offset": -1},
        {"time": "24:00"},
        {"time": "9:30"},
        {"end_time": "12:60"},
        {"unknown": 1},
    ],
)
def test_when_rejects_bad_parts(parts):
    with pytest.raises(ValidationError):
        When.model_validate(parts)


def test_when_accepts_valid_parts():
    w = When.model_validate({"day": 31, "month": 12, "weekday": "thu", "time": "09:05"})
    assert (w.day, w.month, w.time) == (31, 12, "09:05")


def test_unknown_intent_and_extra_field_rejected():
    with pytest.raises(ValidationError):
        Extraction.model_validate({"intent": "dance"})
    with pytest.raises(ValidationError):
        Extraction.model_validate({"intent": "other", "date": "2026-01-01"})


def test_json_schema_is_serialisable_and_requires_intent():
    schema = extraction_json_schema()
    json.dumps(schema)
    assert schema["required"] == ["intent"]
    assert "when" in schema["properties"]
