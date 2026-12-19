"""Words, card, state, prompt, stats, CLI, adapter routing and job priority (no DB)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from capture_fakes import T0, FakeRepo
from simplex_fakes import (
    Clock,
    FakeStore,
    FakeTransport,
    default_responder,
    new_items,
    rcv_item,
    text_msg,
)

from secondbrain import cli
from secondbrain.modules.ai import prompt
from secondbrain.modules.ai.schema import Extraction, Intent
from secondbrain.modules.ai.when import resolve
from secondbrain.modules.capture import card, state, stats
from secondbrain.modules.capture.intake import CaptureIntake
from secondbrain.modules.capture.words import NO_WORDS, YES_WORDS, classify_reply
from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.service import SimplexService
from secondbrain.modules.jobs.store import KIND_PRIORITY, kind_priority

# ---- words ---------------------------------------------------------------------------------


@pytest.mark.parametrize("word", YES_WORDS)
def test_every_yes_word(word):
    assert classify_reply(word) == "yes"
    assert classify_reply(f"  {word.upper()}!. ") == "yes"


@pytest.mark.parametrize("word", NO_WORDS)
def test_every_no_word(word):
    assert classify_reply(word) == "no"
    assert classify_reply(f"{word}!") == "no"


@pytest.mark.parametrize(
    "text", ["Yes, but at 5", "yes yes", "no, make it 5pm", "", "   ", "!", None, "okay then", "n0"]
)
def test_not_a_bare_word(text):
    assert classify_reply(text) is None


def test_emoji_variation_selector():
    assert classify_reply("👍️") == "yes" and classify_reply("❌️") == "no"


def test_word_lists_do_not_overlap():
    assert not set(YES_WORDS) & set(NO_WORDS)


# ---- card ----------------------------------------------------------------------------------


def ex(**kw):
    return Extraction.model_validate({"intent": "new_event", **kw})


def when_of(**parts):
    return resolve(ex(when=parts).when, T0)


def test_card_minimal_has_only_title_when_footer():
    e = ex(title="Call Anna", when={"day_offset": 1, "time": "08:00"})
    text = card.render_card(e, when_of(day_offset=1, time="08:00"), None)
    assert text == f"Draft: Call Anna\nWhen: Fri 11 Dec, 08:00–09:00\n{card.FOOTER}"


def test_card_uncertain_marks_and_updated_header():
    e = ex(
        title="Dentist",
        location="Praxis",
        prep_items=["X-ray", "card"],
        uncertain_fields=["when", "location", "prep_items", "title", "nonsense"],
    )
    text = card.render_card(e, when_of(weekday="tue", time="10:00"), None, updated=True)
    assert text.splitlines() == [
        "Draft (updated): Dentist (?)",
        "When: Tue 15 Dec, 10:00–11:00 (?)",
        "Where: Praxis (?)",
        "Bring: X-ray, card (?)",
        card.FOOTER,
    ]


def test_card_needs_replaces_the_when_line():
    text = card.render_card(ex(title="Anna", uncertain_fields=["when"]), None, "no_date")
    assert text.splitlines() == ["Draft: Anna", card.QUESTION_WHEN, card.FOOTER]


def test_card_supersede_line_and_untitled():
    text = card.render_card(
        ex(), None, "no_date", superseded_title="Old\nname", was_superseded=True
    )
    assert text.splitlines()[0] == "Draft: (untitled)"
    assert text.endswith("The open draft 'Old name' was dropped.")
    assert card.render_card(ex(), None, "x", was_superseded=True).endswith(
        "The open draft was dropped."
    )


def test_card_multi_line_values_become_one_line():
    e = ex(title="A\nB", location="C\r\nD", prep_items=["E\nF", " "])
    lines = card.render_card(e, None, "no_date").splitlines()
    assert lines[0] == "Draft: A B" and "Where: C D" in lines and "Bring: E F" in lines


def test_card_overnight_range_and_dst_day():
    text = card.format_when(when_of(day=15, month=12, time="23:00", end_time="00:30"))
    assert text == "Tue 15 Dec, 23:00 – Wed 16 Dec, 00:30"
    # 2027-03-28 is the spring-forward day: a normal time on it formats as written
    t = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)
    resolved = resolve(ex(when={"day": 28, "month": 3, "time": "10:00"}).when, t)
    assert card.format_when(resolved) == "Sun 28 Mar, 10:00–11:00"


def test_card_never_shows_the_message_text():
    e = ex(title="T", when_text="SENTINEL-WHEN-TEXT", document_role="SENTINEL-ROLE")
    text = card.render_card(e, None, "no_date")
    assert "SENTINEL" not in text


# ---- state ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("intent", "has_draft", "action"),
    [
        (Intent.new_event, False, state.Action.CREATE),
        (Intent.new_event, True, state.Action.REPLACE),
        (Intent.correction, True, state.Action.UPDATE),
        (Intent.confirmation, True, state.Action.UPDATE),
        (Intent.correction, False, state.Action.NO_DRAFT),
        (Intent.confirmation, False, state.Action.NO_DRAFT),
        (Intent.question, True, state.Action.QUESTION),
        (Intent.question, False, state.Action.QUESTION),
        (Intent.other, True, state.Action.NOTED),
        (Intent.other, False, state.Action.NOTED),
    ],
)
def test_decide(intent, has_draft, action):
    assert state.decide(intent, has_draft) is action


def test_word_outcome():
    assert state.word_outcome("yes", None) == state.WordOutcome("confirmed", card.REPLY_SAVED)
    assert state.word_outcome("no", None) == state.WordOutcome("rejected", card.REPLY_DROPPED)
    assert state.word_outcome("yes", "no_date") == state.WordOutcome(None, card.QUESTION_WHEN)
    assert state.word_outcome("no", "no_date").status == "rejected"


# ---- prompt --------------------------------------------------------------------------------


def test_every_few_shot_is_valid_schema():
    for _, expected in prompt.EXAMPLES + prompt.CORRECTION_EXAMPLES:
        Extraction.model_validate(expected)


def test_prompt_covers_next_weekday_and_reminders():
    assert "next Tuesday" in prompt.SYSTEM_PROMPT and "nächsten" in prompt.SYSTEM_PROMPT
    assert "is other" in prompt.SYSTEM_PROMPT
    next_shots = [e for t, e in prompt.EXAMPLES if "next Friday" in t]
    assert next_shots[0]["when"]["week_offset"] == 0
    assert any(e["intent"] == "other" and "Remember" in t for t, e in prompt.EXAMPLES)


def test_plain_messages_have_no_correction_text():
    msgs = prompt.build_messages("hello", T0)
    assert msgs[-1] == {"role": "user", "content": "hello"}
    assert "A draft exists" not in msgs[0]["content"]


def test_correction_messages_shape():
    msgs = prompt.build_correction_messages("orig", ["c1", "c2"], T0)
    assert "A draft exists" in msgs[0]["content"]
    assert msgs[-1]["content"] == "Original: orig\nCorrection: c1\nCorrection: c2"
    plain = prompt.build_messages("x", T0)
    assert len(msgs) == len(plain) + 2 * (
        len(prompt.CORRECTION_EXAMPLES) - len(prompt.QUESTION_EXAMPLES)
    )  # the question shots are for text mode only
    assert all(q not in [m["content"] for m in msgs] for q, _ in prompt.QUESTION_EXAMPLES)


def test_question_shots_are_valid_and_in_text_mode():
    texts = [m["content"] for m in prompt.build_messages("x", T0)]
    for user, expected in prompt.QUESTION_EXAMPLES:
        ext = Extraction.model_validate(expected)
        assert ext.intent.value == "question" and user in texts


# ---- priority ------------------------------------------------------------------------------


def test_kind_priority_order():
    assert KIND_PRIORITY == {
        "send_reminder": 0,
        "ai_extract": 1,
        "calendar_push": 2,
        "ingest_file": 3,
        "extract_text": 4,
    }
    assert (
        kind_priority("send_reminder")
        < kind_priority("ai_extract")
        < kind_priority("calendar_push")
        < kind_priority("ingest_file")
        < kind_priority("extract_text")
        < kind_priority("unknown")
    )


# ---- stats and CLI -------------------------------------------------------------------------


def rows():
    S = stats.StatRow
    return [
        S("confirmed", 0, 20.0),
        S("confirmed", 0, 30.0),
        S("confirmed", 2, 40.0),
        S("rejected", 0, 25.0),
        S("failed", 0, None),
        S("awaiting_confirmation", 0, 22.0),
        S("ignored", 0, 22.0),
        S("ignored", 0, 22.0),
    ]


def test_stats_counts_and_median():
    s = stats.compute(rows())
    assert (s.total, s.ignored, s.first_try, s.corrected) == (6, 2, 2, 1)
    assert (s.rejected, s.failed, s.other) == (1, 1, 1)
    assert s.median_seconds == 25.0  # failed captures are not part of "time to card"
    failed_slow = [*rows(), stats.StatRow("failed", 0, 500.0)]
    assert stats.compute(failed_slow).median_seconds == 25.0
    out = stats.render(s)
    assert "first-try correct: 2 of 6" in out and "median seconds, message to card: 25" in out


def test_stats_empty():
    s = stats.compute([])
    assert s.total == 0 and s.median_seconds is None
    assert s.files == 0 and s.max_prompt_tokens is None
    out = stats.render(s)
    assert "n/a" in out and "file captures: 0" in out and "max prompt tokens: n/a" in out


def test_stats_file_captures_and_max_prompt_tokens():
    S = stats.StatRow
    data = [
        S("confirmed", 0, 20.0, True, 1800),
        S("awaiting_confirmation", 0, 30.0, True, 2300),
        S("ignored", 0, 30.0, True, 1900),  # ignored: not counted as a file capture
        S("confirmed", 0, 20.0, False, 1400),
        S("failed", 0, None, True, None),
    ]
    s = stats.compute(data)
    assert s.files == 3
    assert s.max_prompt_tokens == 2300
    out = stats.render(s)
    assert "file captures: 3" in out and "max prompt tokens: 2300" in out


def test_since_is_berlin_midnight():
    assert stats.since_utc("2026-12-01").isoformat() == "2026-11-30T23:00:00+00:00"
    assert stats.since_utc("2026-07-01").isoformat() == "2026-06-30T22:00:00+00:00"
    with pytest.raises(ValueError):
        stats.since_utc("01.12.2026")


def test_cli_capture_stats(capsys):
    seen = []

    def source(since):
        seen.append(since)
        return rows()

    assert cli.main(["capture-stats", "--since", "2026-12-01"], stats_rows=source) == 0
    out = capsys.readouterr().out
    assert seen[0].isoformat() == "2026-11-30T23:00:00+00:00"
    assert "first-try correct: 2 of 6" in out
    assert cli.main(["capture-stats"], stats_rows=source) == 0 and seen[1] is None


def test_cli_capture_stats_bad_date(capsys):
    assert cli.main(["capture-stats", "--since", "yesterday"], stats_rows=lambda s: []) == 2
    assert "--since" in capsys.readouterr().err


# ---- adapter routing -----------------------------------------------------------------------


def make_service(capture):
    transport = FakeTransport(default_responder())
    store = FakeStore(owner_contact="1")
    svc = SimplexService(Client(transport), store, Clock(T0), capture=capture)
    svc.start()
    return svc, transport, store


def sent(transport):
    return [
        json.loads(c.split(" json ", 1)[1])[0]["msgContent"]["text"]
        for c in transport.cmds("/_send")
    ]


def feed(svc, raw):
    svc.handle(protocol.decode_frame(raw))


def test_text_goes_to_capture_and_commands_do_not():
    repo = FakeRepo()
    svc, transport, store = make_service(CaptureIntake(repo, lambda: T0))
    feed(svc, new_items(rcv_item(1, 10, text_msg("Dentist Tuesday"))))
    feed(svc, new_items(rcv_item(1, 11, text_msg("/ping"))))
    assert sent(transport) == [card.REPLY_READING, "pong"]
    assert len(repo.jobs) == 1 and len(repo.messages) == 1
    assert [r[1] for r in store.in_rows] == ["11"]  # the command used the old path
    assert [r[1] for r in store.out_rows] == [card.REPLY_READING, "pong"]


def test_redelivered_text_gets_no_second_reply():
    repo = FakeRepo()
    svc, transport, _ = make_service(CaptureIntake(repo, lambda: T0))
    raw = new_items(rcv_item(1, 10, text_msg("hello")))
    feed(svc, raw)
    feed(svc, raw)
    assert len(sent(transport)) == 1 and len(repo.jobs) == 1


def test_non_text_keeps_its_reply():
    repo = FakeRepo()
    svc, transport, _ = make_service(CaptureIntake(repo, lambda: T0))
    feed(svc, new_items(rcv_item(1, 10, {"type": "voice", "text": ""})))
    assert sent(transport) == ["This file type isn't supported yet."] and not repo.jobs


def test_unknown_contact_text_never_reaches_capture():
    repo = FakeRepo()
    svc, _, _ = make_service(CaptureIntake(repo, lambda: T0))
    feed(svc, new_items(rcv_item(2, 10, text_msg("hello"))))
    assert not repo.messages  # unknown contact: nothing stored
