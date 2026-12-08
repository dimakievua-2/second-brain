import json

import pytest
from simplex_fakes import contact, event, new_items, rcv_item, snd_item, text_msg

from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.protocol import ProtocolError


def test_command_encoding():
    assert json.loads(protocol.encode_command("7", "/user")) == {"corrId": "7", "cmd": "/user"}
    assert protocol.cmd_connect(1) == "/_connect 1"
    assert protocol.cmd_contacts(1) == "/_contacts 1"
    assert protocol.cmd_delete_contact("5") == "/_delete @5 full notify=off"
    assert protocol.cmd_reject("9") == "/_reject 9"
    cmd = protocol.cmd_send_text("5", 'say "hi" ✓')
    assert cmd.startswith("/_send @5 json ")
    payload = json.loads(cmd.removeprefix("/_send @5 json "))
    assert payload == [{"msgContent": {"type": "text", "text": 'say "hi" ✓'}}]


def test_commands_reject_non_numeric_ids():
    with pytest.raises(ValueError):
        protocol.cmd_delete_contact("5; rm")


def test_decode_response_and_event():
    resp = protocol.decode_frame(json.dumps({"corrId": "3", "resp": {"type": "cmdOk", "x": 1}}))
    assert (resp.corr_id, resp.type) == ("3", "cmdOk")
    ev = protocol.decode_frame(event("contactConnected", contact=contact(4, 8)))
    assert ev.corr_id is None and ev.type == "contactConnected"


@pytest.mark.parametrize("raw", ["not json", "[]", '{"resp": 1}', '{"resp": {"nope": 1}}'])
def test_decode_rejects_garbage(raw):
    with pytest.raises(ProtocolError):
        protocol.decode_frame(raw)


def test_error_frame():
    frame = protocol.decode_frame('{"corrId":"1","resp":{"type":"chatCmdError","chatError":{}}}')
    with pytest.raises(ProtocolError, match="chatCmdError"):
        protocol.check_not_error(frame)


def test_active_user_and_invitation_prefers_short_link():
    f = protocol.decode_frame(event("activeUser", user={"userId": 3, "other": 1}))
    assert protocol.parse_active_user(f) == 3
    inv = protocol.decode_frame(
        event(
            "invitation",
            connLinkInvitation={"connFullLink": "FULL", "connShortLink": "SHORT"},
            connection={"pccConnId": 12},
        )
    )
    assert protocol.parse_invitation(inv) == protocol.Invitation("SHORT", "12")
    no_short = protocol.decode_frame(
        event(
            "invitation", connLinkInvitation={"connFullLink": "FULL"}, connection={"pccConnId": 1}
        )
    )
    assert protocol.parse_invitation(no_short).link == "FULL"


def test_contact_parsers():
    f = protocol.decode_frame(event("contactConnected", contact=contact(4, 8)))
    assert protocol.parse_contact(f) == protocol.ContactRef("4", "8")
    lst = protocol.decode_frame(event("contactsList", contacts=[contact(1, 2), {"contactId": 5}]))
    assert protocol.parse_contacts_list(lst) == [
        protocol.ContactRef("1", "2"),
        protocol.ContactRef("5", None),
    ]
    with pytest.raises(ProtocolError):
        protocol.parse_contact(protocol.decode_frame(event("contactConnected")))


def test_new_items_text_and_other_types():
    frame = protocol.decode_frame(
        new_items(
            rcv_item(1, 10, text_msg("hello"), ts="2026-12-08T10:00:00Z"),
            rcv_item(1, 11, {"type": "image", "text": "", "image": "x"}),
            rcv_item(1, 12, {"type": "somethingNew"}),
        )
    )
    items = protocol.parse_new_items(frame)
    assert [(i.contact_id, i.external_id, i.kind) for i in items] == [
        ("1", "10", "text"),
        ("1", "11", "other"),
        ("1", "12", "other"),
    ]
    assert items[0].text == "hello" and items[0].sent_at is not None
    assert items[1].text is None


def test_own_sent_items_are_dropped():
    frame = protocol.decode_frame(new_items(snd_item(1, 20, "Got it ✓")))
    assert protocol.parse_new_items(frame) == []


def test_non_direct_and_malformed_items_are_dropped():
    group = rcv_item(1, 30, text_msg("x"))
    group["chatInfo"]["type"] = "group"
    bad = rcv_item(1, 31, text_msg("x"))
    del bad["chatItem"]["meta"]["itemId"]
    frame = protocol.decode_frame(new_items(group, bad, "junk", {}))
    assert protocol.parse_new_items(frame) == []
