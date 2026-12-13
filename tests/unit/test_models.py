from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import UUID

from secondbrain.db import models  # noqa: F401
from secondbrain.db.base import Base


def test_every_table_has_uuidv7_id():
    assert set(Base.metadata.tables) == {
        "app_user",
        "job",
        "channel_message",
        "simplex_pairing",
        "document",
        "document_page",
        "message_document",
        "capture",
        "ai_execution",
        "event",
        "prep_item",
        "event_document",
        "reminder",
    }
    for table in Base.metadata.tables.values():
        if table.name == "message_document":  # link table: composite key, no id
            assert [c.name for c in table.primary_key.columns] == ["message_id", "document_id"]
            continue
        if table.name == "event_document":
            assert [c.name for c in table.primary_key.columns] == ["event_id", "document_id"]
            continue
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


def test_new_text_columns_are_text():
    from sqlalchemy import Text

    for name in ("channel_message", "simplex_pairing", "document"):
        for col in Base.metadata.tables[name].c:
            if col.type.python_type is str:
                assert isinstance(col.type, Text), f"{name}.{col.name}"


def test_document_columns():
    cols = Base.metadata.tables["document"].c
    for name in ("sha256", "storage_key", "size_bytes", "mime", "original_filename", "deleted_at"):
        assert name in cols
    assert cols.sha256.unique and cols.storage_key.unique
    assert "file_name" in Base.metadata.tables["channel_message"].c


def test_channel_message_is_append_only():
    cols = Base.metadata.tables["channel_message"].c
    assert "updated_at" not in cols
    assert "deleted_at" not in cols
