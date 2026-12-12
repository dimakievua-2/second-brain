"""The new SQL of the file flow compiles for PostgreSQL (the DB lane runs it for real)."""

from __future__ import annotations

import uuid

from sqlalchemy.dialects import postgresql

from secondbrain.modules.capture.repo import SqlCaptureTx
from secondbrain.modules.capture.stats import fetch_rows


class RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def _take(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))

    def scalar(self, stmt):
        self._take(stmt)
        return None

    def scalars(self, stmt):
        self._take(stmt)
        return self

    def all(self):
        return []


def test_file_queries_compile():
    s = RecordingSession()
    tx = SqlCaptureTx(s)  # type: ignore[arg-type]
    mid = uuid.uuid4()
    assert tx.file_meta(mid) is None
    assert tx.file_wait(mid) is False
    assert tx.document_pages(mid) == []
    joined = "\n".join(s.statements)
    for kind in ("ingest_file", "extract_text"):
        assert "job.kind" in joined and kind not in joined  # kinds are bound parameters
    assert "message_document" in joined and "document_page" in joined
    assert "text_status" in joined


def test_stats_query_compiles():
    class Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        statements: list[str] = []

        def execute(self, stmt):
            self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
            return self

        def all(self):
            return []

    f = Factory()
    assert fetch_rows(f, None) == []  # type: ignore[arg-type]
    sql = f.statements[0]
    assert "max(ai_execution.prompt_tokens) FILTER" in sql
    assert "channel_message.file_name IS NOT NULL" in sql
