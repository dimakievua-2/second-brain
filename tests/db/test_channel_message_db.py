"""DB tests for 0002/0003 and the SQL store. Run by the owner (scratch database)."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "unit"))

from simplex_fakes import (  # noqa: E402
    FakeTransport,
    contact,
    default_responder,
    event,
    new_items,
    rcv_item,
    text_msg,
)

from secondbrain.modules.channels.simplex import protocol  # noqa: E402
from secondbrain.modules.channels.simplex.client import Client  # noqa: E402
from secondbrain.modules.channels.simplex.service import SimplexService  # noqa: E402
from secondbrain.modules.channels.simplex.store import PairingInProgress, SqlStore  # noqa: E402

pytestmark = pytest.mark.db


@pytest.fixture
def engine(scratch_url):
    c = Config(str(ROOT / "alembic.ini"))
    c.attributes["url"] = scratch_url
    command.upgrade(c, "head")
    e = create_engine(scratch_url)
    with e.begin() as conn:
        conn.execute(text("TRUNCATE channel_message, simplex_pairing, app_user CASCADE"))
    yield e
    e.dispose()


@pytest.fixture
def store(engine):
    return SqlStore(sessionmaker(engine, expire_on_commit=False))


def _user(engine):
    with engine.begin() as c:
        return c.execute(
            text("INSERT INTO app_user (display_name) VALUES ('x') RETURNING id")
        ).scalar_one()


def _msg(engine, user_id, **kw):
    cols = {"channel": "simplex", "direction": "in", "external_id": None}
    cols.update(kw)
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO channel_message"
                " (user_id, channel, direction, external_id, received_at)"
                " VALUES (:u, :channel, :direction, :external_id, now())"
            ),
            {"u": user_id, **cols},
        )


def test_channel_message_constraints(engine):
    uid = _user(engine)
    _msg(engine, uid, external_id="1")
    _msg(engine, uid, external_id=None)
    _msg(engine, uid, external_id=None)  # NULL external ids may repeat
    _msg(engine, uid, external_id="1", channel="web")  # same id, other channel
    for bad in (
        {"external_id": "1"},  # duplicate (simplex, 1)
        {"channel": "fax"},
        {"direction": "sideways"},
    ):
        with pytest.raises(IntegrityError):
            _msg(engine, uid, **bad)
    with pytest.raises(IntegrityError):
        _msg(engine, "00000000-0000-0000-0000-000000000000")  # FK


def test_pairing_partial_unique_index(engine, store):
    now = datetime.now(UTC)
    first = store.create_pairing("owner", "n", False, now, timedelta(minutes=10))
    with pytest.raises(PairingInProgress):
        store.create_pairing("owner", "n", False, now, timedelta(minutes=10))
    store.create_pairing("stranger", None, False, now, timedelta(minutes=10))  # other kind is fine
    store.cancel_pairing(first, now)
    store.create_pairing("owner", "n", False, now, timedelta(minutes=10))  # slot free again


def test_stale_pairing_is_expired_on_create(engine, store):
    past = datetime.now(UTC) - timedelta(hours=1)
    old = store.create_pairing("owner", "n", False, past, timedelta(minutes=10))
    store.create_pairing("owner", "n", False, datetime.now(UTC), timedelta(minutes=10))
    assert store.get_pairing(old).state == "expired"


def test_store_and_reply_with_fake_transport(engine, store):
    transport = FakeTransport(default_responder())
    svc = SimplexService(Client(transport), store)
    svc.start()
    now = datetime.now(UTC)
    store.create_pairing("owner", "Tester", False, now, timedelta(minutes=10))
    svc.tick()
    svc.handle(protocol.decode_frame(event("contactConnected", contact=contact(6, 77))))
    assert store.owner_contact_id() == "6" and svc.paired

    raw = new_items(rcv_item(6, 10, text_msg("hello")))
    svc.handle(protocol.decode_frame(raw))
    svc.handle(protocol.decode_frame(raw))  # redelivery
    svc.handle(protocol.decode_frame(new_items(rcv_item(9, 11, text_msg("intruder")))))
    with engine.connect() as c:
        rows = c.execute(
            text("SELECT direction, count(*) FROM channel_message GROUP BY 1 ORDER BY 1")
        ).all()
    assert [tuple(r) for r in rows] == [("in", 1), ("out", 1)]
    assert len(transport.cmds("/_send")) == 1
    assert transport.cmds("/_delete @9 ")

    svc.handle(protocol.decode_frame(event("contactDeletedByContact", contact=contact(6, 906))))
    assert store.owner_contact_id() is None


def test_bind_owner_refuses_second_owner_without_replace(engine, store):
    assert store.bind_owner("1", "A", False) == (True, None)
    assert store.bind_owner("2", "B", False) == (False, None)
    assert store.bind_owner("2", "B", True) == (True, "1")
    assert store.owner_contact_id() == "2"
