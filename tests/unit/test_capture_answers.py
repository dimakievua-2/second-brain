"""T-018: answers to an open draft update it (state rules, merge, few-shot)."""

from __future__ import annotations

import pytest

from secondbrain.modules.ai import prompt
from secondbrain.modules.ai.schema import Extraction, Intent, When
from secondbrain.modules.capture import state

A = state.Action
ALL = [Intent.new_event, Intent.question, Intent.correction, Intent.confirmation, Intent.other]


def ext(**kw) -> Extraction:
    kw.setdefault("intent", "correction")
    return Extraction.model_validate(kw)


@pytest.mark.parametrize("intent", ALL)
def test_needs_draft_every_intent_updates_except_different_new_event(intent):
    got = state.decide(intent, True, needs="no_date", new_title="Dentist", draft_title="Dentist")
    assert got is A.UPDATE


@pytest.mark.parametrize(
    ("new", "old", "action"),
    [
        ("Haircut", "Dentist", A.REPLACE),
        ("dentist", "  Dentist ", A.UPDATE),
        ("Dentist Weber", "Dentist", A.UPDATE),
        ("Dentist", "Dentist Weber", A.UPDATE),
        ("", "Dentist", A.UPDATE),
        (None, "Dentist", A.UPDATE),
        ("Haircut", None, A.UPDATE),
    ],
)
def test_needs_draft_new_event_title(new, old, action):
    assert (
        state.decide(Intent.new_event, True, needs="no_date", new_title=new, draft_title=old)
        is action
    )


@pytest.mark.parametrize(
    ("intent", "changed", "action"),
    [
        (Intent.other, False, A.NOTED),
        (Intent.other, True, A.UPDATE),
        (Intent.question, False, A.QUESTION),
        (Intent.question, True, A.UPDATE),
        (Intent.new_event, True, A.REPLACE),
        (Intent.correction, False, A.UPDATE),
        (Intent.confirmation, False, A.UPDATE),
    ],
)
def test_no_needs_draft(intent, changed, action):
    assert state.decide(intent, True, when_changed=changed) is action


def test_no_draft_ignores_the_extra_arguments():
    assert state.decide(Intent.other, False, when_changed=True) is A.NOTED
    assert state.decide(Intent.new_event, False, needs="x") is A.CREATE


def test_when_changed():
    old = ext(when={"weekday": "tue", "time": "10:00"}).model_dump(mode="json")
    assert not state.when_changed(old, ext(when={"weekday": "tue", "time": "10:00"}))
    assert state.when_changed(old, ext(when={"weekday": "tue", "time": "11:00"}))
    assert not state.when_changed(old, ext())
    assert not state.when_changed(old, ext(when={"time": "10:00"}))  # time-only, same time
    assert state.when_changed(old, ext(when={"time": "11:00"}))
    assert state.when_changed({"bad": 1}, ext(when={"time": "11:00"}))
    assert state.when_changed(None, ext(when={"time": "11:00"}))
    assert not state.when_changed(None, ext())


def test_when_part_helpers():
    assert not state.has_when_part(When(year=2027))
    assert state.has_when_part(When(end_time="10:00"))
    assert state.has_date_part(When(year=2027))
    assert not state.has_date_part(When(time="10:00"))


def test_merge_keeps_what_the_answer_leaves_empty():
    old = ext(
        title="Dentist",
        location="Praxis",
        organisation="Org",
        document_role="role",
        duration_min=30,
        prep_items=["X-ray"],
        when_text="Tue",
        when={"weekday": "tue", "time": "10:00"},
    )
    new = ext(title=" ", location="", prep_items=[" "], uncertain_fields=["title", "when"])
    got = state.merge_update(old, new)
    assert (got.title, got.location, got.organisation) == ("Dentist", "Praxis", "Org")
    assert (got.document_role, got.duration_min, got.prep_items) == ("role", 30, ["X-ray"])
    assert got.when == old.when and got.when_text == "Tue"
    assert got.uncertain_fields == []
    assert got.intent is Intent.correction


def test_merge_answer_wins_and_uncertain_stays():
    old = ext(title="Dentist", when={"weekday": "tue"})
    new = ext(title="Doctor", when={"weekday": "wed"}, when_text="Wed", uncertain_fields=["title"])
    got = state.merge_update(old, new)
    assert got.title == "Doctor" and got.when.weekday == "wed" and got.when_text == "Wed"
    assert got.uncertain_fields == ["title"]


def test_merge_time_only_keeps_the_date():
    old = ext(when={"weekday": "wed", "week_offset": 0, "time": "09:00", "end_time": "10:00"})
    new = ext(when={"time": "10:30"}, when_text="10:30")
    got = state.merge_update(old, new)
    assert got.when == When(weekday="wed", week_offset=0, time="10:30")
    assert got.when_text == "10:30"


def test_merge_time_only_without_old_date_is_new_as_is():
    old = ext(when={"time": "09:00"})
    assert state.merge_update(old, ext(when={"time": "10:30"})).when == When(time="10:30")


def test_merge_full_answer_replaces_incomplete_date():
    old = ext(when={"day": 18})
    new = ext(when={"day": 18, "month": 12, "time": "14:00"})
    assert state.merge_update(old, new).when == new.when


def test_merge_date_only_answer_drops_old_time():
    old = ext(when={"weekday": "tue", "time": "10:00"})
    got = state.merge_update(old, ext(when={"weekday": "thu"}))
    assert got.when == When(weekday="thu")


def test_correction_examples_validate_and_include_schule():
    for _, expected in prompt.CORRECTION_EXAMPLES:
        Extraction.model_validate(expected)
    assert any("Elternabend" in text for text, _ in prompt.CORRECTION_EXAMPLES)
