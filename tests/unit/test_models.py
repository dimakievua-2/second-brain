from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import UUID

from secondbrain.db import models  # noqa: F401
from secondbrain.db.base import Base


def test_every_table_has_uuidv7_id():
    assert set(Base.metadata.tables) == {"app_user", "job"}
    for table in Base.metadata.tables.values():
        col = table.c.id
        assert isinstance(col.type, UUID)
        assert col.primary_key
        assert "uuidv7()" in str(col.server_default.arg)


def test_datetimes_are_timezone_aware():
    for table in Base.metadata.tables.values():
        for col in table.c:
            if isinstance(col.type, DateTime):
                assert col.type.timezone, f"{table.name}.{col.name}"


def test_soft_delete_only_on_user_data():
    assert "deleted_at" in Base.metadata.tables["app_user"].c
    assert "deleted_at" not in Base.metadata.tables["job"].c
