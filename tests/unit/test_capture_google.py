"""Capture handler with a Google reader: agenda merge, clash line, call order, failure, logs."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

import pytest
from capture_fakes import DENTIST, T0, FakeClient, FakeRepo, Replies

from secondbrain.modules.capture import card
from secondbrain.modules.capture.handler import ExtractHandler
from secondbrain.modules.capture.intake import CaptureIntake
from secondbrain.modules.events.query import AgendaItem, ClashItem
from secondbrain.modules.google import errors
from secondbrain.modules.google.calendar import GoogleEvent, ListResult
from secondbrain.modules.google.handler import AUTH_MESSAGE

USER = uuid.uuid4()
CAL = "owner@example.org"
QUESTION = {"intent": "question", "when": {"week_offset": 1}}
CORRECT_11 = {**DENTIST, "intent": "correction", "when": {"weekday": "tue", "time": "11:00"}}


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def goog(id="g1", title="Theirs", start=None, end=None, **kw) -> GoogleEvent:
    base = {
        "id": id,
        "title": title,
        "location": None,
        "starts_at": start or at(15, 9, 30),
        "ends_at": end or at(15, 10, 30),
        "all_day": False,
        "busy": True,
    }
    return GoogleEvent(**{**base, **kw})


class FakeReader:
    """Records calls, and whether a DB transaction was open at that moment."""

    def __init__(self, repo: FakeRepo, result=None, error: Exception | None = None) -> None:
        self.repo = repo
        self.result = result if result is not None else ListResult([], False)
        self.error = error
        self.calls: list[tuple] = []
        self.inside_tx: list[bool] = []

    def list_events(self, calendar_id, start_utc, end_utc):
        self.calls.append((calendar_id, start_utc, end_utc))
        self.inside_tx.append(self.repo.trace.count("tx_open") != self.repo.trace.count("tx_close"))
        self.repo.trace.append("google_read")
        if self.error is not None:
            raise self.error
        return self.result


class Env:
    def __init__(self, *answers, result=None, error=None, reader=True):
        self.repo = FakeRepo()
        self.client = FakeClient(*answers)
        self.replies = Replies()
        self.now = T0
        self.reader = FakeReader(self.repo, result, error) if reader else None
        self.intake = CaptureIntake(self.repo, lambda: self.now)
        self.handler = ExtractHandler(
            self.repo,
            self.client,
            "m",
            self.replies,
            "Europe/Berlin",
            lambda: self.now,
            google_reader=self.reader,
            google_calendar_id=CAL,
        )
        self.n = 0

    def say(self, text):
        self.n += 1
        self.intake.on_text(USER, f"ext-{self.n}", text, self.now)
        while self.repo.jobs:
            _, payload = self.repo.jobs.pop(0)
            self.handler(payload)
        return self.replies.last


def own_event(title="Dentist", **kw) -> AgendaItem:
    base = {
        "starts_at": at(14, 9),
        "ends_at": at(14, 10),
        "all_day": False,
        "title": title,
        "location": None,
        "organisation": None,
        "prep_items": (),
        "file_name": None,
    }
    return AgendaItem(**{**base, **kw})


# ---- question ----------------------------------------------------------------------------------


def test_question_merges_google_events_and_reads_the_calendar_once():
    env = Env(QUESTION, result=ListResult([goog("g1", "Phone event", at(16, 8), at(16, 9))], False))
    env.repo.agenda = [own_event("Mine")]
    reply = env.say("What's planned next week?")
    assert reply.splitlines() == [
        "Next week (14–20 Dec):",
        "Mon 14 Dec 10:00–11:00 Mine",
        "Wed 16 Dec 09:00–10:00 Phone event (Google)",
    ]
    ((cal, start, end),) = env.reader.calls
    assert cal == CAL
    assert (start, end) == (at(13, 23), at(20, 23))


def test_question_google_call_is_outside_every_transaction():
    env = Env(QUESTION)
    env.say("What's planned next week?")
    assert env.reader.inside_tx == [False]
    trace = env.repo.trace
    read = trace.index("google_read")
    assert trace[read - 1] == "tx_close" and trace[read + 1] == "tx_open"


def test_question_drops_our_own_pushed_copy_and_lists_it_once():
    # Our event has no stored google_event_id yet; Google holds it under the event id's hex.
    env = Env(
        QUESTION, result=ListResult([goog("a" * 32, "Mine copy", at(14, 9), at(14, 10))], False)
    )
    env.repo.agenda = [own_event("Mine")]
    env.repo.own_ids = {"a" * 32}
    assert env.say("What's planned next week?").count("Mine") == 1


def test_question_google_failure_keeps_own_events_and_adds_the_note():
    env = Env(QUESTION, error=errors.GoogleTemporary("network"))
    env.repo.agenda = [own_event("Mine")]
    reply = env.say("What's planned next week?")
    assert reply.splitlines() == [
        "Next week (14–20 Dec):",
        "Mon 14 Dec 10:00–11:00 Mine",
        "(Google Calendar not reachable — showing saved events only.)",
    ]
    assert env.repo.last_capture().status == "ignored"


@pytest.mark.parametrize(
    "error", [errors.AuthExpired("forbidden"), RuntimeError("boom"), OSError()]
)
def test_question_any_reader_error_is_not_fatal_and_sends_no_auth_notice(error):
    env = Env(QUESTION, error=error)
    reply = env.say("What's planned next week?")
    assert reply == (
        "Nothing planned next week (14–20 Dec).\n"
        "(Google Calendar not reachable — showing saved events only.)"
    )
    assert all(text != AUTH_MESSAGE for _, text in env.replies.sent)


def test_question_truncated_page_says_and_more():
    env = Env(QUESTION, result=ListResult([goog("g1", "X", at(16, 8), at(16, 9))], True))
    assert env.say("What's planned next week?").splitlines()[-1] == "…and more."


def test_question_with_open_draft_makes_no_google_call():
    env = Env(DENTIST, {"intent": "question"})
    env.say("Dentist next Tuesday 10:00")
    env.reader.calls.clear()  # the card itself read its window
    reply = env.say("What's planned next week?")
    assert reply == card.REPLY_QUESTION_OPEN_DRAFT
    assert env.reader.calls == []


def test_question_without_reader_is_the_plain_text():
    env = Env(QUESTION, reader=False)
    env.repo.agenda = [own_event("Mine")]
    assert (
        env.say("What's planned next week?")
        == "Next week (14–20 Dec):\nMon 14 Dec 10:00–11:00 Mine"
    )


# ---- card and clash ----------------------------------------------------------------------------

WHEN = "When: Tue 15 Dec, 10:00–11:00"


def test_card_without_overlap_has_no_clash_line_and_reads_the_window():
    env = Env(DENTIST)
    reply = env.say("Dentist next Tuesday 10:00")
    assert "Clash" not in reply
    ((_, start, end),) = env.reader.calls
    assert (start, end) == (at(15, 9), at(15, 10))
    assert env.reader.inside_tx == [False]


def test_card_shows_a_google_clash_right_after_the_when_line():
    env = Env(DENTIST, result=ListResult([goog("g1", "Team call")], False))
    lines = env.say("Dentist next Tuesday 10:00").splitlines()
    i = lines.index(WHEN)
    assert lines[i + 1] == "Clash: Tue 15 Dec 10:30–11:30 Team call"
    assert lines[-1] == card.FOOTER


def test_card_shows_own_and_google_clashes_deduped_with_plus_more():
    mine = ClashItem(at(15, 9), at(15, 9, 40), "Own one", frozenset({"own-hex", "gid-1"}))
    result = ListResult(
        [
            goog("gid-1", "Own one in Google", at(15, 9), at(15, 9, 40)),  # the copy: not twice
            goog("g2", "Second", at(15, 9, 40), at(15, 9, 50)),
            goog("g3", "Third", at(15, 9, 45), at(15, 9, 55)),
        ],
        False,
    )
    env = Env(DENTIST, result=result)
    env.repo.overlaps = [mine]
    clash = [x for x in env.say("Dentist next Tuesday 10:00").splitlines() if x.startswith("Clash")]
    assert clash == [
        "Clash: Tue 15 Dec 10:00–10:40 Own one; Tue 15 Dec 10:40–10:50 Second (+1 more)"
    ]


def test_card_clash_ignores_free_all_day_and_touching_events():
    result = ListResult(
        [
            goog("a", "Free", busy=False),
            goog("b", "Holiday", at(14, 23), at(15, 23), all_day=True),
            goog("c", "Touching", at(15, 10), at(15, 11)),
        ],
        False,
    )
    assert "Clash" not in Env(DENTIST, result=result).say("Dentist next Tuesday 10:00")


def test_card_google_failure_still_shows_own_clashes_and_no_note():
    env = Env(DENTIST, error=errors.GoogleTemporary("network"))
    env.repo.overlaps = [ClashItem(at(15, 9), at(15, 10), "Own one")]
    reply = env.say("Dentist next Tuesday 10:00")
    assert "Clash: Tue 15 Dec 10:00–11:00 Own one" in reply
    assert "Google" not in reply and "reachable" not in reply
    assert env.repo.by_status("awaiting_confirmation")  # the draft is saved


def test_card_without_an_own_end_uses_sixty_minutes():
    answer = {**DENTIST, "when": {"weekday": "tue", "week_offset": 0, "time": "10:00"}}
    env = Env(answer)
    env.say("Dentist next Tuesday 10:00")
    assert env.reader.calls[0][2] - env.reader.calls[0][1] == at(15, 10) - at(15, 9)


def test_all_day_when_needed_and_past_drafts_make_no_google_call():
    for answer, text in [
        ({**DENTIST, "when": {"weekday": "tue"}}, "Dentist Tuesday"),  # all day
        ({"intent": "new_event", "title": "Meeting"}, "Meeting"),  # needs a time
        ({**DENTIST, "when": {"day_offset": 0, "time": "08:00"}}, "Dentist today 8:00"),  # past
    ]:
        env = Env(answer, result=ListResult([goog("g1", "Anything", at(1, 0), at(30, 0))], False))
        reply = env.say(text)
        assert env.reader.calls == [] and "Clash" not in reply


def test_updated_card_recomputes_the_clash_line_for_the_new_window():
    env = Env(DENTIST, CORRECT_11)
    env.reader.result = ListResult([goog("g1", "Team call", at(15, 10), at(15, 10, 30))], False)
    first = env.say("Dentist next Tuesday 10:00")
    assert "Clash" not in first  # 10:00–11:00 local = 09:00–10:00 UTC; the call starts at 10:00 UTC
    second = env.say("make it 11:00")
    assert second.startswith("Draft (updated)")
    assert "Clash: Tue 15 Dec 11:00–11:30 Team call" in second
    assert env.reader.calls[-1][1:] == (at(15, 10), at(15, 11))


def test_clash_never_changes_the_saved_draft():
    plain = Env(DENTIST, reader=False)
    plain.say("Dentist next Tuesday 10:00")
    clashing = Env(
        DENTIST, result=ListResult([goog("g1", "Team call", at(15, 9), at(15, 10))], False)
    )
    clashing.say("Dentist next Tuesday 10:00")
    assert list(plain.repo.starts.values()) == list(clashing.repo.starts.values())


def test_card_without_reader_never_has_a_clash_line():
    env = Env(DENTIST, reader=False)
    env.repo.overlaps = [ClashItem(at(15, 9), at(15, 10), "Own one")]
    assert "Clash" not in env.say("Dentist next Tuesday 10:00")
    assert env.repo.overlap_calls == []


# ---- logs --------------------------------------------------------------------------------------


def test_logs_hold_counts_and_words_but_no_titles_or_calendar_id(caplog):
    secret = "Geheimer-Termin"
    env = Env(
        QUESTION, DENTIST, result=ListResult([goog("g1", secret, at(16, 8), at(16, 9))], True)
    )
    with caplog.at_level(logging.DEBUG):
        env.say("What's planned next week?")
        env.say("Dentist next Tuesday 10:00")
    assert "google read: items=1 truncated=True" in caplog.text
    assert secret not in caplog.text and CAL not in caplog.text


def test_failure_log_holds_a_word_or_class_name_only(caplog):
    secret = "Geheimer-Termin"
    with caplog.at_level(logging.DEBUG):
        Env(QUESTION, error=errors.GoogleTemporary("network")).say(secret)
        Env(QUESTION, error=RuntimeError(secret + CAL)).say(secret)
    assert "google read: failed (network)" in caplog.text
    assert "google read: failed (RuntimeError)" in caplog.text
    assert secret not in caplog.text and CAL not in caplog.text
