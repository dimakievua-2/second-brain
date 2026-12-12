"""DB tests for files in the capture flow (T-020): receipt, file marker, the wait, stats."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from capture_fakes import DENTIST, FakeClient, Replies  # noqa: E402

from secondbrain.modules.capture.handler import ExtractHandler  # noqa: E402
from secondbrain.modules.capture.repo import SqlCaptureRepo  # noqa: E402
from secondbrain.modules.capture.stats import compute, fetch_rows  # noqa: E402
from secondbrain.modules.channels.simplex import store as store_module  # noqa: E402
from secondbrain.modules.channels.simplex.store import SqlStore  # noqa: E402
from secondbrain.modules.jobs.registry import JobContinue  # noqa: E402

pytestmark = pytest.mark.db

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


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
        conn.execute(text("TRUNCATE job, channel_message, document, app_user CASCADE"))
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


def count(engine, table: str, where: str = "true") -> int:
    with engine.connect() as c:
        return c.execute(text(f"SELECT count(*) FROM {table} WHERE {where}")).scalar_one()  # noqa: S608


def store_file(factory, user, ext="f1", caption=None, name="scan.pdf"):
    return SqlStore(factory).insert_file_message(user, ext, caption, name, NOW, "inbox-1")


def test_file_message_creates_message_ingest_job_capture_and_extract_job(factory, engine, user):
    mid = store_file(factory, user)
    assert mid is not None
    assert count(engine, "channel_message") == 1
    assert count(engine, "job", "kind = 'ingest_file'") == 1
    assert count(engine, "capture", "status = 'received'") == 1
    assert count(engine, "job", "kind = 'ai_extract' AND status = 'pending'") == 1
    with engine.connect() as c:  # the payload holds ids only
        payload = c.execute(text("SELECT payload::text FROM job WHERE kind='ai_extract'")).scalar()
    assert "scan.pdf" not in payload


def test_redelivery_creates_nothing(factory, engine, user):
    assert store_file(factory, user) is not None
    assert store_file(factory, user) is None
    assert count(engine, "channel_message") == 1
    assert count(engine, "capture") == 1
    assert count(engine, "job", "kind = 'ai_extract'") == 1


def test_capture_failure_rolls_the_whole_receipt_back(factory, engine, user, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(store_module, "queue_file_capture", boom)
    with pytest.raises(RuntimeError):
        store_file(factory, user)
    assert count(engine, "channel_message") == 0
    assert count(engine, "job") == 0 and count(engine, "capture") == 0


def test_stale_draft_is_superseded_by_a_new_file(factory, engine, user):
    mid = store_file(factory, user, "old")
    with engine.begin() as c:
        c.execute(
            text(
                "UPDATE capture SET status='awaiting_confirmation',"
                " updated_at = now() - interval '30 days' WHERE message_id = :m"
            ),
            {"m": mid},
        )
    store_file(factory, user, "new")
    assert count(engine, "capture", "status = 'superseded'") == 1


def test_backfill_enqueue_creates_no_capture(factory, engine, user):
    from secondbrain.modules.documents.pages import SqlPageRepo

    doc = make_doc(engine, user)
    SqlPageRepo(factory).enqueue_extract(doc, False)
    assert count(engine, "capture") == 0


# ---- helpers for the wait ------------------------------------------------------------------


def make_doc(engine, user, text_status="pending", deleted=False):
    with engine.begin() as c:
        return c.execute(
            text(
                "INSERT INTO document (user_id, sha256, storage_key, size_bytes, mime,"
                " text_status, deleted_at) VALUES (:u, :h, :k, 1, 'application/pdf', :s,"
                " CASE WHEN :d THEN now() END) RETURNING id"
            ),
            {
                "u": user,
                "h": uuid.uuid4().hex * 2,
                "k": uuid.uuid4().hex,
                "s": text_status,
                "d": deleted,
            },
        ).scalar_one()


def link(engine, message_id, doc_id):
    with engine.begin() as c:
        c.execute(
            text("INSERT INTO message_document (message_id, document_id) VALUES (:m, :d)"),
            {"m": message_id, "d": doc_id},
        )


def add_page(engine, doc_id, no, body):
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO document_page (document_id, page_no, text, method)"
                " VALUES (:d, :n, :t, 'native')"
            ),
            {"d": doc_id, "n": no, "t": body},
        )


def set_job(engine, kind, status, key=None, value=None):
    with engine.begin() as c:
        if key is None:
            c.execute(text("UPDATE job SET status = :s WHERE kind = :k"), {"s": status, "k": kind})
        else:
            c.execute(
                text("UPDATE job SET status = :s WHERE kind = :k AND payload->>:key = :v"),
                {"s": status, "k": kind, "key": key, "v": value},
            )


def add_extract_job(factory, engine, doc_id, status="pending"):
    from secondbrain.modules.jobs.store import enqueue

    with factory.begin() as s:
        enqueue(s, "extract_text", {"document_id": str(doc_id)})
    set_job(engine, "extract_text", status)


def waits(factory, mid) -> bool:
    with SqlCaptureRepo(factory).tx() as tx:
        return tx.file_wait(mid)


@pytest.mark.parametrize(
    ("ingest", "expected"),
    [("pending", True), ("running", True), ("done", False), ("failed", False)],
)
def test_wait_while_ingest_is_live_and_no_link(factory, engine, user, ingest, expected):
    mid = store_file(factory, user)
    set_job(engine, "ingest_file", ingest)
    assert waits(factory, mid) is expected


def test_no_wait_without_ingest_job_or_link(factory, engine, user):
    mid = store_file(factory, user)
    with engine.begin() as c:
        c.execute(text("DELETE FROM job"))
    assert waits(factory, mid) is False


@pytest.mark.parametrize(
    ("text_status", "extract", "expected"),
    [
        ("pending", "pending", True),
        ("pending", "running", True),
        ("pending", "failed", False),
        ("pending", "done", False),
        ("pending", None, False),  # e.g. after mark_retry, before the CLI enqueues
        ("done", "pending", False),
        ("failed", "pending", False),
        ("none", "pending", False),
    ],
)
def test_wait_while_the_linked_document_text_is_coming(
    factory, engine, user, text_status, extract, expected
):
    mid = store_file(factory, user)
    set_job(engine, "ingest_file", "done")
    doc = make_doc(engine, user, text_status)
    link(engine, mid, doc)
    if extract is not None:
        add_extract_job(factory, engine, doc, extract)
    assert waits(factory, mid) is expected


def test_linked_document_with_live_ingest_job_does_not_wait_for_ingest(factory, engine, user):
    mid = store_file(factory, user)  # ingest job still 'pending' (not yet marked done)
    doc = make_doc(engine, user, "done")
    link(engine, mid, doc)
    assert waits(factory, mid) is False


def test_deleted_document_is_not_waited_for(factory, engine, user):
    mid = store_file(factory, user)
    set_job(engine, "ingest_file", "done")
    doc = make_doc(engine, user, "pending", deleted=True)
    link(engine, mid, doc)
    add_extract_job(factory, engine, doc, "pending")
    assert waits(factory, mid) is False


# ---- file marker and pages -----------------------------------------------------------------


def test_file_meta_named_nameless_and_text(factory, engine, user):
    named = store_file(factory, user, "a", name="brief.pdf")
    nameless = store_file(factory, user, "b", name=None)  # marked by its ingest job
    with engine.begin() as c:
        text_msg = c.execute(
            text(
                "INSERT INTO channel_message (user_id, channel, direction, received_at)"
                " VALUES (:u, 'simplex', 'in', now()) RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
    with SqlCaptureRepo(factory).tx() as tx:
        assert tx.file_meta(named).name == "brief.pdf"
        assert tx.file_meta(nameless) is not None and tx.file_meta(nameless).name is None
        assert tx.file_meta(text_msg) is None


def test_file_meta_via_link_only(factory, engine, user):
    with engine.begin() as c:
        mid = c.execute(
            text(
                "INSERT INTO channel_message (user_id, channel, direction, received_at)"
                " VALUES (:u, 'simplex', 'in', now()) RETURNING id"
            ),
            {"u": user},
        ).scalar_one()
    link(engine, mid, make_doc(engine, user, "done"))
    with SqlCaptureRepo(factory).tx() as tx:
        assert tx.file_meta(mid) is not None


def test_document_pages_in_order_only_when_done(factory, engine, user):
    mid = store_file(factory, user)
    doc = make_doc(engine, user, "pending")
    link(engine, mid, doc)
    add_page(engine, doc, 2, "second")
    add_page(engine, doc, 1, "first")
    with SqlCaptureRepo(factory).tx() as tx:
        assert tx.document_pages(mid) == []
    with engine.begin() as c:
        c.execute(text("UPDATE document SET text_status = 'done'"))
    with SqlCaptureRepo(factory).tx() as tx:
        assert tx.document_pages(mid) == ["first", "second"]


# ---- handler and stats on real rows --------------------------------------------------------


def test_handler_waits_then_makes_a_card_from_the_stored_text(factory, engine, user):
    mid = store_file(factory, user)
    client, replies = FakeClient(DENTIST), Replies()
    handler = ExtractHandler(SqlCaptureRepo(factory), client, "m", replies, now=lambda: NOW)
    with engine.connect() as c:
        payload = c.execute(text("SELECT payload FROM job WHERE kind='ai_extract'")).scalar_one()
    with pytest.raises(JobContinue):
        handler(payload)  # ingest job still pending
    set_job(engine, "ingest_file", "done")
    doc = make_doc(engine, user, "done")
    link(engine, mid, doc)
    add_page(engine, doc, 1, "Termin Dienstag 10 Uhr")
    handler(payload)
    assert replies.last.startswith("Draft: Dentist") and "File: scan.pdf" in replies.last


def test_stats_file_captures_and_max_prompt_tokens(factory, engine, user):
    mid = store_file(factory, user)
    client, replies = FakeClient(DENTIST), Replies()
    handler = ExtractHandler(SqlCaptureRepo(factory), client, "m", replies, now=lambda: NOW)
    set_job(engine, "ingest_file", "done")
    doc = make_doc(engine, user, "done")
    link(engine, mid, doc)
    add_page(engine, doc, 1, "Termin Dienstag 10 Uhr")
    with engine.connect() as c:
        payload = c.execute(text("SELECT payload FROM job WHERE kind='ai_extract'")).scalar_one()
    handler(payload)
    s = compute(fetch_rows(factory, None))
    assert s.files == 1 and s.max_prompt_tokens == 100  # FakeClient reports 100
