"""Verify stored documents (the `doc-verify` CLI check)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

from secondbrain.modules.documents.repo import DocumentRepo
from secondbrain.modules.documents.store import FileStore, TamperedDocument


@dataclass(frozen=True)
class VerifyResult:
    document_id: uuid.UUID
    ok: bool
    size: int | None  # recorded size; never a file name


def open_document(repo: DocumentRepo, store: FileStore, document_id: uuid.UUID) -> bytes:
    """The one way to read a document: decrypt to memory and verify, or raise TamperedDocument."""
    doc = repo.get(document_id)
    if doc is None:
        raise TamperedDocument("unknown_document")
    return store.open_document(doc.id, doc.sha256, doc.size_bytes, doc.storage_key)


def verify_documents(
    repo: DocumentRepo,
    store: FileStore,
    ids: list[uuid.UUID],
    on_result: Callable[[VerifyResult], None] | None = None,
) -> list[VerifyResult]:
    results: list[VerifyResult] = []
    for document_id in ids:
        doc = repo.get(document_id)
        try:
            open_document(repo, store, document_id)
            res = VerifyResult(document_id, True, doc.size_bytes if doc else None)
        except TamperedDocument:
            res = VerifyResult(document_id, False, doc.size_bytes if doc else None)
        results.append(res)
        if on_result is not None:
            on_result(res)
    return results
