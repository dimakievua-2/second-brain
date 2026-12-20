"""DB tests for 0007 and saving an event on yes. Run by the owner (scratch database)."""

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from capture_fakes import DENTIST, FakeClient, Replies  # noqa: E402

from secondbrain.modules.capture.handler import ExtractHandler  # noqa: E402
from secondbrain.modules.capture.intake import CaptureIntake  # noqa: E402
from secondbrain.modules.capture.repo import SqlCaptureRepo  # noqa: E402
from secondbrain.modules.events.backfill import run_backfill  # noqa: E402
from secondbrain.modules.events.handler import SendReminderHandler  # noqa: E402
from secondbrain.modules.events.repo import (  # noqa: E402
    SqlBackfillRepo,
    SqlEventRepo,
    save_from_capture,
)
from secondbrain.modules.jobs.store import SqlJobStore  # noqa: E402

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)  # a Thursday
TZ = "Europe/Berlin"
YES_REPLY = "Saved ✓ Reminders: Mon 14 Dec 18:00, Tue 15 Dec 08:00."


@pytest.fixture
def cfg(scratch_url):
    c = Config(str(ROOT / "alembic.ini"))
    c.attributes["url"] = scratch_url
    return c


@pytest.fixture
def engine(scratch_url, cfg):
    command.upgrade(cfg, "head")
    e = create_engine(scratch_url)
    with e.begin() as conn:
        conn.execute(text("TRUNCATE job, document, channel_message, app_user CASCADE"))
    yield e
    e.dispose()


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def user(engine):
    with engine.begin() as conn:
        return conn.execute(
            text("INSERT INTO app_user (display_name) VALUES ('t') RETURNING id")
        ).scalar_one()


class Env:
    def __init__(self, factory, user, *answers):
        self.factory, self.user = factory, user
        self.repo = SqlCaptureRepo(factory)
        self.client = FakeClient(*answers)
        self.replies = Replies()
        self.intake = CaptureIntake(self.repo, lambda: NOW, TZ)
        self.handler = ExtractHandler(self.repo, self.client, "m", self.replies, now=lambda: NOW)
        self.jobs = SqlJobStore(factory)
        self.n = 0

    def send(self, body):
        self.n += 1
        return self.intake.on_text(self.user, f"ext-{self.n}", body, NOW)

    def run(self):
        # Only ai_extract jobs: reminder jobs are due in the future and stay pending.
        while (job := self.jobs.claim(datetime.now(UTC) + timedelta(seconds=5))) is not None:
            if job.kind == "ai_extract":
                self.handler(job.payload)
            self.jobs.complete(job.id, NOW)

    def draft_and_yes(self):
        self.send("Dentist next Tuesday 10:00, bring X-ray")
        self.run()
        return self.send("yes")


def count(engine, table):
    with engine.connect() as c:
        return c.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()  # noqa: S608


def test_0007_down_and_up_again(cfg, engine):
    command.downgrade(cfg, "0006_capture")
    with engine.connect() as c:
        tables = set(
            c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")).scalars()
        )
    assert tables.isdisjoint({"event", "prep_item", "event_document", "reminder"})
    command.upgrade(cfg, "head")


def test_yes_saves_event_prep_items_reminders_and_jobs(engine, factory, user):
    env = Env(factory, user, {**DENTIST, "prep_items": ["X-ray", " ", "referral"]})
    assert env.draft_and_yes() == YES_REPLY
    with engine.connect() as c:
        ev = c.execute(text("SELECT title, location, status, all_day, ends_at FROM event")).one()
        assert (ev.title, ev.location, ev.status, ev.all_day) == (
            "Dentist",
            "Praxis Weber",
            "confirmed",
            False,
        )
        items = c.execute(text("SELECT text FROM prep_item ORDER BY sort_order")).scalars().all()
        assert items == ["X-ray", "referral"]
        rems = c.execute(text("SELECT id, kind, status FROM reminder ORDER BY remind_at")).all()
        assert [(r.kind, r.status) for r in rems] == [
            ("evening_before", "scheduled"),
            ("before", "scheduled"),
        ]
        jobs = c.execute(
            text("SELECT payload, run_after FROM job WHERE kind='send_reminder' ORDER BY run_after")
        ).all()
        assert [j.payload for j in jobs] == [{"reminder_id": str(r.id)} for r in rems]
        assert jobs[0].run_after == datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


def test_forced_failure_rolls_back_the_confirm(engine, factory, user, monkeypatch):
    env = Env(factory, user, DENTIST)
    env.send("Dentist next Tuesday 10:00, bring X-ray")
    env.run()

    def boom(*a, **k):
        raise RuntimeError("forced")

    monkeypatch.setattr("secondbrain.modules.capture.repo.save_from_capture", boom)
    with pytest.raises(RuntimeError):
        env.send("yes")
    with engine.connect() as c:
        assert c.execute(text("SELECT status FROM capture")).scalars().all() == [
            "awaiting_confirmation"
        ]
    assert count(engine, "event") == 0 and count(engine, "reminder") == 0


def test_saving_twice_is_idempotent(engine, factory, user):
    env = Env(factory, user, DENTIST)
    env.draft_and_yes()
    with engine.connect() as c:
        cid = c.execute(text("SELECT id FROM capture")).scalar_one()
    with factory.begin() as s:
        again = save_from_capture(s, cid, TZ, NOW)
    assert [p.kind for p in again] == ["evening_before", "before"]
    assert (count(engine, "event"), count(engine, "reminder")) == (1, 2)
    assert count(engine, "job WHERE kind = 'send_reminder'") == 2


def test_file_capture_links_the_document(engine, factory, user):
    env = Env(factory, user, DENTIST)
    env.draft_and_yes()
    with engine.begin() as c:
        cid, mid = c.execute(text("SELECT id, message_id FROM capture")).one()
        doc = c.execute(
            text(
                "INSERT INTO document"
                " (user_id, sha256, storage_key, size_bytes, mime, original_filename)"
                " VALUES (:u, :h, :k, 1, 'application/pdf', 'letter.pdf') RETURNING id"
            ),
            {"u": user, "h": "a" * 64, "k": "k" * 8},
        ).scalar_one()
        c.execute(
            text("INSERT INTO message_document (message_id, document_id) VALUES (:m, :d)"),
            {"m": mid, "d": doc},
        )
        c.execute(text("DELETE FROM reminder"))
        c.execute(text("DELETE FROM prep_item"))
        c.execute(text("DELETE FROM event"))
    with factory.begin() as s:
        save_from_capture(s, cid, TZ, NOW)
    with engine.connect() as c:
        roles = c.execute(text("SELECT role FROM event_document")).scalars().all()
    assert roles == ["source"]
    view = SqlEventRepo(factory).load(_first_reminder(engine))
    assert view is not None and view.file_name == "letter.pdf"


def _first_reminder(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT id FROM reminder ORDER BY remind_at LIMIT 1")).scalar_one()


def test_send_handler_marks_sent_once(engine, factory, user):
    env = Env(factory, user, DENTIST)
    env.draft_and_yes()
    rid = _first_reminder(engine)
    sent = []
    handler = SendReminderHandler(
        SqlEventRepo(factory),
        lambda m, t: sent.append(t),
        TZ,
        lambda: datetime(2026, 12, 14, 17, 0, 30, tzinfo=UTC),
    )
    handler({"reminder_id": str(rid)})
    handler({"reminder_id": str(rid)})
    assert sent == ["Tomorrow 10:00–11:00 Dentist · Praxis Weber\nBring: X-ray"]
    with engine.connect() as c:
        row = c.execute(
            text("SELECT status, sent_at FROM reminder WHERE id = :i"), {"i": rid}
        ).one()
    assert row.status == "sent" and row.sent_at is not None


def test_all_day_capture_saves_all_day_event_with_morning_reminder(engine, factory, user):
    env = Env(factory, user, {**DENTIST, "title": None, "when": {"weekday": "tue"}})
    reply = env.draft_and_yes()
    assert reply == YES_REPLY
    with engine.connect() as c:
        ev = c.execute(text("SELECT title, all_day, ends_at FROM event")).one()
        assert (ev.title, ev.all_day, ev.ends_at) == ("(untitled)", True, None)
        times = c.execute(text("SELECT remind_at FROM reminder ORDER BY remind_at")).scalars()
        assert list(times) == [
            datetime(2026, 12, 14, 17, 0, tzinfo=UTC),
            datetime(2026, 12, 15, 7, 0, tzinfo=UTC),
        ]


def test_prep_item_over_200_chars_is_cut_not_rejected(engine, factory, user):
    env = Env(factory, user, {**DENTIST, "prep_items": ["y" * 300]})
    env.draft_and_yes()
    with engine.connect() as c:
        assert c.execute(text("SELECT char_length(text) FROM prep_item")).scalar_one() == 200


def test_backfill_is_idempotent_and_past_events_get_no_reminders(engine, factory, user):
    env = Env(factory, user, DENTIST)
    env.draft_and_yes()
    with engine.begin() as c:  # as if confirmed before this feature existed
        c.execute(text("DELETE FROM job WHERE kind = 'send_reminder'"))
        c.execute(text("DELETE FROM reminder"))
        c.execute(text("DELETE FROM prep_item"))
        c.execute(text("DELETE FROM event"))
    repo = SqlBackfillRepo(factory, TZ)
    later = NOW + timedelta(days=30)  # the event is in the past now
    assert run_backfill(repo, TZ, later, dry_run=True).render() == (
        "events: 1, reminders: 0, skipped (no date): 0"
    )
    assert count(engine, "event") == 0
    assert run_backfill(repo, TZ, later, dry_run=False).events == 1
    assert run_backfill(repo, TZ, later, dry_run=False).events == 0
    assert (count(engine, "event"), count(engine, "reminder")) == (1, 0)


def _event_row(engine, user):
    with engine.begin() as c:
        mid = c.execute(
            text(
                "INSERT INTO channel_message (user_id, channel, direction, received_at)"
                " VALUES (:u, 'simplex', 'in', now()) RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
        cid = c.execute(
            text(
                "INSERT INTO capture (user_id, message_id, status) VALUES (:u, :m, 'confirmed')"
                " RETURNING id"
            ),
            {"u": user, "m": mid},
        ).scalar_one()
        return c.execute(
            text(
                "INSERT INTO event (capture_id, user_id, title, starts_at)"
                " VALUES (:c, :u, 't', now()) RETURNING id"
            ),
            {"c": cid, "u": user},
        ).scalar_one(), cid


# ---- agenda (T-023) --------------------------------------------------------------------------


def _utc(*args):
    return datetime(*args, tzinfo=UTC)


def _add_event(
    engine,
    user,
    title,
    starts,
    ends=None,
    *,
    all_day=False,
    status="confirmed",
    deleted=False,
    prep=(),
    docs=(),
    google_event_id=None,
):
    """One confirmed capture + event; `prep` = (text, done) pairs, `docs` = (filename, deleted)."""
    with engine.begin() as c:
        mid = c.execute(
            text(
                "INSERT INTO channel_message (user_id, channel, direction, received_at)"
                " VALUES (:u, 'simplex', 'in', now()) RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
        cid = c.execute(
            text(
                "INSERT INTO capture (user_id, message_id, status) VALUES (:u, :m, 'confirmed')"
                " RETURNING id"
            ),
            {"u": user, "m": mid},
        ).scalar_one()
        eid = c.execute(
            text(
                "INSERT INTO event (capture_id, user_id, title, starts_at, ends_at, all_day,"
                " status, deleted_at, location, google_event_id)"
                " VALUES (:c, :u, :t, :s, :e, :a, :st, CASE WHEN :d THEN now() END, 'Somewhere',"
                " :g) RETURNING id"
            ),
            {
                "g": google_event_id,
                "c": cid,
                "u": user,
                "t": title,
                "s": starts,
                "e": ends,
                "a": all_day,
                "st": status,
                "d": deleted,
            },
        ).scalar_one()
        for order, (body, done) in enumerate(prep):
            c.execute(
                text(
                    "INSERT INTO prep_item (event_id, text, sort_order, done)"
                    " VALUES (:e, :t, :o, :d)"
                ),
                {"e": eid, "t": body, "o": order, "d": done},
            )
        for name, doc_deleted in docs:
            key = uuid.uuid4().hex
            doc = c.execute(
                text(
                    "INSERT INTO document (user_id, sha256, storage_key, size_bytes, mime,"
                    " original_filename, deleted_at)"
                    " VALUES (:u, :h, :k, 1, 'application/pdf', :n,"
                    " CASE WHEN :d THEN now() END) RETURNING id"
                ),
                {"u": user, "h": key * 2, "k": key, "n": name, "d": doc_deleted},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO event_document (event_id, document_id, role)"
                    " VALUES (:e, :d, 'source')"
                ),
                {"e": eid, "d": doc},
            )
    return eid


def _agenda(factory, user, start, end, limit=15):
    from secondbrain.modules.events.repo import list_agenda

    with factory() as s:
        return list_agenda(s, user, start, end, limit)


def test_agenda_returns_only_confirmed_overlapping_events_in_order(engine, factory, user):
    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)
    _add_event(engine, user, "late", _utc(2026, 12, 18, 9), _utc(2026, 12, 18, 10))
    _add_event(engine, user, "early", _utc(2026, 12, 14, 9), _utc(2026, 12, 14, 10))
    _add_event(engine, user, "cancelled", _utc(2026, 12, 15, 9), status="cancelled")
    _add_event(engine, user, "deleted", _utc(2026, 12, 15, 9), deleted=True)
    _add_event(engine, user, "before", _utc(2026, 12, 13, 9), _utc(2026, 12, 13, 10))
    _add_event(engine, user, "ends at start", _utc(2026, 12, 13, 22), start)
    _add_event(engine, user, "starts at end", end, _utc(2026, 12, 21, 1))
    _add_event(engine, user, "no end at start", start)  # a point exactly at the start: in
    _add_event(engine, user, "overnight", _utc(2026, 12, 13, 22), _utc(2026, 12, 14, 1))
    items, total = _agenda(factory, user, start, end)
    assert [i.title for i in items] == ["overnight", "no end at start", "early", "late"]
    assert total == 4


def test_agenda_all_day_on_first_and_last_day(engine, factory, user):
    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)  # Mon 14 – Sun 20 Dec, Berlin
    _add_event(engine, user, "first", start, all_day=True)
    _add_event(engine, user, "last", _utc(2026, 12, 19, 23), all_day=True)
    _add_event(engine, user, "next day", end, all_day=True)
    _add_event(engine, user, "day before", _utc(2026, 12, 12, 23), all_day=True)
    items, _ = _agenda(factory, user, start, end)
    assert [i.title for i in items] == ["first", "last"]
    assert all(i.all_day for i in items)


def test_agenda_prep_items_file_name_and_other_users(engine, factory, user):
    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)
    _add_event(
        engine,
        user,
        "dentist",
        _utc(2026, 12, 14, 9),
        _utc(2026, 12, 14, 10),
        prep=[("referral", False), ("done one", True), ("insurance card", False)],
        docs=[("gone.pdf", True), ("letter.pdf", False)],
    )
    with engine.begin() as c:
        other = c.execute(
            text("INSERT INTO app_user (display_name) VALUES ('o') RETURNING id")
        ).scalar_one()
    _add_event(engine, other, "not mine", _utc(2026, 12, 14, 9))
    items, total = _agenda(factory, user, start, end)
    assert total == 1
    (one,) = items
    assert (one.title, one.location, one.all_day) == ("dentist", "Somewhere", False)
    assert one.prep_items == ("referral", "insurance card")
    assert one.file_name == "letter.pdf"
    assert one.ends_at == _utc(2026, 12, 14, 10)
    assert _agenda(factory, other, start, end)[1] == 1


def test_agenda_limit_and_total(engine, factory, user):
    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)
    for i in range(16):
        _add_event(engine, user, f"e{i:02d}", _utc(2026, 12, 14, 9, i))
    items, total = _agenda(factory, user, start, end)
    assert len(items) == 15 and total == 16 and items[0].title == "e00"
    assert _agenda(factory, user, start, end, limit=3)[0][-1].title == "e02"


def test_agenda_items_carry_the_google_event_id(engine, factory, user):
    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)
    _add_event(engine, user, "pushed", _utc(2026, 12, 14, 9), google_event_id="gid-1")
    _add_event(engine, user, "local", _utc(2026, 12, 15, 9))
    items, _ = _agenda(factory, user, start, end)
    assert [(i.title, i.google_event_id, i.from_google) for i in items] == [
        ("pushed", "gid-1", False),
        ("local", None, False),
    ]


def test_own_google_ids_returns_both_ids_without_a_limit(engine, factory, user):
    from secondbrain.modules.events.repo import own_google_ids

    start, end = _utc(2026, 12, 13, 23), _utc(2026, 12, 20, 23)
    pushed = _add_event(engine, user, "pushed", _utc(2026, 12, 14, 9), google_event_id="gid-1")
    local = _add_event(engine, user, "local", _utc(2026, 12, 15, 9))  # google_event_id NULL (R1)
    _add_event(
        engine, user, "cancelled", _utc(2026, 12, 15, 9), status="cancelled", google_event_id="x"
    )
    _add_event(engine, user, "deleted", _utc(2026, 12, 15, 9), deleted=True, google_event_id="y")
    _add_event(engine, user, "outside", _utc(2026, 12, 25, 9), google_event_id="z")
    for i in range(16):  # more than the agenda limit
        _add_event(engine, user, f"e{i}", _utc(2026, 12, 16, 9, i))
    with factory() as s:
        ids = own_google_ids(s, user, start, end)
    assert {"gid-1", pushed.hex, local.hex} <= ids
    assert not ids & {"x", "y", "z"}
    assert len(ids) == 2 + 1 + 16  # pushed (2) + local + 16 more; the others are filtered


def test_timed_overlaps_rules_and_both_ids(engine, factory, user):
    from secondbrain.modules.events.repo import timed_overlaps

    w_start, w_end = _utc(2026, 12, 15, 9), _utc(2026, 12, 15, 10)
    inside = _add_event(
        engine, user, "inside", _utc(2026, 12, 15, 9, 30), _utc(2026, 12, 15, 9, 45),
        google_event_id="gid-in",
    )  # fmt: skip
    no_end = _add_event(engine, user, "no end", _utc(2026, 12, 15, 8, 30))  # 60 min: to 09:30
    _add_event(engine, user, "no end too early", _utc(2026, 12, 15, 7, 59))  # ends 08:59
    _add_event(engine, user, "touching after", _utc(2026, 12, 15, 10), _utc(2026, 12, 15, 11))
    _add_event(engine, user, "touching before", _utc(2026, 12, 15, 8), w_start)
    _add_event(engine, user, "all day", _utc(2026, 12, 14, 23), all_day=True)
    _add_event(engine, user, "cancelled", _utc(2026, 12, 15, 9, 10), status="cancelled")
    _add_event(engine, user, "deleted", _utc(2026, 12, 15, 9, 10), deleted=True)
    with engine.begin() as c:
        other = c.execute(
            text("INSERT INTO app_user (display_name) VALUES ('o') RETURNING id")
        ).scalar_one()
    _add_event(engine, other, "not mine", _utc(2026, 12, 15, 9, 10))
    with factory() as s:
        found = timed_overlaps(s, user, w_start, w_end)
    assert [c.title for c in found] == ["no end", "inside"]
    assert found[0].ends_at == _utc(2026, 12, 15, 9, 30)
    assert found[0].google_ids == frozenset({no_end.hex})
    assert found[1].google_ids == frozenset({inside.hex, "gid-in"})


def test_agenda_end_to_end_through_the_handler(engine, factory, user):
    _add_event(
        engine,
        user,
        "dentist",
        _utc(2026, 12, 14, 9),
        _utc(2026, 12, 14, 10),
        prep=[("card", False)],
    )
    env = Env(factory, user, {"intent": "question", "when": {"week_offset": 1}})
    env.send("What's planned next week?")
    env.run()
    assert env.replies.last == (
        "Next week (14–20 Dec):\nMon 14 Dec 10:00–11:00 dentist · Somewhere\n  Bring: card"
    )


def test_check_and_unique_constraints(engine, user):
    event_id, capture_id = _event_row(engine, user)

    def fails(sql, **params):
        with pytest.raises(IntegrityError):
            with engine.begin() as c:
                c.execute(text(sql), params)

    fails("UPDATE event SET status = 'bogus'")
    fails(
        "INSERT INTO event (capture_id, user_id, title, starts_at) VALUES (:c, :u, 't', now())",
        c=capture_id,
        u=user,
    )
    fails(
        "INSERT INTO prep_item (event_id, text, sort_order) VALUES (:e, :t, 0)",
        e=event_id,
        t="x" * 201,
    )
    ins = "INSERT INTO reminder (event_id, remind_at, kind, status) VALUES (:e, now(), :k, :s)"
    fails(ins, e=event_id, k="bogus", s="scheduled")
    fails(ins, e=event_id, k="before", s="bogus")
    with engine.begin() as c:
        c.execute(text(ins), {"e": event_id, "k": "before", "s": "scheduled"})
    fails(ins, e=event_id, k="before", s="scheduled")  # UNIQUE (event_id, kind)
    fails(
        "INSERT INTO event_document (event_id, document_id, role) VALUES (:e, :d, 'source')",
        e=event_id,
        d=uuid.uuid4(),  # no such document
    )


# ---- Google Calendar push (T-024) --------------------------------------------------------------


def _push_jobs(engine):
    with engine.connect() as c:
        return c.execute(
            text("SELECT payload, status, last_error FROM job WHERE kind='calendar_push'")
        ).all()


def test_0008_down_and_up_again(cfg, engine):
    command.downgrade(cfg, "0007_events")
    with engine.connect() as c:
        cols = set(
            c.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name='event'")
            ).scalars()
        )
    assert cols.isdisjoint(
        {"google_calendar_id", "google_event_id", "google_etag", "google_synced_at"}
    )
    command.upgrade(cfg, "head")


def test_yes_with_google_enabled_enqueues_push_in_the_same_transaction(engine, factory, user):
    env = Env(factory, user, {**DENTIST, "prep_items": ["X-ray"]})
    env.repo = SqlCaptureRepo(factory, calendar_push=True)
    env.intake = CaptureIntake(env.repo, lambda: NOW, TZ)
    assert env.draft_and_yes() == YES_REPLY + " Adding to Google Calendar."
    with engine.connect() as c:
        event_id = c.execute(text("SELECT id FROM event")).scalar_one()
    jobs = _push_jobs(engine)
    assert [(j.payload, j.status) for j in jobs] == [({"event_id": str(event_id)}, "pending")]


def test_yes_with_google_disabled_enqueues_no_push(engine, factory, user):
    env = Env(factory, user, {**DENTIST})
    assert env.draft_and_yes() == YES_REPLY
    assert _push_jobs(engine) == []


def test_push_is_rolled_back_with_a_failed_confirm(engine, factory, user, monkeypatch):
    env = Env(factory, user, {**DENTIST})
    env.repo = SqlCaptureRepo(factory, calendar_push=True)
    env.intake = CaptureIntake(env.repo, lambda: NOW, TZ)
    env.send("Dentist next Tuesday 10:00, bring X-ray")
    env.run()

    from secondbrain.modules.events import repo as events_repo

    real = events_repo.enqueue

    def boom_on_push(session, kind, *args, **kwargs):
        if kind == "calendar_push":
            raise RuntimeError("forced")
        return real(session, kind, *args, **kwargs)

    monkeypatch.setattr(events_repo, "enqueue", boom_on_push)
    with pytest.raises(RuntimeError):
        env.send("yes")
    assert count(engine, "event") == 0 and count(engine, "reminder") == 0
    assert _push_jobs(engine) == []


def test_push_repo_load_mark_synced_and_auth_notice(engine, factory, user):
    from secondbrain.modules.events.repo import SqlPushRepo

    event_id, _ = _event_row(engine, user)
    repo = SqlPushRepo(factory)
    view = repo.load(event_id)
    assert view is not None and view.google_event_id is None and view.title == "t"
    repo.mark_synced(event_id, "primary", event_id.hex, '"e"', NOW)
    assert repo.load(event_id).google_event_id == event_id.hex
    with engine.connect() as c:
        row = c.execute(
            text("SELECT google_calendar_id, google_etag, google_synced_at FROM event")
        ).one()
    assert (row[0], row[1], row[2]) == ("primary", '"e"', NOW)
    assert repo.load(uuid.uuid4()) is None

    assert repo.auth_notice_due(NOW) is True
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO job (kind, payload, status, last_error, updated_at)"
                " VALUES ('calendar_push', '{}', 'failed', 'PermanentJobError: google_auth', :t)"
            ),
            {"t": NOW - timedelta(hours=1)},
        )
    assert repo.auth_notice_due(NOW) is False
    assert repo.auth_notice_due(NOW + timedelta(hours=25)) is True


def test_push_backfill_selects_the_right_events_and_is_idempotent(engine, factory, user):
    from secondbrain.modules.events.repo import SqlPushRepo

    future = _utc(2026, 12, 20, 10)
    keep = _add_event(engine, user, "future", future)
    _add_event(engine, user, "past", _utc(2026, 12, 1, 10))
    _add_event(engine, user, "cancelled", future, status="cancelled")
    _add_event(engine, user, "deleted", future, deleted=True)
    synced = _add_event(engine, user, "synced", future)
    repo = SqlPushRepo(factory)
    repo.mark_synced(synced, "primary", synced.hex, None, NOW)

    assert repo.count_backfill(NOW) == 1
    assert _push_jobs(engine) == []  # a dry run writes nothing
    assert repo.enqueue_backfill(NOW) == 1
    assert [j.payload for j in _push_jobs(engine)] == [{"event_id": str(keep)}]
    assert repo.enqueue_backfill(NOW) == 0  # the open job is not doubled
    assert repo.count_backfill(NOW) == 0
