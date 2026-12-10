"""Database access for documents: a Protocol (faked in unit tests) and the SQLAlchemy version."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import ChannelMessage, Document, MessageDocument
from secondbrain.modules.jobs.store import enqueue


@dataclass(frozen=True)
class MessageInfo:
    id: uuid.UUID
    user_id: uuid.UUID
    file_name: str | None


@dataclass(frozen=True)
class DocInfo:
    id: uuid.UUID
    sha256: str
    storage_key: str
    size_bytes: int
    mime: str
    created_at: datetime


@dataclass(frozen=True)
class Recorded:
    doc: DocInfo
    doc_new: bool  # this call created the document row
    link_new: bool  # this call created the message-document link


class DocumentRepo(Protocol):
    def get_message(self, message_id: uuid.UUID) -> MessageInfo | None: ...
    def has_link(self, message_id: uuid.UUID) -> bool: ...
    def find_by_sha(self, sha256: str) -> DocInfo | None: ...
    def record(
        self,
        message: MessageInfo,
        sha256: str,
        storage_key: str,
        size_bytes: int,
        mime: str,
    ) -> Recorded: ...
    def get(self, document_id: uuid.UUID) -> DocInfo | None: ...
    def list_ids(self) -> list[uuid.UUID]: ...


def _info(d: Document) -> DocInfo:
    return DocInfo(d.id, d.sha256, d.storage_key, d.size_bytes, d.mime, d.created_at)


class SqlDocumentRepo:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    def get_message(self, message_id: uuid.UUID) -> MessageInfo | None:
        with self._sf() as s:
            m = s.get(ChannelMessage, message_id)
            return MessageInfo(m.id, m.user_id, m.file_name) if m else None

    def has_link(self, message_id: uuid.UUID) -> bool:
        with self._sf() as s:
            return (
                s.scalar(
                    select(MessageDocument.message_id).where(
                        MessageDocument.message_id == message_id
                    )
                )
                is not None
            )

    def find_by_sha(self, sha256: str) -> DocInfo | None:
        with self._sf() as s:
            d = s.scalars(select(Document).where(Document.sha256 == sha256)).first()
            return _info(d) if d else None

    def record(
        self,
        message: MessageInfo,
        sha256: str,
        storage_key: str,
        size_bytes: int,
        mime: str,
    ) -> Recorded:
        """Insert the document (first save wins, incl. the file name) and the link, idempotently."""
        with self._sf.begin() as s:
            new_id = s.execute(
                pg_insert(Document)
                .values(
                    user_id=message.user_id,
                    sha256=sha256,
                    storage_key=storage_key,
                    size_bytes=size_bytes,
                    mime=mime,
                    original_filename=message.file_name,
                )
                .on_conflict_do_nothing(index_elements=["sha256"])
                .returning(Document.id)
            ).scalar_one_or_none()
            doc = s.scalars(select(Document).where(Document.sha256 == sha256)).one()
            if new_id is not None:  # same transaction: no document without its text job
                enqueue(s, "extract_text", {"document_id": str(new_id)})
            link_id = s.execute(
                pg_insert(MessageDocument)
                .values(message_id=message.id, document_id=doc.id)
                .on_conflict_do_nothing()
                .returning(MessageDocument.message_id)
            ).scalar_one_or_none()
            return Recorded(_info(doc), new_id is not None, link_id is not None)

    def get(self, document_id: uuid.UUID) -> DocInfo | None:
        with self._sf() as s:
            d = s.get(Document, document_id)
            return _info(d) if d and d.deleted_at is None else None

    def list_ids(self) -> list[uuid.UUID]:
        with self._sf() as s:
            return list(
                s.scalars(
                    select(Document.id)
                    .where(Document.deleted_at.is_(None))
                    .order_by(Document.created_at)
                )
            )
