import io
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[2]


def _cfg(buf=None) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    if buf is not None:
        cfg.output_buffer = buf
    return cfg


def test_offline_sql(monkeypatch):
    for n in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        monkeypatch.delenv(n, raising=False)
    buf = io.StringIO()
    command.upgrade(_cfg(buf), "head", sql=True)
    sql = buf.getvalue()
    for needle in (
        "CREATE EXTENSION IF NOT EXISTS pg_trgm",
        "CREATE TABLE app_user",
        "CREATE TABLE job",
        "uuidv7()",
        "ix_job_status_run_after",
        "'pending','running','done','failed','cancelled'",
        "CREATE TABLE channel_message",
        "uq_channel_message_channel_external_id",
        "CREATE TABLE simplex_pairing",
        "uq_simplex_pairing_kind_active",
        "WHERE state IN ('requested','invited')",
        "CREATE TABLE document",
        "CREATE TABLE message_document",
        "ALTER TABLE channel_message ADD COLUMN file_name TEXT",
        "uq_document_sha256",
        "uq_document_storage_key",
        "ck_document_sha256_hex",
        "ck_channel_message_file_name_len",
        "CREATE TABLE document_page",
        "GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED",
        "uq_document_page_document_id",
        "ck_document_page_note_valid",
        "ix_document_page_tsv",
        "gin_trgm_ops",
        "ix_message_document_document_id",
    ):
        assert needle in sql, needle


def test_single_head():
    assert ScriptDirectory.from_config(_cfg()).get_heads() == ["0005_document_pages"]
