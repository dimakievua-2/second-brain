"""Scratch-database fixture. Skipped unless SB_TEST_DATABASE_URL or SB_TEST_FROM_ENV=1 is set."""

from __future__ import annotations

import os
import uuid

import pytest
from psycopg import sql
from sqlalchemy.engine import URL, make_url

PREFIX = "sb_test_"


def _admin_url() -> URL | None:
    explicit = os.environ.get("SB_TEST_DATABASE_URL")
    if explicit:
        return make_url(explicit)
    if os.environ.get("SB_TEST_FROM_ENV") == "1":
        from secondbrain.config import load_settings

        return load_settings().database_url(database="postgres")
    return None


def _dsn(url: URL) -> dict:
    return {
        "host": url.host,
        "port": url.port,
        "user": url.username,
        "password": url.password,
        "dbname": url.database,
    }


def pytest_collection_modifyitems(config, items):
    if _admin_url() is None:
        skip = pytest.mark.skip(reason="no test database configured")
        for item in items:
            if "db" in item.keywords:
                item.add_marker(skip)


@pytest.fixture(scope="session")
def scratch_url():
    import psycopg

    admin = _admin_url()
    if admin is None:
        pytest.skip("no test database configured")
    name = PREFIX + uuid.uuid4().hex
    assert name.startswith(PREFIX) and name != "secondbrain"

    with psycopg.connect(**_dsn(admin), autocommit=True) as conn:
        # Sweep leftovers of earlier hard-killed runs (this prefix only).
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s", (PREFIX + "%",)
        ).fetchall()
        for (old,) in rows:
            assert old.startswith(PREFIX)
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(old))
            )
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield admin.set(database=name)
    finally:
        with psycopg.connect(**_dsn(admin), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
