"""Files through the capture flow (T-020): waits, document mode, silent outcomes, corrections."""

from __future__ import annotations

import logging
import math
import uuid
from datetime import timedelta

import pytest
from capture_fakes import DENTIST, T0, FakeClient, FakeRepo, Replies

from secondbrain.modules.ai import prompt
from secondbrain.modules.ai.schema import Extraction
from secondbrain.modules.ai.when import ResolvedWhen, resolve
from secondbrain.modules.capture import card, doctext
from secondbrain.modules.capture.handler import FILE_WAIT_AFTER, ExtractHandler
from secondbrain.modules.capture.intake import CaptureIntake
from secondbrain.modules.jobs.registry import JobContinue

USER = uuid.uuid4()
SECRET = "SENTINEL-LETTER-TEXT"
LETTER = [
    f"Praxis Weber\nIhr Termin: Dienstag, 15.12., 10:15 Uhr {SECRET}",
    "Bitte Karte mitbringen",
]
OTHER = {"intent": "other", "title": "Etikett"}


class Env:
    def __init__(self, *answers, doc_max=3000, num_ctx=None):
        self.repo = FakeRepo()
        self.client = FakeClient(*answers)
        self.replies = Replies()
        self.intake = CaptureIntake(self.repo, lambda: T0)
        self.handler = ExtractHandler(
            self.repo,
            self.client,
            "m",
            self.replies,
            "Europe/Berlin",
            lambda: T0,
            doc_max_chars=doc_max,
            num_ctx=num_ctx,
        )
        self.n = 0

    def file(self, caption=None, **kw):
        self.n += 1
        return self.repo.add_file(USER, f"f-{self.n}", caption, **kw)

    def text(self, text):
        self.n += 1
        return self.intake.on_text(USER, f"t-{self.n}", text, T0)

    def run(self):
        while self.repo.jobs:
            _, payload = self.repo.jobs.pop(0)
            self.handler(payload)


# ---- doctext -------------------------------------------------------------------------------


def test_join_pages_skips_empty_pages():
    assert doctext.join_pages(["a", "", "  ", "b\n"]) == "a\n\nb"


def test_truncate_short_text_is_unchanged():
    assert doctext.truncate("abc", 3) == "abc"


def test_truncate_cuts_at_page_boundary_in_last_tenth():
    text = "x" * 90 + "\n\n" + "y" * 200
    out = doctext.truncate(text, 100)
    assert out == "x" * 90 + doctext.MARKER


def test_truncate_cuts_at_line_boundary_when_no_page_boundary():
    text = "x" * 90 + "\n" + "y" * 200
    assert doctext.truncate(text, 100) == "x" * 90 + doctext.MARKER


def test_truncate_hard_cut_when_no_boundary_in_window():
    text = "x" * 60 + "\n\n" + "y" * 200  # boundary far outside the last 10 %
    out = doctext.truncate(text, 100)
    assert len(out) == 100 and out.endswith(doctext.MARKER)
    assert out.startswith("x" * 60 + "\n\n" + "y")


@pytest.mark.parametrize("limit", [1, 5, 20, 100, 999])
def test_truncate_never_exceeds_limit(limit):
    assert len(doctext.truncate("ab cd\n\nef\n" * 300, limit)) <= limit


def test_long_caption_shrinks_the_limit_with_a_floor():
    assert doctext.effective_limit("c" * 300, 3000) == 3000
    assert doctext.effective_limit("c" * 800, 3000) == 2500
    assert doctext.effective_limit("c" * 9000, 3000) == 1000
    assert doctext.effective_limit("c" * 9000, 500) == 500
    turn = doctext.file_turn("c" * 800, "d" * 5000, 3000)
    assert turn.startswith("Message: " + "c" * 800 + "\nDocument text:\n")  # caption never cut
    assert len(turn.split("Document text:\n")[1]) <= 2500


def test_file_turn_without_caption():
    assert doctext.file_turn(None, "body", 100) == "Message: (none)\nDocument text:\nbody"
    assert doctext.file_turn("  ", "body", 100).startswith("Message: (none)\n")


def test_draft_summary_only_set_fields():
    out = doctext.draft_summary(
        {
            "title": "Vorsorge",
            "when_text": "Di 20.01. 10:15",
            "location": "Beispielstr. 1",
            "organisation": "Praxis",
            "prep_items": ["Karte", " ", "Überweisung"],
            "duration_min": 45,
        }
    )
    assert out.splitlines() == [
        "Title: Vorsorge",
        "When: Di 20.01. 10:15",
        "Where: Beispielstr. 1",
        "Organisation: Praxis",
        "Bring: Karte, Überweisung",
        "Duration: 45 min",
    ]
    assert doctext.draft_summary(
        {"title": "x", "when": {"day": 14, "month": 1, "time": "09:30"}}
    ) == ("Title: x\nWhen: day=14 month=1 time=09:30")
    assert doctext.draft_summary(None) == ""


# ---- prompt --------------------------------------------------------------------------------


def test_doc_example_validates_and_resolves():
    user, expected = prompt.DOC_EXAMPLE
    ext = Extraction.model_validate(expected)
    assert ext.document_role == "Einladung" and len(ext.prep_items) == 2
    assert user.startswith("Message: (none)\nDocument text:\n")
    found = resolve(ext.when, T0, "Europe/Berlin", ext.duration_min)
    assert isinstance(found, ResolvedWhen)
    assert (found.local_start.year, found.local_start.month, found.local_start.day) == (2026, 1, 20)
    assert (found.local_start.hour, found.local_start.minute) == (10, 15)


def test_text_and_correction_prompts_do_not_change():
    plain = prompt.build_messages("hello", T0)
    assert len(plain) == 1 + 2 * (len(prompt.EXAMPLES) + len(prompt.QUESTION_EXAMPLES)) + 1
    assert prompt.DOC_SENTENCE not in plain[0]["content"]
    assert all(prompt.DOC_EXAMPLE[0] != m["content"] for m in plain)
    corr = prompt.build_correction_messages("o", ["c"], T0)
    assert prompt.DOC_SENTENCE not in corr[0]["content"]
    assert len(corr) == 1 + 2 * (len(prompt.EXAMPLES) + len(prompt.CORRECTION_EXAMPLES)) + 1


def test_document_prompt_adds_one_sentence_and_one_example():
    doc = prompt.build_messages("t", T0, document=True)
    plain = prompt.build_messages("t", T0)
    assert doc[0]["content"] == plain[0]["content"] + "\n" + prompt.DOC_SENTENCE
    assert len(doc) == len(plain) - 2 * len(prompt.QUESTION_EXAMPLES) + 2  # no question shots
    assert doc[-3]["content"] == prompt.DOC_EXAMPLE[0]
    assert all(q not in [m["content"] for m in doc] for q, _ in prompt.QUESTION_EXAMPLES)


def _tokens(chars: int, per_token: float) -> int:
    return math.ceil(chars / per_token)


def _prompt_tokens(messages) -> int:
    """Fixed prompt (English/JSON): 2.5 chars/token, 7 tokens per message, 10 % margin."""
    fixed = sum(_tokens(len(m["content"]), 2.5) + 7 for m in messages)
    return math.ceil(fixed * 1.1)


def test_token_budgets_hold_with_the_stated_assumptions():
    num_ctx, reserve = 4096, 400
    settings_default = 3000
    # correction mode: the longest fixed prompt, with a summary-sized user turn (600 chars)
    corr = prompt.build_correction_messages("o" * 600, ["c" * 300], T0)
    assert _prompt_tokens(corr[:-1]) + _tokens(900, 2.0) + reserve < num_ctx
    # document create: Cyrillic worst case (2.0 chars/token), 300 char caption, frame 20 tokens
    doc = prompt.build_messages("x", T0, document=True)
    user = _tokens(300, 2.0) + _tokens(settings_default, 2.0) + 20
    assert _prompt_tokens(doc[:-1]) + user + reserve < num_ctx


# ---- the wait ------------------------------------------------------------------------------


def test_file_waits_while_the_text_is_coming():
    env = Env()
    cap = env.file(wait=True)
    _, payload = env.repo.jobs[0]
    with pytest.raises(JobContinue) as exc:
        env.handler(payload)
    assert exc.value.after == FILE_WAIT_AFTER == timedelta(seconds=15)
    assert env.repo.status(cap) == "received"  # still waiting, nothing started
    assert env.client.calls == [] and env.replies.sent == []


def test_file_goes_on_when_the_wait_is_over_with_text():
    env = Env(DENTIST)
    env.file(wait=True, pages=LETTER)
    _, payload = env.repo.jobs[0]
    with pytest.raises(JobContinue):
        env.handler(payload)
    env.repo.waits.clear()
    env.handler(payload)
    assert env.replies.last.startswith("Draft: Dentist")
    assert "Document text:" in env.client.calls[0][-1]["content"]


def test_file_goes_on_without_text_when_ingest_failed():
    env = Env()
    cap = env.file(wait=False, pages=None)  # no caption, no text
    env.run()
    assert env.repo.status(cap) == "ignored"
    assert env.client.calls == [] and env.replies.sent == []


def test_duplicate_file_with_final_text_goes_on_at_once():
    env = Env(DENTIST)
    env.file(pages=LETTER)
    env.run()
    assert env.replies.last.startswith("Draft: Dentist")


def test_later_capture_waits_behind_a_waiting_file():
    env = Env()
    env.file(wait=True)
    env.text("Dentist next Tuesday 10:00")
    _, second = env.repo.jobs[1]
    with pytest.raises(JobContinue):
        env.handler(second)  # earlier capture still pending
    assert env.client.calls == []


def test_file_capture_does_not_take_the_yes_no_path():
    env = Env()
    env.file(wait=True)
    assert env.text("yes") == card.REPLY_ACK  # blocked while the file is pending


# ---- document mode -------------------------------------------------------------------------


def test_file_with_text_makes_a_card_with_the_file_line():
    env = Env(DENTIST)
    cap = env.file(pages=LETTER, name="brief 2026.pdf")
    env.run()
    assert env.repo.status(cap) == "awaiting_confirmation"
    assert env.replies.last == (
        "Draft: Dentist\nWhen: Tue 15 Dec, 10:00–11:00\nWhere: Praxis Weber\nBring: X-ray\n"
        "File: brief 2026.pdf\nReminders: Mon 18:00, Tue 08:00\n" + card.FOOTER
    )
    messages = env.client.calls[0]
    assert prompt.DOC_SENTENCE in messages[0]["content"]
    assert messages[-1]["content"].startswith("Message: (none)\nDocument text:\nPraxis Weber")


def test_caption_goes_into_the_message_line():
    env = Env(DENTIST)
    env.file("Zahnarzt, 11 Uhr", pages=LETTER)
    env.run()
    assert env.client.calls[0][-1]["content"].startswith("Message: Zahnarzt, 11 Uhr\n")


def test_nameless_file_has_no_file_line():
    env = Env(DENTIST)
    env.file(pages=LETTER, name=None)
    env.run()
    assert "File:" not in env.replies.last and env.replies.last.startswith("Draft:")


def test_long_file_name_is_cut_to_40():
    env = Env(DENTIST)
    env.file(pages=LETTER, name="n" * 100 + ".pdf")
    env.run()
    assert f"File: {'n' * 40}\n" in env.replies.last


def test_document_text_is_truncated_to_the_setting():
    env = Env(DENTIST, doc_max=1000)
    env.file(pages=["z" * 5000])
    env.run()
    body = env.client.calls[0][-1]["content"].split("Document text:\n")[1]
    assert len(body) <= 1000 and body.endswith("[…]")


def test_caption_only_file_is_the_text_flow():
    env = Env(DENTIST)
    env.file("Dentist next Tuesday 10:00, bring X-ray", pages=None)
    env.run()
    plain = Env(DENTIST)
    plain.text("Dentist next Tuesday 10:00, bring X-ray")
    plain.run()
    assert env.client.calls == plain.client.calls
    # the same card, plus the file line before the reminders line
    assert env.replies.last == plain.replies.last.replace(
        "Reminders:", "File: scan.pdf\nReminders:"
    )


def test_photo_with_caption_ja_is_not_an_answer():
    env = Env(DENTIST, OTHER)
    env.text("Dentist next Tuesday 10:00")
    env.run()
    assert env.replies.last.startswith("Draft:")
    env.file("ja", pages=None)
    env.run()
    assert not env.repo.by_status("confirmed")
    assert len(env.client.calls) == 2  # the caption went to the model, not the yes/no path
    assert len(env.repo.by_status("awaiting_confirmation")) == 1


def test_no_caption_no_text_is_ignored_silently():
    env = Env()
    cap = env.file(pages=[])
    env.run()
    assert env.repo.status(cap) == "ignored"
    assert env.client.calls == [] and env.replies.sent == []


@pytest.mark.parametrize(
    "answer", [OTHER, {"intent": "question"}, {"intent": "correction"}, {"intent": "confirmation"}]
)
def test_file_without_event_is_ignored_silently(answer):
    env = Env(answer)
    cap = env.file(pages=["Zutaten: Wasser, Zucker"])
    env.run()
    assert env.repo.status(cap) == "ignored"
    assert env.replies.sent == []


def test_new_event_file_supersedes_an_open_draft():
    env = Env(DENTIST, {**DENTIST, "title": "Impfung"})
    env.text("Dentist next Tuesday 10:00")
    env.run()
    first = env.repo.last_capture().id
    cap = env.file(pages=LETTER)
    env.run()
    assert env.repo.status(first) == "superseded"
    assert env.repo.status(cap) == "awaiting_confirmation"
    assert "The open draft 'Dentist' was dropped." in env.replies.last
    # the file read alone: no draft context in the prompt
    assert "Original:" not in env.client.calls[1][-1]["content"]


def test_other_file_leaves_an_open_draft_alone():
    env = Env(DENTIST, OTHER)
    env.text("Dentist next Tuesday 10:00")
    env.run()
    sent = len(env.replies.sent)
    env.file(pages=["Zutaten: Wasser"])
    env.run()
    assert len(env.replies.sent) == sent
    assert len(env.repo.by_status("awaiting_confirmation")) == 1


def test_correction_of_a_file_draft_uses_the_summary():
    env = Env(
        {**DENTIST, "when_text": "Dienstag 10:15"},
        {**DENTIST, "intent": "correction", "when": {"weekday": "tue", "time": "11:00"}},
    )
    env.file(pages=LETTER, name="a.pdf")
    env.run()
    env.text("make it 11")
    env.run()
    turn = env.client.calls[1][-1]["content"]
    assert turn.startswith("Original: Title: Dentist\nWhen: Dienstag 10:15\nWhere: Praxis Weber")
    assert turn.endswith("Correction: make it 11")
    assert SECRET not in turn
    assert env.replies.last.startswith("Draft (updated): Dentist")
    assert "File: a.pdf" in env.replies.last


def test_correction_of_a_text_draft_is_unchanged():
    env = Env(DENTIST, {**DENTIST, "intent": "correction"})
    env.text("Dentist next Tuesday 10:00")
    env.run()
    env.text("make it 11")
    env.run()
    assert env.client.calls[1][-1]["content"] == (
        "Original: Dentist next Tuesday 10:00\nCorrection: make it 11"
    )
    assert "File:" not in env.replies.last


# ---- privacy -------------------------------------------------------------------------------


def test_document_text_stays_out_of_logs_jobs_runs_and_replies(caplog):
    caplog.set_level(logging.DEBUG)
    env = Env(DENTIST, num_ctx=4096)
    env.file(pages=LETTER)
    for _, payload in env.repo.jobs:
        assert SECRET not in repr(payload)
    env.run()
    assert SECRET not in caplog.text
    assert SECRET not in repr(env.repo.runs)
    assert SECRET not in repr(env.replies.sent)
    assert SECRET not in repr(env.repo.caps)


def test_context_limit_warning_has_no_text(caplog):
    env = Env(DENTIST, num_ctx=110)  # FakeClient reports 100 prompt tokens
    env.file(pages=LETTER)
    with caplog.at_level(logging.WARNING):
        env.run()
    assert "prompt at context limit" in caplog.text and SECRET not in caplog.text


def test_queue_file_capture_creates_exactly_one_capture_and_job():
    env = Env()
    cap = env.file(pages=LETTER)
    assert list(env.repo.caps) == [cap]
    assert [k for k, _ in env.repo.jobs] == ["ai_extract"]
    assert env.repo.status(cap) == "received" and env.replies.sent == []
