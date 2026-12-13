"""Events and reminders: planning, texts, sending, backfill, CLI (no DB, invented data)."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from capture_fakes import FakeRepo

from secondbrain import cli
from secondbrain.modules.capture.intake import apply_word
from secondbrain.modules.capture.repo import CaptureRow
from secondbrain.modules.events import texts
from secondbrain.modules.events.backfill import run_backfill
from secondbrain.modules.events.handler import SendReminderHandler
from secondbrain.modules.events.plan import PlannedReminder, plan_reminders
from secondbrain.modules.events.repo import BackfillCapture, ReminderView
from secondbrain.modules.jobs.registry import PermanentJobError

TZ = "Europe/Berlin"
BERLIN = ZoneInfo(TZ)
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def local(y, mo, d, h=0, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=BERLIN).astimezone(UTC)


def plan(start, all_day=False, now=LONG_AGO):
    return [
        (p.kind, p.remind_at.astimezone(BERLIN).strftime("%a %d %b %H:%M"))
        for p in plan_reminders(start, all_day, TZ, now)
    ]


# ---- plan ------------------------------------------------------------------------------------


def test_timed_event_gets_evening_and_two_hours_before():
    assert plan(local(2026, 12, 15, 10)) == [
        ("evening_before", "Mon 14 Dec 18:00"),
        ("before", "Tue 15 Dec 08:00"),
    ]


def test_early_morning_before_09_drops_the_two_hour_reminder():
    assert plan(local(2026, 12, 15, 8, 59)) == [("evening_before", "Mon 14 Dec 18:00")]
    assert plan(local(2026, 12, 15, 9, 0))[-1] == ("before", "Tue 15 Dec 07:00")  # 07:00 is kept


def test_late_evening_event():
    assert plan(local(2026, 12, 15, 23, 30)) == [
        ("evening_before", "Mon 14 Dec 18:00"),
        ("before", "Tue 15 Dec 21:30"),
    ]


def test_all_day_event():
    assert plan(local(2026, 12, 15), all_day=True) == [
        ("evening_before", "Mon 14 Dec 18:00"),
        ("before", "Tue 15 Dec 08:00"),
    ]


def test_dst_change_weekend_2027():
    # 2027-03-28: clocks go 02:00 -> 03:00. The evening before is still 18:00 local.
    assert plan(local(2027, 3, 28, 10)) == [
        ("evening_before", "Sat 27 Mar 18:00"),
        ("before", "Sun 28 Mar 08:00"),
    ]
    day_after = plan_reminders(local(2027, 3, 29, 10), False, TZ, LONG_AGO)
    assert day_after[0].remind_at == datetime(2027, 3, 28, 16, 0, tzinfo=UTC)  # 18:00 CEST
    assert day_after[1].remind_at == datetime(2027, 3, 29, 6, 0, tzinfo=UTC)  # 08:00 CEST
    all_day = plan_reminders(local(2027, 3, 29), True, TZ, LONG_AGO)
    assert all_day[1].remind_at == datetime(2027, 3, 29, 6, 0, tzinfo=UTC)


def test_past_reminders_are_not_planned():
    start = local(2026, 12, 15, 10)
    assert plan(start, now=local(2026, 12, 14, 19)) == [("before", "Tue 15 Dec 08:00")]
    assert plan(start, now=local(2026, 12, 15, 8, 30)) == []
    assert plan(start, now=local(2026, 12, 15, 8)) == []  # exactly now is past


def test_same_minute_and_before_not_after_evening_keep_only_before(monkeypatch):
    from secondbrain.modules.events import plan as plan_mod

    # Unreachable with the real 2 h lead (the rule is in the brief); forced with other leads.
    start = local(2026, 12, 16, 10)
    monkeypatch.setattr(plan_mod, "LEAD", timedelta(hours=16))  # 18:00 the day before: same minute
    same = plan_reminders(start, False, TZ, LONG_AGO)
    assert [p.kind for p in same] == ["before"]
    monkeypatch.setattr(plan_mod, "LEAD", timedelta(hours=40))  # before the evening one
    earlier = plan_reminders(start, False, TZ, LONG_AGO)
    assert [p.kind for p in earlier] == ["before"]


# ---- texts -----------------------------------------------------------------------------------

START = local(2026, 12, 15, 10)
END = local(2026, 12, 15, 11)


def rt(kind="evening_before", **kw):
    args = dict(
        kind=kind, starts_at=START, ends_at=END, all_day=False, title="Dentist",
        location="Praxis Weber", organisation=None, prep_items=(), file_name=None, timezone=TZ,
    )  # fmt: skip
    args.update(kw)
    return texts.reminder_text(**args)


def test_reminder_lines_timed():
    assert rt() == "Tomorrow 10:00–11:00 Dentist · Praxis Weber"
    assert rt("before") == "In 2 hours, 10:00: Dentist · Praxis Weber"


def test_reminder_lines_all_day_and_place_fallback():
    assert rt(all_day=True, ends_at=None, title="School trip", location=None) == (
        "Tomorrow (all day): School trip"
    )
    assert rt("before", all_day=True, ends_at=None, title="School trip", location=None) == (
        "Today (all day): School trip"
    )
    assert rt(location=None, organisation="Clinic") == "Tomorrow 10:00–11:00 Dentist · Clinic"
    assert rt(location=" ", organisation=None) == "Tomorrow 10:00–11:00 Dentist"


def test_reminder_without_end_or_multi_day_shows_start_only():
    assert rt(ends_at=None) == "Tomorrow 10:00 Dentist · Praxis Weber"
    assert rt(ends_at=local(2026, 12, 16, 11)) == "Tomorrow 10:00 Dentist · Praxis Weber"


def test_reminder_bring_and_file_lines():
    long_name = "x" * 60 + ".pdf"
    out = rt(prep_items=("insurance card", " ", "referral"), file_name=long_name).splitlines()
    assert out[1] == "Bring: insurance card, referral"
    assert out[2] == "File: " + "x" * 40
    assert len(rt(prep_items=("a",)).splitlines()) == 2


def test_card_line_and_saved_reply():
    two = plan_reminders(START, False, TZ, LONG_AGO)
    assert texts.card_line(two, TZ) == "Reminders: Mon 18:00, Tue 08:00"
    assert texts.card_line([], TZ) == "Reminders: none"
    assert texts.saved_reply(two, TZ) == "Saved ✓ Reminders: Mon 14 Dec 18:00, Tue 15 Dec 08:00."
    assert texts.saved_reply([], TZ) == "Saved ✓ No reminders (too soon)."
    assert texts.saved_reply(None, TZ) == "Saved ✓"


# ---- send_reminder handler -------------------------------------------------------------------

NOW = local(2026, 12, 15, 8, 0)


class FakeReminders:
    def __init__(self, view: ReminderView | None, lose_race: bool = False) -> None:
        self.view = view
        self.lose_race = lose_race
        self.claims: list[str] = []

    def load(self, reminder_id):
        return self.view

    def claim(self, reminder_id, to, now):
        if self.lose_race:
            return False
        self.claims.append(to)
        return True


def view(**kw) -> ReminderView:
    base = dict(
        reminder_id=uuid.uuid4(), status="scheduled", kind="before", remind_at=NOW,
        event_status="confirmed", event_deleted=False, message_id=uuid.uuid4(),
        starts_at=START, ends_at=END, all_day=False, title="Dentist", location="Praxis Weber",
        organisation=None, prep_items=("X-ray",), file_name=None,
    )  # fmt: skip
    base.update(kw)
    return ReminderView(**base)


def run_handler(v, at, reply=None, lose_race=False):
    sent: list[tuple] = []
    repo = FakeReminders(v, lose_race)
    handler = SendReminderHandler(repo, reply or (lambda m, t: sent.append((m, t))), TZ, lambda: at)
    handler({"reminder_id": str(uuid.uuid4())})
    return repo, sent


def test_reminder_sent():
    v = view()
    repo, sent = run_handler(v, NOW + timedelta(seconds=20))
    assert repo.claims == ["sent"]
    assert sent == [(v.message_id, "In 2 hours, 10:00: Dentist · Praxis Weber\nBring: X-ray")]


def test_reminder_late_over_five_minutes_is_marked_late_but_sent():
    repo, sent = run_handler(view(), NOW + timedelta(minutes=30))
    assert repo.claims == ["late"] and len(sent) == 1


def test_reminder_over_two_hours_late_is_skipped(caplog):
    caplog.set_level("INFO")
    repo, sent = run_handler(view(), NOW + timedelta(hours=2, seconds=1))
    assert repo.claims == ["skipped"] and sent == []
    assert "Dentist" not in caplog.text


def test_cancelled_or_deleted_event_sends_nothing():
    for kw in ({"event_status": "cancelled"}, {"event_deleted": True}):
        repo, sent = run_handler(view(**kw), NOW)
        assert repo.claims == ["cancelled"] and sent == []


def test_reminder_not_scheduled_is_left_alone():
    repo, sent = run_handler(view(status="sent"), NOW)
    assert repo.claims == [] and sent == []


def test_lost_claim_sends_nothing():
    _, sent = run_handler(view(), NOW, lose_race=True)
    assert sent == []


def test_failing_reply_is_swallowed():
    def boom(message_id, text):
        raise RuntimeError("down")

    repo, _ = run_handler(view(), NOW, reply=boom)
    assert repo.claims == ["sent"]


def test_bad_payload_and_missing_reminder_fail_permanently():
    handler = SendReminderHandler(FakeReminders(None), lambda m, t: None, TZ, lambda: NOW)
    for payload in ({}, {"reminder_id": "nope"}):
        with pytest.raises(PermanentJobError, match="bad_payload"):
            handler(payload)
    with pytest.raises(PermanentJobError, match="reminder_missing"):
        handler({"reminder_id": str(uuid.uuid4())})


def test_claim_happens_before_reply():
    order: list[str] = []

    class Ordered(FakeReminders):
        def claim(self, reminder_id, to, now):
            order.append("claim")
            return True

    handler = SendReminderHandler(
        Ordered(view()), lambda m, t: order.append("reply"), TZ, lambda: NOW
    )
    handler({"reminder_id": str(uuid.uuid4())})
    assert order == ["claim", "reply"]


def test_extraction_is_read_tolerantly():
    from secondbrain.modules.events.repo import _prep_texts, _text

    assert _text("  x  ") == "x"
    assert [_text(v) for v in (None, 5, " ", [])] == [None] * 4
    assert _prep_texts("not a list") == []
    assert _prep_texts(["a" * 300, " ", None, 3, " b "]) == ["a" * 200, "b"]


# ---- apply_word ------------------------------------------------------------------------------

USER = uuid.uuid4()
SAVE_NOW = local(2026, 12, 10, 10)


def draft_in(repo: FakeRepo, start=START, status="awaiting_confirmation", needs=None) -> CaptureRow:
    with repo.tx() as tx:
        mid = tx.insert_message(USER, f"e-{uuid.uuid4()}", "x", SAVE_NOW)
        cid = tx.add_capture(USER, mid, status)
        repo.starts[cid] = (start, None, False)
        if needs:
            repo.caps[cid] = type(repo.caps[cid])(**{**repo.caps[cid].__dict__, "needs": needs})
        return repo.caps[cid]


def test_yes_creates_exactly_one_event_and_is_idempotent():
    repo = FakeRepo()
    d = draft_in(repo)
    with repo.tx() as tx:
        reply = apply_word(tx, d, "yes", SAVE_NOW, TZ)
        assert reply == "Saved ✓ Reminders: Mon 14 Dec 18:00, Tue 15 Dec 08:00."
        assert apply_word(tx, d, "yes", SAVE_NOW, TZ) is None  # closed under us
    assert repo.save_calls == [d.id] and list(repo.events) == [d.id]


def test_no_creates_no_event_and_needs_reasks():
    repo = FakeRepo()
    with repo.tx() as tx:
        assert apply_word(tx, draft_in(repo), "no", SAVE_NOW, TZ) == "Dropped."
        asking = draft_in(repo, start=None, needs="no_date")
        assert "When is it" in apply_word(tx, asking, "yes", SAVE_NOW, TZ)
    assert repo.save_calls == [] and repo.events == {}


def test_yes_too_soon_says_no_reminders():
    repo = FakeRepo()
    d = draft_in(repo, start=SAVE_NOW + timedelta(minutes=30))
    with repo.tx() as tx:
        assert apply_word(tx, d, "yes", SAVE_NOW, TZ) == "Saved ✓ No reminders (too soon)."


def test_save_error_propagates_so_the_confirm_rolls_back():
    repo = FakeRepo()
    d = draft_in(repo)
    with repo.tx() as tx:

        def boom(*a):
            raise RuntimeError("fk")

        tx.save_event = boom
        with pytest.raises(RuntimeError):
            apply_word(tx, d, "yes", SAVE_NOW, TZ)


# ---- backfill and CLI ------------------------------------------------------------------------


class FakeBackfill:
    def __init__(self, caps):
        self.caps = caps
        self.saved: list[uuid.UUID] = []

    def captures_without_event(self):
        return list(self.caps)

    def save(self, capture_id, now):
        self.saved.append(capture_id)
        start = next(c.starts_at for c in self.caps if c.id == capture_id)
        return plan_reminders(start, False, TZ, now)


def caps():
    future, past = local(2026, 12, 20, 10), local(2026, 12, 1, 10)
    return [
        BackfillCapture(uuid.uuid4(), future, False),
        BackfillCapture(uuid.uuid4(), past, False),
        BackfillCapture(uuid.uuid4(), None, False),
    ]


def test_backfill_counts_and_writes():
    repo = FakeBackfill(caps())
    res = run_backfill(repo, TZ, local(2026, 12, 13, 12), dry_run=False)
    assert res.render() == "events: 2, reminders: 2, skipped (no date): 1"
    assert len(repo.saved) == 2


def test_backfill_dry_run_writes_nothing():
    repo = FakeBackfill(caps())
    res = run_backfill(repo, TZ, local(2026, 12, 13, 12), dry_run=True)
    assert (res.events, res.reminders, res.skipped_no_date) == (2, 2, 1)
    assert repo.saved == []


def test_cli_events_backfill_output_and_exit_codes():
    out = io.StringIO()
    code = cli.events_backfill(
        FakeBackfill(caps()), TZ, dry_run=True, out=out, now=lambda: local(2026, 12, 13, 12)
    )
    assert code == 0
    assert out.getvalue().strip() == (
        "dry run, nothing written. events: 2, reminders: 2, skipped (no date): 1"
    )

    class Broken(FakeBackfill):
        def captures_without_event(self):
            raise RuntimeError("secret detail")

    assert cli.events_backfill(Broken([]), TZ, dry_run=False, out=io.StringIO()) == 1


def test_cli_main_routes_events_backfill(capsys):
    repo = FakeBackfill([])
    assert cli.main(["events-backfill"], backfill_repo=repo) == 0
    assert capsys.readouterr().out.strip() == "events: 0, reminders: 0, skipped (no date): 0"
    assert cli.main(["events-backfill", "--dry-run"], backfill_repo=repo) == 0
    assert "dry run" in capsys.readouterr().out


def test_planned_reminder_is_a_plain_value():
    assert PlannedReminder("before", LONG_AGO) == PlannedReminder("before", LONG_AGO)
