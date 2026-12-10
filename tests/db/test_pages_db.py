"""DB tests for 0005 (document_page), page storage, search, claim priority and extract end to end.

Run by the owner (scratch database). The end-to-end test needs poppler and tesseract (in the image)
and is skipped without them.
"""

import os
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from doc_fakes import FakeCrypto  # noqa: E402

from secondbrain.db.models import Document, DocumentPage, Job  # noqa: E402
from secondbrain.modules.channels.simplex.store import SqlStore  # noqa: E402
from secondbrain.modules.documents.extract import ExtractHandler  # noqa: E402
from secondbrain.modules.documents.pages import SqlPageRepo  # noqa: E402
from secondbrain.modules.documents.repo import SqlDocumentRepo  # noqa: E402
from secondbrain.modules.documents.store import FileStore, hash_stream  # noqa: E402
from secondbrain.modules.documents.tools import Tools  # noqa: E402
from secondbrain.modules.jobs.registry import JobContinue  # noqa: E402
from secondbrain.modules.jobs.store import SqlJobStore, enqueue  # noqa: E402

pytestmark = pytest.mark.db


def make_pdf(sentence: str, size: int) -> bytes:
    """Hand-written one-page PDF without an xref table (poppler rebuilds it)."""
    stream = b"BT /F1 %d Tf 20 100 Td (%s) Tj ET" % (size, sentence.encode("ascii"))
    return (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
        + b"4 0 obj<</Length %d>>stream\n" % len(stream)
        + stream
        + b"\nendstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"trailer<</Root 1 0 R/Size 6>>\n%%EOF\n"
    )


# 36 non-whitespace characters: above the native-text threshold (25) in `needs_ocr()`.
# At 20 pt the line is about 400 pt wide and fits the 612 pt page.
TEXT_PDF = make_pdf("Invoice number 4711 was paid in full on time", 20)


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
        conn.execute(
            text(
                "TRUNCATE document_page, message_document, document, channel_message, job, "
                "app_user CASCADE"
            )
        )
    yield e
    e.dispose()


@pytest.fixture
def sf(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def user_id(engine):
    with engine.begin() as c:
        return c.execute(
            text(
                "INSERT INTO app_user (display_name, simplex_contact_id) "
                "VALUES ('x', '1') RETURNING id"
            )
        ).scalar_one()


def new_document(sf, user_id, sha, mime="application/pdf", ext="1"):
    store = SqlStore(sf)
    repo = SqlDocumentRepo(sf)
    mid = store.insert_file_message(user_id, ext, None, "f.pdf", datetime.now(UTC), f"{ext}.part")
    return mid, repo.record(repo.get_message(mid), sha, f"key-{sha[:8]}", 10, mime)


# ---- migration ----------------------------------------------------------------------------------


def test_0005_down_and_up_again(cfg, engine):
    command.downgrade(cfg, "0004_documents")
    with engine.connect() as c:
        tables = set(c.execute(text("SELECT tablename FROM pg_tables")).scalars())
        indexes = set(c.execute(text("SELECT indexname FROM pg_indexes")).scalars())
    assert "document_page" not in tables
    assert "ix_message_document_document_id" not in indexes
    command.upgrade(cfg, "head")
    with engine.connect() as c:
        indexes = set(c.execute(text("SELECT indexname FROM pg_indexes")).scalars())
    assert {
        "ix_document_page_tsv",
        "ix_document_page_text_trgm",
        "ix_message_document_document_id",
    } <= indexes


def test_both_gin_indexes_use_the_right_operator_class(engine):
    with engine.connect() as c:
        defs = dict(c.execute(text("SELECT indexname, indexdef FROM pg_indexes")).all())
    assert "USING gin (tsv)" in defs["ix_document_page_tsv"]
    assert "gin_trgm_ops" in defs["ix_document_page_text_trgm"]


# ---- table rules --------------------------------------------------------------------------------


def add_page(conn, doc_id, no=1, body="hello", method="native", conf=None, note=None):
    conn.execute(
        text(
            "INSERT INTO document_page (document_id, page_no, text, method, confidence, note) "
            "VALUES (:d, :n, :t, :m, :c, :note)"
        ),
        {"d": doc_id, "n": no, "t": body, "m": method, "c": conf, "note": note},
    )


def test_unique_page_and_checks(engine, sf, user_id):
    _, rec = new_document(sf, user_id, "a" * 64)
    doc_id = rec.doc.id
    with engine.begin() as c:
        add_page(c, doc_id)
    bad = [
        {"no": 1},  # duplicate (document_id, page_no)
        {"no": 0},
        {"no": 2, "method": "scan"},
        {"no": 2, "method": "ocr", "conf": 101},
        {"no": 2, "method": "ocr", "conf": -1},
        {"no": 2, "method": "native", "conf": 50},  # confidence is for OCR only
        {"no": 2, "note": "free text"},
    ]
    for kw in bad:
        with pytest.raises(IntegrityError):
            with engine.begin() as c:
                add_page(c, doc_id, **kw)
    with engine.begin() as c:
        add_page(c, doc_id, 2, "", "ocr", None, "ocr_failed")
        add_page(c, doc_id, 3, "x", "ocr", 87.5, None)


def test_tsv_is_generated_and_search_finds_de_uk_en(sf, user_id, engine):
    repo = SqlPageRepo(sf)
    _, rec = new_document(sf, user_id, "b" * 64)
    doc_id = rec.doc.id
    repo.upsert_page(doc_id, 1, "Die Rechnung über Müller GmbH", "native", None, None)
    repo.upsert_page(doc_id, 2, "Квитанція про оплату комунальних послуг", "ocr", 91.0, None)
    repo.upsert_page(doc_id, 3, "Insurance policy number 12345", "native", None, None)
    with sf() as s:
        assert s.scalar(select(DocumentPage.tsv).where(DocumentPage.page_no == 3)).startswith("'")
    for query, page in (("Rechnung", 1), ("Квитанція", 2), ("insurance", 3)):
        hits = repo.search(query)
        assert [(h.document_id, h.page_no) for h in hits] == [(doc_id, page)], query
    assert repo.search("nonexistentword") == []
    # no FTS hit (misspelled): the trigram fallback finds it
    assert [h.page_no for h in repo.search("Insurence")] == [3]
    # an upsert replaces the page and the generated column follows
    repo.upsert_page(doc_id, 3, "something else entirely", "native", None, None)
    assert repo.search("insurance") == []
    assert [h.page_no for h in repo.search("entirely")] == [3]


def test_search_skips_soft_deleted_documents(sf, user_id, engine):
    repo = SqlPageRepo(sf)
    _, rec = new_document(sf, user_id, "c" * 64)
    repo.upsert_page(rec.doc.id, 1, "findable word", "native", None, None)
    assert len(repo.search("findable")) == 1
    with engine.begin() as c:
        c.execute(text("UPDATE document SET deleted_at = now()"))
    assert repo.search("findable") == []


def test_page_repo_counts_retry_and_first_message(sf, user_id, engine):
    repo = SqlPageRepo(sf)
    first, rec = new_document(sf, user_id, "d" * 64, ext="1")
    doc_id = rec.doc.id
    second = SqlStore(sf).insert_file_message(user_id, "2", None, "g.pdf", datetime.now(UTC), "2.p")
    SqlDocumentRepo(sf).record(SqlDocumentRepo(sf).get_message(second), "d" * 64, "k", 10, "x")
    assert repo.first_message_id(doc_id) == first
    repo.upsert_page(doc_id, 1, "text", "native", None, None)
    repo.upsert_page(doc_id, 2, "", "ocr", None, "ocr_failed")
    repo.upsert_page(doc_id, 3, "ocr words", "ocr", 80.0, None)
    repo.upsert_page(doc_id, 4, "short", "native", None, "ocr_skipped_limit")
    c = repo.counts(doc_id)
    assert (c.with_text, c.ocr_with_text, c.ocr_failed, c.skipped_limit) == (3, 1, 1, True)
    assert [(p.page_no, p.has_text) for p in repo.stored_pages(doc_id)] == [
        (1, True), (2, False), (3, True), (4, True),
    ]  # fmt: skip
    repo.set_status(doc_id, "failed")
    assert repo.failed_ids() == [doc_id]
    repo.mark_retry(doc_id)
    assert repo.get_status(doc_id) == "pending" and repo.pending_ids() == [doc_id]
    assert [p.note for p in repo.stored_pages(doc_id)] == [
        None,
        "ocr_retry",
        None,
        "ocr_skipped_limit",
    ]
    assert len(repo.pages(doc_id)) == 4 and repo.pages(doc_id, 3) == [(3, "ocr words")]


# ---- jobs ---------------------------------------------------------------------------------------


def test_record_enqueues_extract_once_for_a_new_document_only(sf, user_id):
    mid1, rec = new_document(sf, user_id, "e" * 64, ext="1")
    assert rec.doc_new
    store = SqlStore(sf)
    mid2 = store.insert_file_message(user_id, "2", None, "h.pdf", datetime.now(UTC), "2.part")
    again = SqlDocumentRepo(sf).record(SqlDocumentRepo(sf).get_message(mid2), "e" * 64, "k", 1, "x")
    assert not again.doc_new
    with sf() as s:
        jobs = s.scalars(select(Job).where(Job.kind == "extract_text")).all()
    assert len(jobs) == 1 and jobs[0].payload == {"document_id": str(rec.doc.id)}
    assert SqlPageRepo(sf).has_open_extract_job(rec.doc.id)


def test_enqueue_extract_and_open_job_check(sf, user_id):
    repo = SqlPageRepo(sf)
    doc_id = uuid.uuid4()
    assert not repo.has_open_extract_job(doc_id)
    repo.enqueue_extract(doc_id, notify=False)
    assert repo.has_open_extract_job(doc_id)
    with sf() as s:
        job = s.scalars(select(Job).where(Job.kind == "extract_text")).one()
    assert job.payload == {"document_id": str(doc_id), "notify": False}


def test_claim_priority_ingest_first_unknown_last_then_age(sf, engine):
    now = datetime.now(UTC)
    with sf.begin() as s:
        a = enqueue(s, "other", {})
        b = enqueue(s, "extract_text", {})
        c = enqueue(s, "extract_text", {})
        d = enqueue(s, "ingest_file", {})
        for job_id, age in ((a, 400), (b, 300), (c, 200), (d, 100)):
            s.execute(
                text("UPDATE job SET run_after = :t WHERE id = :i"),
                {"t": now - timedelta(seconds=age), "i": job_id},
            )
    js = SqlJobStore(sf)
    assert [js.claim(now).id for _ in range(4)] == [d, b, c, a]
    assert js.claim(now) is None


def test_defer_gives_the_attempt_back_and_is_due_at_once(sf):
    with sf.begin() as s:
        job_id = enqueue(s, "extract_text", {})
    js = SqlJobStore(sf)
    now = datetime.now(UTC)
    assert js.claim(now).attempts == 1
    js.defer(job_id, now)
    with sf() as s:
        j = s.get(Job, job_id)
        assert (j.status, j.attempts, j.last_error, j.locked_at) == ("pending", 0, None, None)
    assert js.claim(now).attempts == 1
    js.defer(job_id, now)
    js.defer(job_id, now)  # never below zero
    with sf() as s:
        assert s.get(Job, job_id).attempts == 0


# ---- end to end with the real tools -------------------------------------------------------------

REAL = shutil.which("pdftotext") and shutil.which("pdftoppm") and shutil.which("tesseract")


@pytest.mark.skipif(not REAL, reason="poppler / tesseract not installed")
def test_extract_end_to_end_native_pdf_and_ocr_image(sf, user_id, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    crypto = FakeCrypto()
    store = FileStore(tmp_path / "files", bytes(range(32)), crypto)
    replies = []

    # a scan: render the text PDF to a PNG and store that as a photo
    render = tmp_path / "render"
    render.mkdir()
    (render / "doc.pdf").write_bytes(TEXT_PDF)
    subprocess.run(
        ["pdftoppm", "-r", "200", "-gray", "-png", "-singlefile", "doc.pdf", "scan"],
        cwd=render,
        env={**os.environ, "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "cache")},
        check=True,
        timeout=60,
    )
    png = (render / "scan.png").read_bytes()

    ids = {}
    for name, data, mime, ext in (
        ("pdf", TEXT_PDF, "application/pdf", "1"),
        ("png", png, "image/png", "2"),
    ):
        src = tmp_path / f"{name}.bin"
        src.write_bytes(data)
        with open(src, "rb") as fh:
            sha, size = hash_stream(fh)
        stored = store.put(src, sha, size)
        mid = SqlStore(sf).insert_file_message(
            user_id, ext, None, "f", datetime.now(UTC), f"{ext}.part"
        )
        repo = SqlDocumentRepo(sf)
        rec = repo.record(repo.get_message(mid), sha, stored.storage_key, size, mime)
        ids[name] = (rec.doc.id, mid)

    handler = ExtractHandler(
        SqlDocumentRepo(sf),
        SqlPageRepo(sf),
        store,
        Tools(1536, "eng"),
        lambda m, t: replies.append((m, t)),
        work_dir=work,
        slice_seconds=100_000,
    )
    for name in ("pdf", "png"):
        try:
            handler({"document_id": str(ids[name][0]), "notify": True})
        except JobContinue:
            pytest.fail("no slice expected")
    pages = SqlPageRepo(sf)
    native = pages.stored_pages(ids["pdf"][0])
    assert [(p.page_no, p.method) for p in native] == [(1, "native")]
    ocr = pages.stored_pages(ids["png"][0])
    assert [(p.page_no, p.method) for p in ocr] == [(1, "ocr")]
    assert "4711" in pages.pages(ids["pdf"][0])[0][1]
    assert "4711" in pages.pages(ids["png"][0])[0][1]
    with sf() as s:
        statuses = {d.id: d.text_status for d in s.scalars(select(Document))}
    assert set(statuses.values()) == {"done"}
    assert (ids["pdf"][1], "Text ready ✓ 1 page (0 by OCR)") in replies
    assert (ids["png"][1], "Text ready ✓ 1 page (1 by OCR)") in replies
    assert list(work.iterdir()) == []


@pytest.mark.skipif(not REAL, reason="poppler / tesseract not installed")
def test_extract_short_native_text_goes_to_ocr(sf, user_id, tmp_path):
    """A PDF whose text layer is below `text_min_chars` (25) is OCRed (T-013 D-B, T-014 D-E)."""
    work = tmp_path / "work"
    work.mkdir()
    store = FileStore(tmp_path / "files", bytes(range(32)), FakeCrypto())
    replies = []
    # 8 non-whitespace characters; large type so Tesseract reads it at once
    short_pdf = make_pdf("Paid 4711", 40)
    src = tmp_path / "short.bin"
    src.write_bytes(short_pdf)
    with open(src, "rb") as fh:
        sha, size = hash_stream(fh)
    stored = store.put(src, sha, size)
    mid = SqlStore(sf).insert_file_message(user_id, "1", None, "f", datetime.now(UTC), "1.part")
    repo = SqlDocumentRepo(sf)
    rec = repo.record(repo.get_message(mid), sha, stored.storage_key, size, "application/pdf")
    doc_id = rec.doc.id

    handler = ExtractHandler(
        SqlDocumentRepo(sf),
        SqlPageRepo(sf),
        store,
        Tools(1536, "eng"),
        lambda m, t: replies.append((m, t)),
        work_dir=work,
        slice_seconds=100_000,
    )
    try:
        handler({"document_id": str(doc_id), "notify": True})
    except JobContinue:
        pytest.fail("no slice expected")
    pages = SqlPageRepo(sf)
    assert [(p.page_no, p.method) for p in pages.stored_pages(doc_id)] == [(1, "ocr")]
    # OCR of a short line may split the digits (e.g. "4/711"); compare letters and digits only
    assert "4711" in "".join(c for c in pages.pages(doc_id)[0][1] if c.isalnum())
    assert (mid, "Text ready ✓ 1 page (1 by OCR)") in replies
    assert list(work.iterdir()) == []
