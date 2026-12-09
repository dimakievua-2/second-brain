from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from secondbrain.db import models  # noqa: F401
from secondbrain.db.base import Base

pytestmark = pytest.mark.db

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cfg(scratch_url):
    c = Config(str(ROOT / "alembic.ini"))
    c.attributes["url"] = scratch_url  # never via the process environment
    return c


@pytest.fixture
def engine(scratch_url):
    e = create_engine(scratch_url)
    yield e
    e.dispose()


def test_up_down_up(cfg, engine):
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    with engine.connect() as c:
        tables = set(
            c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")).scalars()
        )
        assert tables == {"alembic_version"}
    command.upgrade(cfg, "head")


def test_0004_down_and_up_again(cfg, engine):
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0003_simplex_pairing")
    with engine.connect() as c:
        tables = set(
            c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")).scalars()
        )
        cols = set(
            c.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='channel_message'"
                )
            ).scalars()
        )
    assert "document" not in tables and "message_document" not in tables
    assert "file_name" not in cols
    command.upgrade(cfg, "head")


def test_defaults_and_check(cfg, engine):
    command.upgrade(cfg, "head")
    with engine.begin() as c:
        row = c.execute(
            text("INSERT INTO app_user (display_name) VALUES ('x') RETURNING id, created_at")
        ).one()
        assert row.id.version == 7
        assert abs(row.created_at - datetime.now(UTC)) < timedelta(seconds=30)
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(text("INSERT INTO job (kind, status) VALUES ('k', 'bogus')"))


def test_models_match_migration(cfg, engine):
    command.upgrade(cfg, "head")
    with engine.connect() as c:
        diff = compare_metadata(
            MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata
        )
    assert diff == []
