"""Database access for document pages: a Protocol (faked in unit tests) and the SQL version.

Nothing here logs. `pages()` and `search()` return text or ids for the CLI only.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import and_, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import ChannelMessage, Document, DocumentPage, Job, MessageDocument
from secondbrain.modules.jobs.store import enqueue

EXTRACT_KIND = "extract_text"
TRIGRAM_THRESHOLD = "0.5"
SEARCH_LIMIT = 20


@dataclass(frozen=True)
class StoredPage:
    page_no: int
    method: str
    note: str | None
    has_text: bool


@dataclass(frozen=True)
class PageCounts:
    with_text: int  # pages with non-empty text
    ocr_with_text: int  # of those, read by OCR
    ocr_failed: int
    skipped_limit: bool  # at least one page kept native text only because of the OCR limit


@dataclass(frozen=True)
class SearchHit:
    document_id: uuid.UUID
    page_no: int
    method: str
    rank: float


class PageRepo(Protocol):
    def get_status(self, document_id: uuid.UUID) -> str | None: ...
    def set_status(self, document_id: uuid.UUID, status: str) -> None: ...
    def stored_pages(self, document_id: uuid.UUID) -> list[StoredPage]: ...
    def upsert_page(
        self,
        document_id: uuid.UUID,
        page_no: int,
        text: str,
        method: str,
        confidence: float | None,
        note: str | None,
    ) -> None: ...
    def counts(self, document_id: uuid.UUID) -> PageCounts: ...
    def first_message_id(self, document_id: uuid.UUID) -> uuid.UUID | None: ...
    def pending_ids(self) -> list[uuid.UUID]: ...
    def failed_ids(self) -> list[uuid.UUID]: ...
    def has_open_extract_job(self, document_id: uuid.UUID) -> bool: ...
    def enqueue_extract(self, document_id: uuid.UUID, notify: bool) -> None: ...
    def mark_retry(self, document_id: uuid.UUID) -> None: ...
    def pages(self, document_id: uuid.UUID, page: int | None = None) -> list[tuple[int, str]]: ...
    def search(self, query: str) -> list[SearchHit]: ...


class SqlPageRepo:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    def get_status(self, document_id: uuid.UUID) -> str | None:
        with self._sf() as s:
            return s.scalar(
                select(Document.text_status).where(
                    Document.id == document_id, Document.deleted_at.is_(None)
                )
            )

    def set_status(self, document_id: uuid.UUID, status: str) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(Document)
                .where(Document.id == document_id)
                .values(text_status=status, updated_at=datetime.now(UTC))
            )

    def stored_pages(self, document_id: uuid.UUID) -> list[StoredPage]:
        with self._sf() as s:
            rows = s.execute(
                select(
                    DocumentPage.page_no,
                    DocumentPage.method,
                    DocumentPage.note,
                    func.length(DocumentPage.text) > 0,
                )
                .where(DocumentPage.document_id == document_id)
                .order_by(DocumentPage.page_no)
            ).all()
            return [StoredPage(r[0], r[1], r[2], bool(r[3])) for r in rows]

    def upsert_page(
        self,
        document_id: uuid.UUID,
        page_no: int,
        text: str,
        method: str,
        confidence: float | None,
        note: str | None,
    ) -> None:
        changing = {
            "text": text,
            "method": method,
            "confidence": confidence,
            "note": note,
            "updated_at": datetime.now(UTC),
        }
        stmt = (
            pg_insert(DocumentPage)
            .values(document_id=document_id, page_no=page_no, **changing)
            .on_conflict_do_update(constraint="uq_document_page_document_id", set_=changing)
        )
        with self._sf.begin() as s:
            s.execute(stmt)

    def counts(self, document_id: uuid.UUID) -> PageCounts:
        p = DocumentPage
        has_text = func.length(p.text) > 0
        with self._sf() as s:
            row = s.execute(
                select(
                    func.count().filter(has_text),
                    func.count().filter(and_(has_text, p.method == "ocr")),
                    func.count().filter(p.note == "ocr_failed"),
                    func.count().filter(p.note == "ocr_skipped_limit"),
                ).where(p.document_id == document_id)
            ).one()
            return PageCounts(row[0], row[1], row[2], row[3] > 0)

    def first_message_id(self, document_id: uuid.UUID) -> uuid.UUID | None:
        with self._sf() as s:
            return s.scalar(
                select(MessageDocument.message_id)
                .join(ChannelMessage, ChannelMessage.id == MessageDocument.message_id)
                .where(MessageDocument.document_id == document_id)
                .order_by(MessageDocument.created_at, MessageDocument.message_id)
                .limit(1)
            )

    def _ids_with_status(self, status: str) -> list[uuid.UUID]:
        with self._sf() as s:
            return list(
                s.scalars(
                    select(Document.id)
                    .where(Document.text_status == status, Document.deleted_at.is_(None))
                    .order_by(Document.created_at)
                )
            )

    def pending_ids(self) -> list[uuid.UUID]:
        return self._ids_with_status("pending")

    def failed_ids(self) -> list[uuid.UUID]:
        return self._ids_with_status("failed")

    def has_open_extract_job(self, document_id: uuid.UUID) -> bool:
        with self._sf() as s:
            return (
                s.scalar(
                    select(Job.id)
                    .where(
                        Job.kind == EXTRACT_KIND,
                        Job.status.in_(("pending", "running")),
                        Job.payload["document_id"].astext == str(document_id),
                    )
                    .limit(1)
                )
                is not None
            )

    def enqueue_extract(self, document_id: uuid.UUID, notify: bool) -> None:
        with self._sf.begin() as s:
            enqueue(s, EXTRACT_KIND, {"document_id": str(document_id), "notify": notify})

    def mark_retry(self, document_id: uuid.UUID) -> None:
        """Failed OCR pages become todo again (nothing is deleted); the document is pending."""
        now = datetime.now(UTC)
        with self._sf.begin() as s:
            s.execute(
                update(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.note == "ocr_failed")
                .values(note="ocr_retry", updated_at=now)
            )
            s.execute(
                update(Document)
                .where(Document.id == document_id)
                .values(text_status="pending", updated_at=now)
            )

    def pages(self, document_id: uuid.UUID, page: int | None = None) -> list[tuple[int, str]]:
        stmt = select(DocumentPage.page_no, DocumentPage.text).where(
            DocumentPage.document_id == document_id
        )
        if page is not None:
            stmt = stmt.where(DocumentPage.page_no == page)
        with self._sf() as s:
            return [(r[0], r[1]) for r in s.execute(stmt.order_by(DocumentPage.page_no)).all()]

    def search(self, query: str) -> list[SearchHit]:
        """Full text first (`simple` config); trigram word similarity only if that finds nothing."""
        live = Document.deleted_at.is_(None)
        with self._sf() as s:
            tsq = func.websearch_to_tsquery("simple", query)
            rank = func.ts_rank(DocumentPage.tsv, tsq)
            rows = s.execute(
                select(DocumentPage.document_id, DocumentPage.page_no, DocumentPage.method, rank)
                .join(Document, Document.id == DocumentPage.document_id)
                .where(live, DocumentPage.tsv.op("@@")(tsq))
                .order_by(rank.desc(), DocumentPage.document_id, DocumentPage.page_no)
                .limit(SEARCH_LIMIT)
            ).all()
            if not rows:
                s.execute(
                    select(
                        func.set_config(
                            "pg_trgm.word_similarity_threshold", TRIGRAM_THRESHOLD, True
                        )
                    )
                )
                sim = func.word_similarity(query, DocumentPage.text)
                rows = s.execute(
                    select(DocumentPage.document_id, DocumentPage.page_no, DocumentPage.method, sim)
                    .join(Document, Document.id == DocumentPage.document_id)
                    .where(live, literal(query).op("<%")(DocumentPage.text))
                    .order_by(sim.desc(), DocumentPage.document_id, DocumentPage.page_no)
                    .limit(SEARCH_LIMIT)
                ).all()
            return [SearchHit(r[0], r[1], r[2], float(r[3])) for r in rows]
