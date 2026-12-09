import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from simplex_fakes import (
    Clock,
    FakeStore,
    FakeTransport,
    contact,
    default_responder,
    event,
    new_items,
    rcv_item,
    snd_item,
    text_msg,
)

from secondbrain.modules.channels.simplex import protocol, service
from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.service import SimplexService

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
MARKER = "SECRET-MARKER-TEXT"


def make(owner="1", contacts=None):
    transport = FakeTransport(default_responder(contacts=contacts))
    store = FakeStore(owner_contact=owner)
    clock = Clock(T0)
    svc = SimplexService(Client(transport), store, clock)
    svc.start()
    return svc, transport, store, clock


def feed(svc, raw):
    svc.handle(protocol.decode_frame(raw))


def sent_texts(transport):
    out = []
    for cmd in transport.cmds("/_send"):
        payload = json.loads(cmd.split(" json ", 1)[1])
        out.append(payload[0]["msgContent"]["text"])
    return out


@pytest.mark.parametrize(
    ("msg", "reply"),
    [
        (text_msg("hello"), "Got it ✓"),
        (text_msg("/ping"), "pong"),
        (text_msg("  /PING "), "pong"),
        ({"type": "image", "text": "", "image": "x"}, "This file type isn't supported yet."),
        ({"type": "voice", "text": ""}, "This file type isn't supported yet."),
        ({"type": "unknownFuture"}, "This file type isn't supported yet."),
    ],
)
def test_owner_reply_rules_and_storage(msg, reply):
    svc, transport, store, _ = make()
    feed(svc, new_items(rcv_item(1, 10, msg)))
    assert sent_texts(transport) == [reply]
    assert len(store.in_rows) == 1 and store.in_rows[0][1] == "10"
    assert [r[1] for r in store.out_rows] == [reply]


def test_non_text_in_row_has_no_text():
    svc, _, store, _ = make()
    feed(svc, new_items(rcv_item(1, 10, {"type": "image", "text": "caption", "image": "x"})))
    assert store.in_rows[0][2] is None


def test_duplicate_delivery_gives_no_second_reply():
    svc, transport, store, _ = make()
    raw = new_items(rcv_item(1, 10, text_msg("hello")))
    feed(svc, raw)
    feed(svc, raw)
    assert len(transport.cmds("/_send")) == 1
    assert len(store.in_rows) == 1 and len(store.out_rows) == 1


def test_own_sent_items_are_ignored_no_loop():
    svc, transport, store, _ = make()
    feed(svc, new_items(snd_item(1, 99, "Got it ✓")))
    assert transport.cmds("/_send") == []
    assert store.in_rows == [] and store.out_rows == []
    assert transport.cmds("/_delete") == []


def test_stranger_message_is_ignored_not_stored_and_contact_deleted_once():
    svc, transport, store, _ = make()
    feed(svc, new_items(rcv_item(2, 50, text_msg("hi"))))
    feed(svc, new_items(rcv_item(2, 51, text_msg("hi again"))))
    assert transport.cmds("/_send") == []
    assert store.in_rows == [] and store.out_rows == []
    assert transport.cmds("/_delete @2 ") == ["/_delete @2 full notify=off"]


def test_contact_request_is_rejected():
    svc, transport, _, _ = make()
    feed(svc, event("receivedContactRequest", contactRequest={"contactRequestId": 7}))
    assert transport.cmds("/_reject") == ["/_reject 7"]


def test_unknown_events_are_ignored():
    svc, transport, store, _ = make()
    n = len(transport.sent_cmds)
    feed(svc, event("somethingFromTheFuture", a=1))
    assert len(transport.sent_cmds) == n and store.in_rows == []


def test_startup_reconciliation_deletes_unknown_contacts_only():
    contacts = [contact(1, 901), contact(2, 902), contact(3, 903)]
    transport = FakeTransport(default_responder(contacts=contacts))
    store = FakeStore(owner_contact="1")
    clock = Clock(T0)
    pid = store.create_pairing("stranger", None, False, T0, timedelta(minutes=10))
    store.mark_invited(pid, "L", "903", T0)  # contact 3 belongs to a pending invitation
    SimplexService(Client(transport), store, clock).start()
    assert transport.cmds("/_delete") == ["/_delete @2 full notify=off"]


# ---- pairing ---------------------------------------------------------------------------------


def request_owner(store, clock, svc, *, name="Test", replace=False):
    pid = store.create_pairing("owner", name, replace, clock(), timedelta(minutes=10))
    svc.tick()
    return pid


def test_pairing_binds_only_the_matching_connection():
    svc, transport, store, clock = make(owner=None)
    pid = request_owner(store, clock, svc)
    row = store.get_pairing(pid)
    assert row.state == "invited" and row.conn_id == "77"
    assert row.invitation_link == "SHORT-LINK-MARKER-2001"
    # someone else connects through a different connection
    feed(svc, event("contactConnected", contact=contact(5, 1234)))
    assert store.owner_contact is None and not svc.paired
    assert transport.cmds("/_delete @5 ") != []
    # the invited one
    feed(svc, event("contactConnected", contact=contact(6, 77)))
    assert store.owner_contact == "6" and svc.paired
    assert store.user_name == "Test"
    done = store.get_pairing(pid)
    assert done.state == "connected" and done.invitation_link is None


def test_connected_contact_without_conn_id_binds_nobody():
    svc, transport, store, clock = make(owner=None)
    request_owner(store, clock, svc)
    feed(svc, event("contactConnected", contact={"contactId": 6}))
    assert store.owner_contact is None
    assert transport.cmds("/_delete @6 ") != []


def test_expired_invitation_binds_nobody():
    svc, _, store, clock = make(owner=None)
    pid = request_owner(store, clock, svc)
    clock.advance(11 * 60)
    feed(svc, event("contactConnected", contact=contact(6, 77)))
    assert store.owner_contact is None
    svc.tick()
    assert store.get_pairing(pid).state == "expired"


def test_pairing_refused_by_adapter_when_already_paired_without_replace():
    svc, transport, store, clock = make(owner="1")
    pid = request_owner(store, clock, svc)  # CLI check bypassed on purpose (race)
    feed(svc, event("contactConnected", contact=contact(6, 77)))
    assert store.owner_contact == "1"
    assert store.get_pairing(pid).state == "failed"
    assert transport.cmds("/_delete @6 ") != []


def test_replace_swaps_owner_and_deletes_old_contact():
    svc, transport, store, clock = make(owner="1")
    request_owner(store, clock, svc, replace=True)
    feed(svc, event("contactConnected", contact=contact(6, 77)))
    assert store.owner_contact == "6"
    assert transport.cmds("/_delete @1 ") != []


def test_stranger_kind_never_touches_owner_and_message_is_ignored():
    svc, transport, store, clock = make(owner="1")
    pid = store.create_pairing("stranger", None, False, clock(), timedelta(minutes=10))
    svc.tick()
    feed(svc, event("contactConnected", contact=contact(8, 77)))
    assert store.owner_contact == "1"
    assert store.get_pairing(pid).state == "connected"
    assert transport.cmds("/_delete @8 ") == []  # still connected until it writes
    feed(svc, new_items(rcv_item(8, 60, text_msg("hello"))))
    assert store.in_rows == [] and transport.cmds("/_send") == []
    assert transport.cmds("/_delete @8 ") != []


def test_owner_deleting_the_chat_clears_the_binding():
    svc, _, store, _ = make(owner="1")
    assert svc.paired
    feed(svc, event("contactDeletedByContact", contact=contact(1, 901)))
    assert store.owner_contact is None and not svc.paired


def test_cancelled_pairing_drops_pending_connection_once():
    svc, transport, store, clock = make(owner=None)
    pid = request_owner(store, clock, svc)
    store.cancel_pairing(pid, clock())
    svc.tick()
    svc.tick()
    assert transport.cmds("/_delete :") == ["/_delete :77 full notify=off"]


def test_failed_invitation_marks_pairing_failed():
    transport = FakeTransport(
        lambda cmd: (
            {"type": "chatCmdError", "chatError": {}}
            if cmd.startswith("/_connect")
            else default_responder()(cmd)
        )
    )
    store, clock = FakeStore(), Clock(T0)
    svc = SimplexService(Client(transport), store, clock)
    svc.start()
    pid = store.create_pairing("owner", "x", False, clock(), timedelta(minutes=10))
    svc.tick()
    assert store.get_pairing(pid).state == "failed"


# ---- logging ---------------------------------------------------------------------------------


def test_logs_hold_no_text_links_or_names(caplog):
    caplog.set_level(logging.DEBUG)
    svc, transport, store, clock = make(owner="1")
    feed(svc, new_items(rcv_item(1, 10, text_msg(MARKER))))
    feed(svc, new_items(rcv_item(2, 11, text_msg(MARKER))))
    store.owner_contact = None
    request_owner(store, clock, svc, name="NAME-MARKER")
    feed(svc, event("contactConnected", contact=contact(6, 77)))
    feed(svc, event("contactDeletedByContact", contact=contact(6, 906)))
    log = caplog.text
    assert log  # something was logged
    for marker in (MARKER, "LINK-MARKER", "NAME-MARKER"):
        assert marker not in log


def test_handler_errors_are_logged_by_class_only(caplog):
    svc, _, store, _ = make()

    def boom(*a, **k):
        raise RuntimeError(f"db says {MARKER}")

    store.insert_in = boom
    feed(svc, new_items(rcv_item(1, 10, text_msg("x"))))
    assert "RuntimeError" in caplog.text and MARKER not in caplog.text


def test_reply_constants():
    assert service.REPLY_TEXT == "Got it ✓"
