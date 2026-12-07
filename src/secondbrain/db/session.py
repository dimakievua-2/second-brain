"""Engine and connector for FastAPI dependencies."""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache

from sqlalchemy import Connection, Engine, create_engine

from secondbrain.config import get_settings


@lru_cache
def get_engine() -> Engine:
    return create_engine(
        get_settings().database_url(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 2},
    )


def get_connector() -> Callable[[], Connection]:
    """Return a function that opens a connection. Opens nothing and cannot fail itself."""
    return lambda: get_engine().connect()
