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
    ):
        assert needle in sql, needle


def test_single_head():
    assert ScriptDirectory.from_config(_cfg()).get_heads() == ["0001_foundation"]
