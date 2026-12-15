"""Capture flow end to end with a fake repo and a fake model (no DB, no network)."""

from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from capture_fakes import DENTIST, T0, FakeClient, FakeRepo, Replies

from secondbrain.modules.ai.ollama import (
    ExtractionFailed,
    OllamaTimeout,
    OllamaUnavailable,
)
from secondbrain.modules.capture import card
from secondbrain.modules.capture.handler import ExtractHandler
from secondbrain.modules.capture.intake import CaptureIntake
from secondbrain.modules.jobs.registry import JobContinue, JobError, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

USER = uuid.uuid4()
CORRECT_11 = {**DENTIST, "intent": "correction", "when": {"weekday": "tue", "time": "11:00"}}
NO_DATE = {"intent": "new_event", "title": "Meeting with Anna"}
SAVED_DENTIST = "Saved ✓ Reminders: Mon 14 Dec 18:00, Tue 15 Dec 08:00."


class Env:
    def __init__(self, *answers):
        self.repo = FakeRepo()
        self.client = FakeClient(*answers)
        self.replies = Replies()
        self.now = T0
        self.intake = CaptureIntake(self.repo, lambda: self.now)
        self.handler = ExtractHandler(
            self.repo,
            self.client,
            "m",
            self.replies,
            "Europe/Berlin",
            lambda: self.now,
        )
        self.n = 0

    def send(self, text, at=None):
        self.n += 1
        return self.intake.on_text(USER, f"ext-{self.n}", text, at or self.now)

    def run(self):
        while self.repo.jobs:
            _, payload = self.repo.jobs.pop(0)
            self.handler(payload)

    def say(self, text):
        reply = self.send(text)
        self.run()
        return reply, self.replies.last


def with_draft(*extra):
    env = Env(DENTIST, *extra)
    env.send("Dentist next Tuesday 10:00, bring X-ray")
    env.run()
    return env


def test_new_event_makes_a_card():
    env = Env(DENTIST)
    assert env.send("Dentist next Tuesday 10:00, bring X-ray") == card.REPLY_READING
    env.run()
    assert env.replies.last == (
        "Draft: Dentist\nWhen: Tue 15 Dec, 10:00–11:00\nWhere: Praxis Weber\nBring: X-ray\n"
        "Reminders: Mon 18:00, Tue 08:00\n" + card.FOOTER
    )
    cap = env.repo.last_capture()
    assert (cap.status, cap.revision) == ("awaiting_confirmation", 0)
    assert len(env.repo.runs) == 1 and env.repo.runs[0][1].error is None
    assert env.repo.starts[cap.id][2] is False


def test_all_day_draft():
    env = Env({**DENTIST, "when": {"weekday": "tue"}})
    env.send("Dentist next Tuesday")
    env.run()
    assert "When: Tue 15 Dec (all day)" in env.replies.last
    starts, ends, all_day = next(iter(env.repo.starts.values()))
    assert all_day and ends is None and starts.isoformat() == "2026-12-14T23:00:00+00:00"


def test_yes_confirms_without_model():
    env = with_draft()
    calls = len(env.client.calls)
    assert env.send("Yes!") == SAVED_DENTIST
    assert len(env.client.calls) == calls and not env.repo.jobs
    assert env.repo.by_status("confirmed")
    assert len(env.repo.events) == 1  # exactly one event, written in the same tx


def test_no_rejects():
    env = with_draft()
    assert env.send("nein") == card.REPLY_DROPPED
    assert env.repo.by_status("rejected")


def test_correction_updates_the_draft():
    env = with_draft(CORRECT_11)
    reply, card_text = env.say("make it 11")
    assert reply == card.REPLY_READING
    assert card_text.startswith("Draft (updated): Dentist\nWhen: Tue 15 Dec, 11:00–12:00")
    draft = env.repo.by_status("awaiting_confirmation")[0]
    assert draft.revision == 1 and len(draft.correction_message_ids) == 1
    assert len(env.repo.by_status("ignored")) == 1  # the correction's own capture
    # context: one user turn, original first, then the correction; now = received_at of the new text
    last = env.client.calls[-1]
    assert last[-1]["content"] == (
        "Original: Dentist next Tuesday 10:00, bring X-ray\nCorrection: make it 11"
    )
    assert "Today is Thursday, 2026-12-10" in last[0]["content"]


def test_earlier_corrections_stay_in_order():
    env = with_draft(CORRECT_11, CORRECT_11)
    env.say("make it 11")
    env.say("and bring the card")
    last = env.client.calls[-1][-1]["content"]
    assert last.splitlines() == [
        "Original: Dentist next Tuesday 10:00, bring X-ray",
        "Correction: make it 11",
        "Correction: and bring the card",
    ]
    assert env.repo.by_status("awaiting_confirmation")[0].revision == 2


def test_correction_then_immediate_yes_confirms_the_corrected_revision():
    env = with_draft(CORRECT_11)
    assert env.send("make it 11") == card.REPLY_READING
    assert env.send("yes") == card.REPLY_ACK  # work is pending: queued, not applied
    assert len(env.repo.by_status("awaiting_confirmation")) == 1  # still the old revision
    env.run()
    texts = [t for _, t in env.replies.sent]
    assert texts[-2].startswith("Draft (updated)") and texts[-1].startswith(card.REPLY_SAVED)
    assert card.REPLY_CLOSED not in texts
    confirmed = env.repo.by_status("confirmed")
    assert len(confirmed) == 1 and confirmed[0].revision == 1
    assert len(env.client.calls) == 2  # the yes never reached the model


def test_yes_waits_for_an_earlier_correction_that_is_being_retried():
    env = with_draft(OllamaTimeout("x"), CORRECT_11)
    env.send("make it 11")  # job J1: fails once (timeout), then waits for a retry
    assert env.send("yes") == card.REPLY_ACK  # J2
    (_, p1), (_, p2) = env.repo.jobs
    with pytest.raises(JobError):
        env.handler(p1)
    # The retry of J1 is not due yet, so J2 is claimed first: it must wait, not confirm.
    with pytest.raises(JobContinue):
        env.handler(p2)
    assert (
        not env.repo.by_status("confirmed")
        and len(env.repo.by_status("awaiting_confirmation")) == 1
    )
    env.handler(p1)  # the retry succeeds
    env.handler(p2)
    confirmed = env.repo.by_status("confirmed")
    assert len(confirmed) == 1 and confirmed[0].revision == 1
    assert env.replies.last.startswith(card.REPLY_SAVED)


def test_fast_path_falls_back_to_the_queue_if_the_draft_moved():
    env = with_draft()
    draft = env.repo.by_status("awaiting_confirmation")[0]
    real = env.repo.tx

    def moved_tx():
        tx = real().__enter__()
        original = tx.open_draft

        def stale_read(user_id):
            found = original(user_id)
            # a job finished a correction between our read and our write
            env.repo.caps[draft.id] = replace(env.repo.caps[draft.id], revision=1)
            return found

        tx.open_draft = stale_read
        return nullcontext(tx)

    env.repo.tx = moved_tx
    assert env.send("yes") == card.REPLY_ACK  # not "already closed": queued for the job
    assert len(env.repo.jobs) == 1
    env.repo.tx = real
    env.run()
    assert env.repo.by_status("confirmed")[0].revision == 1


def test_failed_create_keeps_the_old_draft():
    other = {"intent": "new_event", "title": "Haircut", "when": {"day_offset": 1, "time": "14:00"}}
    env = with_draft(other, other)
    old = env.repo.by_status("awaiting_confirmation")[0]
    env.send("Haircut tomorrow 14:00")

    def break_capture():  # the new capture is no longer `extracting` when the job writes
        cap = env.repo.last_capture()
        env.repo.caps[cap.id] = replace(cap, status="failed")

    env.client.hook = break_capture
    env.run()
    assert env.replies.last == card.REPLY_CLOSED
    assert env.repo.caps[old.id].status == "awaiting_confirmation"


def test_yes_without_open_draft_is_plain_text():
    env = Env({"intent": "other"})
    assert env.send("yes") == card.REPLY_READING
    env.run()
    assert env.replies.last == card.REPLY_NOTED and len(env.client.calls) == 1


def test_stale_draft_is_superseded_by_the_next_message():
    env = with_draft({"intent": "other"})
    env.now = T0 + timedelta(days=8)
    assert env.send("yes") == card.REPLY_READING  # no open draft any more
    assert env.repo.by_status("superseded")
    env.run()
    assert not env.repo.by_status("confirmed")


def test_six_day_old_draft_is_still_open():
    env = with_draft()
    env.now = T0 + timedelta(days=6)
    assert env.send("yes").startswith(card.REPLY_SAVED)


def test_redelivery_is_ignored():
    env = Env()
    assert env.intake.on_text(USER, "same", "hello", T0) == card.REPLY_READING
    assert env.intake.on_text(USER, "same", "hello", T0) is None
    assert len(env.repo.jobs) == 1


def test_needs_question_then_answer():
    env = Env(
        NO_DATE, {**NO_DATE, "intent": "correction", "when": {"weekday": "tue", "time": "10:00"}}
    )
    env.send("Meeting with Anna")
    env.run()
    assert card.QUESTION_WHEN in env.replies.last and "When:" not in env.replies.last
    assert env.repo.last_capture().needs == "no_date"
    assert env.send("yes") == card.QUESTION_WHEN  # re-asks, stays open
    assert env.repo.by_status("awaiting_confirmation")
    _, answered = env.say("Tue 10:00")
    assert answered.startswith("Draft (updated): Meeting with Anna\nWhen: Tue 15 Dec, 10:00–11:00")
    assert env.repo.by_status("awaiting_confirmation")[0].needs is None
    assert env.send("ok").startswith(card.REPLY_SAVED)


def test_new_event_replaces_the_open_draft():
    other = {"intent": "new_event", "title": "Haircut", "when": {"day_offset": 1, "time": "14:00"}}
    env = with_draft(other, other)  # with context, then alone
    env.say("Haircut tomorrow 14:00")
    assert "Draft: Haircut\nWhen: Fri 11 Dec, 14:00–15:00" in env.replies.last
    assert env.replies.last.endswith("The open draft 'Dentist' was dropped.")
    assert len(env.repo.by_status("superseded")) == 1
    assert [c.extraction["title"] for c in env.repo.by_status("awaiting_confirmation")] == [
        "Haircut"
    ]
    # the second call carries the new text alone, no correction context
    assert env.client.calls[-1][-1]["content"] == "Haircut tomorrow 14:00"
    assert len(env.repo.runs) == 3


def test_new_event_turns_out_to_be_chatter_keeps_the_draft():
    env = with_draft({"intent": "new_event", "title": "x"}, {"intent": "other"})
    env.say("something")
    assert env.replies.last == card.REPLY_NOTED
    assert env.repo.by_status("awaiting_confirmation")[0].extraction["title"] == "Dentist"


@pytest.mark.parametrize(
    ("intent", "reply"),
    [
        ("question", "Nothing planned in the next 7 days (10–16 Dec)."),
        ("other", card.REPLY_NOTED),
        ("correction", card.REPLY_NO_DRAFT),
        ("confirmation", card.REPLY_NO_DRAFT),
    ],
)
def test_intents_without_a_draft(intent, reply):
    env = Env({"intent": intent})
    env.say("whatever")
    assert env.replies.last == reply
    assert env.repo.last_capture().status == "ignored"


@pytest.mark.parametrize(
    ("intent", "reply"),
    [("question", card.REPLY_QUESTION_OPEN_DRAFT), ("other", card.REPLY_NOTED)],
)
def test_question_and_other_leave_the_draft_open(intent, reply):
    env = with_draft({"intent": intent})
    env.say("whatever")
    assert env.replies.last == reply
    assert len(env.repo.by_status("awaiting_confirmation")) == 1


def test_question_is_answered_from_the_saved_events(caplog):
    from datetime import UTC, datetime

    from secondbrain.modules.events.query import AgendaItem

    env = Env({"intent": "question", "when": {"week_offset": 1}})
    secret = "Zahnarzt-Geheim"
    env.repo.agenda = [
        AgendaItem(
            datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
            datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
            False,
            secret,
            "Praxis",
            None,
            ("card",),
            None,
        )
    ]
    with caplog.at_level(logging.DEBUG):
        env.say("What's planned next week?")
    assert env.replies.last == (
        f"Next week (14–20 Dec):\nMon 14 Dec 10:00–11:00 {secret} · Praxis\n  Bring: card"
    )
    assert env.repo.last_capture().status == "ignored"
    (call,) = env.repo.agenda_calls
    assert call == (
        USER,
        datetime(2026, 12, 13, 23, 0, tzinfo=UTC),
        datetime(2026, 12, 20, 23, 0, tzinfo=UTC),
        15,
    )
    assert secret not in caplog.text and "next week" not in caplog.text


def test_question_with_many_events_says_how_many_more():
    from datetime import UTC, datetime

    from secondbrain.modules.events.query import AgendaItem

    env = Env({"intent": "question"})
    start = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
    env.repo.agenda = [
        AgendaItem(start, None, False, f"E{i}", None, None, (), None) for i in range(16)
    ]
    env.say("anything?")
    assert env.replies.last.splitlines()[-1] == "…and 1 more."
    assert env.replies.last.count("\n") == 16


def test_question_with_open_draft_asks_to_answer_the_card_first():
    env = with_draft({"intent": "question"})
    env.say("What's planned next week?")
    assert env.replies.last == card.REPLY_QUESTION_OPEN_DRAFT
    assert env.repo.agenda_calls == []
    assert env.repo.last_capture().status == "ignored"
    assert len(env.repo.by_status("awaiting_confirmation")) == 1


def test_confirmation_intent_with_draft_is_a_correction():
    env = with_draft({**DENTIST, "intent": "confirmation"})
    env.say("sounds good, thanks")
    assert env.replies.last.startswith("Draft (updated)")


def test_draft_closed_while_the_model_ran():
    env = with_draft(CORRECT_11)
    draft = env.repo.by_status("awaiting_confirmation")[0]

    def close():
        with env.repo.tx() as tx:
            tx.transition(draft.id, "confirmed", ("awaiting_confirmation",), T0)

    env.client.hook = close
    env.say("make it 11")
    assert env.replies.last == card.REPLY_CLOSED
    assert env.repo.caps[draft.id].revision == 0 and env.repo.caps[draft.id].status == "confirmed"


def test_invalid_output_is_permanent_and_the_hook_answers():
    env = Env(ExtractionFailed())
    env.send("hello")
    _, payload = env.repo.jobs.pop(0)
    with pytest.raises(PermanentJobError) as exc:
        env.handler(payload)
    assert exc.value.reason == "invalid_output"
    assert env.repo.runs[0][1].error == "invalid_output" and not env.repo.runs[0][1].valid_output
    env.handler.on_final_failure(JobRecord(uuid.uuid4(), "ai_extract", payload, 1))
    assert env.replies.last == card.REPLY_FAILED
    assert env.repo.last_capture().status == "failed"


@pytest.mark.parametrize(
    ("error", "code"), [(OllamaTimeout("x"), "timeout"), (OllamaUnavailable("x"), "unavailable")]
)
def test_ollama_trouble_retries_and_recovers(error, code):
    env = Env(error, DENTIST)
    env.send("Dentist next Tuesday 10:00")
    _, payload = env.repo.jobs.pop(0)
    with pytest.raises(JobError) as exc:
        env.handler(payload)
    assert not isinstance(exc.value, PermanentJobError) and exc.value.reason == code
    assert env.replies.sent == []  # no "Sorry" before the last attempt
    assert env.repo.last_capture().status == "extracting"
    env.handler(payload)  # the retry
    assert env.replies.last.startswith("Draft: Dentist")


def test_hook_after_last_attempt_and_not_twice():
    env = Env(OllamaTimeout("x"))
    env.send("hello")
    _, payload = env.repo.jobs.pop(0)
    with pytest.raises(JobError):
        env.handler(payload)
    job = JobRecord(uuid.uuid4(), "ai_extract", payload, 5)
    env.handler.on_final_failure(job)
    env.handler.on_final_failure(job)
    assert [t for _, t in env.replies.sent] == [card.REPLY_FAILED]


def test_failure_leaves_the_open_draft_alone():
    env = with_draft(ExtractionFailed())
    env.send("garbage")
    _, payload = env.repo.jobs[0]
    with pytest.raises(PermanentJobError):
        env.run()
    env.handler.on_final_failure(JobRecord(uuid.uuid4(), "ai_extract", payload, 1))
    assert len(env.repo.by_status("awaiting_confirmation")) == 1
    assert env.send("yes").startswith(card.REPLY_SAVED)


def test_finished_job_run_again_does_nothing():
    env = Env(DENTIST)
    env.send("Dentist next Tuesday 10:00")
    _, payload = env.repo.jobs[0]
    env.run()
    sent, calls = len(env.replies.sent), len(env.client.calls)
    env.handler(payload)
    assert (len(env.replies.sent), len(env.client.calls)) == (sent, calls)


def test_bad_payload_is_permanent():
    env = Env()
    with pytest.raises(PermanentJobError):
        env.handler({})
    with pytest.raises(PermanentJobError):
        env.handler({"capture_id": str(uuid.uuid4())})


def test_no_message_text_in_logs_jobs_or_executions(caplog):
    secret = "SENTINEL-MESSAGE-TEXT"
    caplog.set_level(logging.DEBUG)
    env = Env({**DENTIST, "title": "Dentist"}, CORRECT_11, ExtractionFailed())
    env.send(f"Dentist {secret}")
    for _, payload in env.repo.jobs:
        assert secret not in repr(payload)
    env.run()
    env.say(f"correction {secret}")
    env.send(f"junk {secret}")
    with pytest.raises(PermanentJobError):
        env.run()
    assert secret not in caplog.text
    assert secret not in repr(env.repo.runs)


def test_stuck_earlier_capture_is_failed_and_the_later_one_proceeds(caplog):
    env = Env(DENTIST)
    env.send("first")
    first = env.repo.last_capture().id
    env.repo.live.discard(first)  # its job is gone
    env.send("Dentist next Tuesday 10:00, bring X-ray")
    _, p2 = env.repo.jobs[1]
    with caplog.at_level(logging.WARNING):
        env.handler(p2)
    assert env.repo.status(first) == "failed"
    assert f"capture {first}: stuck, marked failed" in caplog.text
    assert env.replies.last.startswith("Draft: Dentist")
    assert len(env.replies.sent) == 1  # nothing was said about the stuck one


def test_earlier_capture_with_a_live_job_makes_the_later_one_wait():
    env = Env(DENTIST)
    env.send("first")
    env.send("second")
    _, p2 = env.repo.jobs[1]
    with pytest.raises(JobContinue) as waiting:
        env.handler(p2)
    assert waiting.value.after == timedelta(seconds=5)
    assert not env.repo.by_status("failed") and not env.replies.sent


def test_fast_path_works_again_after_a_stuck_capture():
    env = with_draft()
    env.send("make it 11")
    env.repo.live.clear()  # the correction's job is gone
    assert env.send("yes").startswith(card.REPLY_SAVED)
    assert len(env.repo.by_status("failed")) == 1
    assert len(env.repo.by_status("confirmed")) == 1
    assert env.repo.by_status("failed")[0].id not in env.repo.live


# ---- T-018: answers to the draft's question update the draft ----------------------------------

TUE_TIME = {"weekday": "tue", "week_offset": 0, "time": "10:00"}


def needs_draft(*extra):
    env = Env(NO_DATE, *extra)
    env.send("Meeting with Anna")
    env.run()
    assert env.repo.last_capture().needs == "no_date"
    return env


@pytest.mark.parametrize("intent", ["other", "question", "confirmation", "correction"])
def test_needs_draft_answer_updates_with_the_original_title(intent):
    env = needs_draft({"intent": intent, "when": {"weekday": "tue", "time": "10:00"}})
    env.say("Tue 10:00")
    assert env.replies.last.startswith("Draft (updated): Meeting with Anna\nWhen: Tue 15 Dec")
    assert env.repo.by_status("awaiting_confirmation")[0].needs is None


def test_needs_draft_different_new_event_replaces():
    other = {"intent": "new_event", "title": "Haircut", "when": {"day_offset": 1, "time": "14:00"}}
    env = needs_draft(other, other)
    env.say("Haircut tomorrow 14:00")
    assert env.replies.last.startswith("Draft: Haircut")
    assert len(env.repo.by_status("superseded")) == 1


@pytest.mark.parametrize("title", ["Meeting with Anna", "Meeting"])
def test_needs_draft_same_or_contained_title_updates(title):
    env = needs_draft({"intent": "new_event", "title": title, "when": TUE_TIME})
    env.say("Meeting Tue 10:00")
    assert env.replies.last.startswith("Draft (updated): ")
    assert not env.repo.by_status("superseded")


def test_needs_draft_answer_without_when_asks_again():
    env = needs_draft({"intent": "other"})
    env.say("thanks!")
    assert card.QUESTION_WHEN in env.replies.last
    draft = env.repo.by_status("awaiting_confirmation")[0]
    assert draft.revision == 1 and len(draft.correction_message_ids) == 1
    assert draft.extraction["title"] == "Meeting with Anna"


def test_no_needs_other_with_changed_time_updates():
    env = with_draft({"intent": "other", "when": {**TUE_TIME, "time": "11:00"}})
    env.say("Remember it is at 11")
    assert env.replies.last.startswith("Draft (updated): Dentist\nWhen: Tue 15 Dec, 11:00")


def test_no_needs_other_without_when_is_noted():
    env = with_draft({"intent": "other"})
    env.say("thanks")
    assert env.replies.last == card.REPLY_NOTED
    assert env.repo.by_status("awaiting_confirmation")[0].revision == 0


@pytest.mark.parametrize(
    ("intent", "reply"),
    [("other", card.REPLY_NOTED), ("question", card.REPLY_QUESTION_OPEN_DRAFT)],
)
def test_no_needs_same_when_as_the_draft_is_not_an_update(intent, reply):
    env = with_draft({"intent": intent, "when": TUE_TIME})
    env.say("thanks")
    assert env.replies.last == reply
    assert env.repo.by_status("awaiting_confirmation")[0].revision == 0


def test_time_only_answer_keeps_the_date():
    env = with_draft({"intent": "correction", "when": {"time": "11:30"}})
    env.say("11:30")
    assert env.replies.last.startswith("Draft (updated): Dentist\nWhen: Tue 15 Dec, 11:30")
    assert "Praxis Weber" in env.replies.last


# ---- T-021: Python reads a length from the reply --------------------------------------------


def stored_duration(env):
    return env.repo.by_status("awaiting_confirmation")[0].extraction.get("duration_min")


@pytest.mark.parametrize("intent", ["correction", "other", "confirmation"])
def test_reply_length_updates_the_draft(intent):
    env = with_draft({"intent": intent})  # the model leaves duration_min empty
    env.say("duration 2 hours")
    assert env.replies.last.startswith("Draft (updated): Dentist\nWhen: Tue 15 Dec, 10:00–12:00")
    assert stored_duration(env) == 120
    assert env.repo.by_status("awaiting_confirmation")[0].revision == 1


def test_reply_length_beats_the_model_value():
    env = with_draft({"intent": "correction", "duration_min": 90})
    env.say("2 hours")
    assert stored_duration(env) == 120
    assert "10:00–12:00" in env.replies.last


def test_reply_length_in_german_and_ukrainian():
    env = with_draft({"intent": "other"}, {"intent": "other"})
    env.say("Dauer 90 Minuten")
    assert "10:00–11:30" in env.replies.last
    env.say("тривалість 3 години")
    assert "10:00–13:00" in env.replies.last
    assert stored_duration(env) == 180


def test_new_event_with_a_length_is_left_alone():
    other = {"intent": "new_event", "title": "Haircut", "when": {"day_offset": 1, "time": "14:00"}}
    env = with_draft(other, other)
    env.say("Haircut tomorrow 14:00 for 3 hours")
    assert env.replies.last.startswith("Draft: Haircut")
    assert stored_duration(env) is None


def test_no_open_draft_never_calls_the_parser(monkeypatch):
    import secondbrain.modules.capture.handler as handler_module

    calls = []
    monkeypatch.setattr(handler_module, "find_duration", lambda t: calls.append(t))
    env = Env(DENTIST)
    env.say("Dentist next Tuesday 10:00 for 2 hours")
    assert calls == []
    assert stored_duration(env) is None


def test_needs_draft_reply_with_a_length_carries_it():
    env = needs_draft({"intent": "other", "when": TUE_TIME})
    env.say("Tue 10:00, 2 hours")
    assert env.replies.last.startswith("Draft (updated): Meeting with Anna")
    assert "10:00–12:00" in env.replies.last
    assert stored_duration(env) == 120


def test_reply_without_a_length_keeps_the_model_value():
    env = with_draft({"intent": "correction", "duration_min": 45})
    env.say("make it shorter")
    assert stored_duration(env) == 45


def test_unchanged_length_is_only_noted():
    env = Env({**DENTIST, "duration_min": 60}, {"intent": "other"})
    env.send("Dentist next Tuesday 10:00, bring X-ray, 1 hour")
    env.run()
    env.say("1 hour")
    assert env.replies.last == card.REPLY_NOTED
    assert env.repo.by_status("awaiting_confirmation")[0].revision == 0


def test_offset_in_the_reply_is_not_a_length():
    env = with_draft({"intent": "other"})
    env.say("remind me in 2 hours")
    assert env.replies.last == card.REPLY_NOTED
    assert stored_duration(env) is None


def test_duration_log_line_has_no_message_text(caplog):
    caplog.set_level(logging.DEBUG)
    env = with_draft({"intent": "correction"})
    env.say("SENTINEL-TEXT 2 hours")
    assert "duration from reply" in caplog.text
    assert "SENTINEL-TEXT" not in caplog.text
    record = next(r for r in caplog.records if "duration from reply" in r.getMessage())
    assert record.getMessage() == f"capture {env.repo.last_capture().id}: duration from reply"
