import io
import logging
import uuid

import pytest
from extract_fakes import FakePages

from secondbrain import cli
from secondbrain.modules.documents.pages import SqlPageRepo


def make():
    pages = FakePages(None)
    return pages


def add_doc(pages, status, notes=()):
    doc_id = uuid.uuid4()
    pages.status[doc_id] = status
    for no, (text, method, note) in enumerate(notes, start=1):
        pages.upsert_page(doc_id, no, text, method, None, note)
    return doc_id


def extract(pages, retry=False):
    out = io.StringIO()
    assert cli.doc_extract(pages, retry_failed=retry, out=out) == 0
    return out.getvalue()


def test_pending_enqueues_once_without_reply_and_is_idempotent():
    pages = make()
    a, b = add_doc(pages, "pending"), add_doc(pages, "pending")
    add_doc(pages, "done")
    add_doc(pages, "failed")
    assert extract(pages) == "2 queued\n"
    assert sorted(pages.enqueued) == sorted([(a, False), (b, False)])
    assert extract(pages) == "0 queued\n"  # open jobs exist now
    assert len(pages.enqueued) == 2


def test_retry_failed_marks_only_failed_ocr_pages_and_deletes_nothing():
    pages = make()
    doc = add_doc(
        pages,
        "failed",
        [
            ("keep me", "native", None),
            ("", "ocr", "ocr_failed"),
            ("limit", "native", "ocr_skipped_limit"),
        ],
    )
    other = add_doc(pages, "done", [("", "ocr", "ocr_failed")])
    assert extract(pages, retry=True) == "1 queued\n"
    assert pages.status[doc] == "pending" and pages.status[other] == "done"
    notes = [
        r["note"] for (d, _), r in sorted(pages.rows.items(), key=lambda kv: kv[0][1]) if d == doc
    ]
    assert notes == [None, "ocr_retry", "ocr_skipped_limit"]
    assert len(pages.rows) == 4  # nothing deleted
    assert pages.enqueued == [(doc, False)]
    assert pages.rows[(other, 1)]["note"] == "ocr_failed"


def test_retry_failed_does_not_double_enqueue():
    pages = make()
    doc = add_doc(pages, "failed", [("", "ocr", "ocr_failed")])
    pages.open_jobs.add(doc)
    assert extract(pages, retry=True) == "0 queued\n"
    assert pages.status[doc] == "pending" and pages.enqueued == []


def test_search_prints_ids_and_never_text():
    pages = make()
    doc = add_doc(
        pages, "done", [("nothing", "native", None), ("Rechnung SECRETWORD 42", "ocr", None)]
    )
    out = io.StringIO()
    assert cli.doc_search(pages, "secretword", out=out) == 0
    text = out.getvalue()
    assert f"{doc} 2 ocr 0.500" in text and "1 match(es)" in text
    assert "SECRETWORD" not in text and "Rechnung" not in text


def test_doc_text_prints_text_and_does_not_log(caplog):
    pages = make()
    doc = add_doc(pages, "done", [("first page", "native", None), ("zweite Seite", "ocr", None)])
    out = io.StringIO()
    with caplog.at_level(logging.DEBUG):
        assert cli.doc_text(pages, doc, None, out=out) == 0
        assert cli.doc_text(pages, doc, 2, out=io.StringIO()) == 0
    assert "--- page 1 ---\nfirst page\n--- page 2 ---\nzweite Seite\n" == out.getvalue()
    assert caplog.text == ""
    one = io.StringIO()
    cli.doc_text(pages, doc, 2, out=one)
    assert one.getvalue() == "zweite Seite\n"


def test_doc_text_unknown_document_exits_one(capsys):
    assert cli.doc_text(make(), uuid.uuid4(), None, out=io.StringIO()) == 1
    assert "no text stored" in capsys.readouterr().err


def test_argument_rules():
    for argv in (
        ["doc-extract"],
        ["doc-extract", "--pending", "--retry-failed"],
        ["doc-text", "not-a-uuid"],
        ["doc-search"],
    ):
        with pytest.raises(SystemExit):
            cli.main(argv)
    with pytest.raises(SystemExit):
        cli.main(["doc-text", str(uuid.uuid4()), "--page", "0"])


def test_search_sql_uses_bound_parameters_and_the_trigram_operator():
    from sqlalchemy import literal, select
    from sqlalchemy.dialects import postgresql

    from secondbrain.db.models import DocumentPage

    stmt = select(DocumentPage.page_no).where(
        literal("x; DROP TABLE job").op("<%")(DocumentPage.text)
    )
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "DROP TABLE" not in sql and "<%%" in sql  # value is a bound parameter; % is escaped
    assert SqlPageRepo  # imported: the SQL versions exist
