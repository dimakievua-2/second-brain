"""DB tests for 0006 and the SQL capture repo. Run by the owner (scratch database)."""

import sys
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

from secondbrain.modules.capture import card  # noqa: E402
from secondbrain.modules.capture.handler import ExtractHandler  # noqa: E402
from secondbrain.modules.capture.intake import CaptureIntake  # noqa: E402
from secondbrain.modules.capture.repo import SqlCaptureRepo  # noqa: E402
from secondbrain.modules.capture.stats import compute, fetch_rows  # noqa: E402
from secondbrain.modules.jobs.store import SqlJobStore  # noqa: E402

pytestmark = pytest.mark.db

SENTINEL = "SENTINEL-MESSAGE-TEXT"
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)  # a Thursday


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
        conn.execute(text("TRUNCATE job, channel_message, app_user CASCADE"))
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
        self.intake = CaptureIntake(self.repo, lambda: NOW)
        self.handler = ExtractHandler(self.repo, self.client, "m", self.replies, now=lambda: NOW)
        self.jobs = SqlJobStore(factory)
        self.n = 0

    def send(self, body):
        self.n += 1
        return self.intake.on_text(self.user, f"ext-{self.n}", body, NOW)

    def run(self):
        # Jobs get run_after = the DB clock (now); claim with the real time, not the fake NOW.
        while (job := self.jobs.claim(datetime.now(UTC) + timedelta(seconds=5))) is not None:
            if job.kind == "ai_extract":  # reminder jobs (T-022) may be due on the real clock
                self.handler(job.payload)
            self.jobs.complete(job.id, NOW)


def statuses(engine):
    with engine.connect() as c:
        return sorted(c.execute(text("SELECT status FROM capture")).scalars())


def test_0006_down_and_up_again(cfg, engine):
    command.downgrade(cfg, "0005_document_pages")
    with engine.connect() as c:
        tables = set(
            c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")).scalars()
        )
    assert "capture" not in tables and "ai_execution" not in tables
    command.upgrade(cfg, "head")


def test_status_and_error_checks(engine, user):
    with engine.begin() as c:
        mid = c.execute(
            text(
                "INSERT INTO channel_message (user_id, channel, direction, received_at)"
                " VALUES (:u, 'simplex', 'in', now()) RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(
                text("INSERT INTO capture (user_id, message_id, status) VALUES (:u, :m, 'bogus')"),
                {"u": user, "m": mid},
            )
    with engine.begin() as c:
        cid = c.execute(
            text(
                "INSERT INTO capture (user_id, message_id, status) VALUES (:u, :m, 'received')"
                " RETURNING id"
            ),
            {"u": user, "m": mid},
        ).scalar_one()
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO ai_execution (capture_id, route, model, duration_ms, valid_output,"
                    " first_try_valid, error)"
                    " VALUES (:c, 'local', 'm', 1, false, false, 'free text')"
                ),
                {"c": cid},
            )


def test_state_machine_end_to_end(factory, engine, user):
    env = Env(
        factory,
        user,
        DENTIST,
        {**DENTIST, "intent": "correction", "when": {"weekday": "tue", "time": "11:00"}},
    )
    assert env.send(f"Dentist next Tuesday 10:00 {SENTINEL}") == card.REPLY_READING
    env.run()
    assert env.replies.last.startswith("Draft: Dentist\nWhen: Tue 15 Dec, 10:00–11:00")
    assert env.send(f"make it 11 {SENTINEL}") == card.REPLY_READING
    assert env.send("yes") == card.REPLY_ACK  # waits behind the correction
    env.run()
    texts = [t for _, t in env.replies.sent]
    assert texts[-2].startswith("Draft (updated)") and texts[-1].startswith(card.REPLY_SAVED)
    with engine.connect() as c:
        row = c.execute(
            text(
                "SELECT revision, starts_at, ends_at, jsonb_array_length(correction_message_ids)"
                " FROM capture WHERE status = 'confirmed'"
            )
        ).one()
    assert row[0] == 1 and row[3] == 1
    assert row[1] == datetime(2026, 12, 15, 10, 0, tzinfo=UTC)  # 11:00 Berlin (UTC+1)
    assert statuses(engine) == ["confirmed", "ignored", "ignored"]


def test_never_two_open_drafts(factory, engine, user):
    other = {"intent": "new_event", "title": "Haircut", "when": {"day_offset": 1, "time": "14:00"}}
    env = Env(factory, user, DENTIST, other, other, DENTIST, other, other)
    for body in ("one", "two", "three"):
        env.send(body)
        env.run()
        with engine.connect() as c:
            open_now = c.execute(
                text("SELECT count(*) FROM capture WHERE status = 'awaiting_confirmation'")
            ).scalar_one()
        assert open_now == 1


def test_no_text_in_ai_execution_or_job(factory, engine, user):
    env = Env(factory, user, DENTIST)
    env.send(f"Dentist {SENTINEL}")
    env.run()
    with engine.connect() as c:
        dump = c.execute(text("SELECT row_to_json(a)::text FROM ai_execution a")).scalars().all()
        jobs = c.execute(text("SELECT row_to_json(j)::text FROM job j")).scalars().all()
    assert dump and jobs
    assert all(SENTINEL not in row for row in dump + jobs)


def test_claim_order_ai_extract_first(factory, engine, user):
    from secondbrain.modules.jobs.store import enqueue

    with factory.begin() as s:
        for kind in ("extract_text", "ingest_file", "ai_extract", "other_kind"):
            enqueue(s, kind, {})
    store = SqlJobStore(factory)
    order = []
    while (job := store.claim(datetime.now(UTC) + timedelta(seconds=5))) is not None:
        order.append(job.kind)
    assert order == ["ai_extract", "ingest_file", "extract_text", "other_kind"]


def test_stats_from_sql(factory, engine, user):
    env = Env(factory, user, DENTIST)
    env.send("Dentist next Tuesday")
    env.run()
    env.send("yes")
    s = compute(fetch_rows(factory, None))
    assert (s.total, s.first_try, s.corrected) == (1, 1, 0)
    assert s.median_seconds is not None
    assert compute(fetch_rows(factory, datetime(2030, 1, 1, tzinfo=UTC))).total == 0


def test_waiting_ai_extract_does_not_block_ingest(factory, engine, user):
    from secondbrain.modules.jobs.store import enqueue

    with factory.begin() as s:
        enqueue(s, "ai_extract", {})
        enqueue(s, "ingest_file", {})
    store = SqlJobStore(factory)
    now = datetime.now(UTC) + timedelta(seconds=5)
    job = store.claim(now)
    assert job is not None and job.kind == "ai_extract"
    store.defer(job.id, now, now + timedelta(seconds=5))
    nxt = store.claim(now)
    assert nxt is not None and nxt.kind == "ingest_file"
    assert store.claim(now) is None  # the waiting job is not due yet
    assert store.claim(now + timedelta(seconds=6)).id == job.id


def test_stuck_capture_is_repaired_and_live_ones_are_kept(factory, engine, user):
    env = Env(factory, user, DENTIST)
    env.send("first")
    env.send("second")  # both queued, both with a live job
    with engine.begin() as c:
        c.execute(
            text(
                "UPDATE job SET status = 'done' WHERE id ="
                " (SELECT id FROM job ORDER BY created_at, id LIMIT 1)"
            )
        )
    with env.repo.tx() as tx:
        stuck = tx.fail_stuck(user, NOW)
    assert len(stuck) == 1
    assert statuses(engine) == ["failed", "received"]  # the one with a live job is untouched
    with env.repo.tx() as tx:
        assert tx.fail_stuck(user, NOW) == []  # conditional: nothing left to change


def test_has_earlier_pending_needs_a_live_job(factory, engine, user):
    env = Env(factory, user)
    env.send("first")
    env.send("second")
    with engine.connect() as c:
        second = c.execute(
            text("SELECT id FROM capture ORDER BY created_at DESC, id DESC LIMIT 1")
        ).scalar_one()
    with env.repo.tx() as tx:
        assert tx.has_earlier_pending(user, second) and tx.has_pending(user)
    with engine.begin() as c:
        c.execute(text("UPDATE job SET status = 'failed'"))
    with env.repo.tx() as tx:
        assert not tx.has_earlier_pending(user, second) and not tx.has_pending(user)
