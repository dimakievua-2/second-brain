import json
import logging
import queue
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from simplex_fakes import (
    Clock,
    FakeStore,
    FakeTransport,
    default_responder,
    event,
    file_event,
    file_msg,
    new_items,
    rcv_item,
    with_file,
)

from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.service import SimplexService
from secondbrain.modules.documents import inbox as ib

T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
MARK = "MARKER-CAPTION-TEXT"
NAME_MARK = "MARKER-FILE-NAME"


class Env:
    def __init__(self, tmp_path, responder=None, files_dir="/inbox", approve_relays=True):
        self.inbox = tmp_path / "inbox"
        self.inbox.mkdir()
        self.transport = FakeTransport(responder or default_responder())
        self.store = FakeStore(owner_contact="1")
        self.clock = Clock(T0)
        self.outbox: queue.Queue = queue.Queue()
        self.svc = SimplexService(
            Client(self.transport),
            self.store,
            self.clock,
            inbox_dir=self.inbox,
            files_dir=files_dir,
            approve_relays=approve_relays,
            outbox=self.outbox,
        )
        self.svc.start()

    def feed(self, raw):
        self.svc.handle(protocol.decode_frame(raw))

    def sent(self):
        return [
            json.loads(c.split(" json ", 1)[1])[0]["msgContent"]["text"]
            for c in self.transport.cmds("/_send")
        ]

    def offer(self, contact=1, item=10, file_id=5, name="a.pdf", size=1000, caption=""):
        msg = file_msg(caption)
        self.feed(new_items(with_file(rcv_item(contact, item, msg), file_id, name, size)))

    def receive_cmds(self):
        return self.transport.cmds("/freceive")


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def cmd_path(env, n=0):
    """The absolute CLI-side path in the n-th /freceive command."""
    return env.receive_cmds()[n].split(" encrypt=off ", 1)[1]


def chat_error(error_type="fileNotApproved", file_id=5, **extra):
    err = {"type": error_type, **({"fileId": file_id} if file_id is not None else {}), **extra}
    return event("chatError", chatError={"type": "errorAgent", "errorType": err})


def accepted_path(env, n=0):
    """Just the `<uuid>.part` name of that path."""
    return cmd_path(env, n).rsplit("/", 1)[1]


def test_offer_is_accepted_with_our_own_name_in_the_inbox(env):
    env.offer(name="../../etc/passwd")
    assert len(env.receive_cmds()) == 1
    cmd = env.receive_cmds()[0]
    assert cmd.startswith("/freceive 5 approved_relays=on encrypt=off /inbox/")
    path = cmd_path(env)
    # absolute, as the CLI container sees the inbox; the name is ours
    assert path.startswith("/inbox/") and ib.valid_inbox_name(path.removeprefix("/inbox/"))
    assert "passwd" not in cmd and "etc" not in cmd
    assert env.store.in_rows == []  # the message row comes at completion
    assert env.sent() == []


def test_files_dir_setting_changes_the_command(tmp_path):
    e = Env(tmp_path, files_dir="/x/in/")
    e.offer()
    assert cmd_path(e).startswith("/x/in/") and "//" not in cmd_path(e)
    name = accepted_path(e)
    (e.inbox / name).write_bytes(b"%PDF-1.7")
    e.feed(file_event("rcvFileComplete", 1, 10, 5, "a.pdf", 8, "/x/in/" + name))
    assert len(e.store.file_messages) == 1


def test_completion_under_the_inbox_dir_is_accepted(env):
    env.offer()
    name = accepted_path(env)
    (env.inbox / name).write_bytes(b"%PDF-1.7")
    env.feed(file_event("rcvFileComplete", 1, 10, 5, "a.pdf", 8, "/inbox/" + name))
    assert len(env.store.file_messages) == 1


@pytest.mark.parametrize("folder", ["/data", "/other", "/inbox/sub", "/inbox/.tmp", "/"])
def test_completion_in_another_absolute_dir_is_refused(env, folder):
    env.offer()
    name = accepted_path(env)
    (env.inbox / name).write_bytes(b"%PDF-1.7")
    env.feed(file_event("rcvFileComplete", 1, 10, 5, "a.pdf", 8, folder.rstrip("/") + "/" + name))
    assert env.store.file_messages == {}
    assert env.sent() == ["Couldn't receive the file, please send it again."]
    assert not (env.inbox / name).exists()  # our pending name is cleaned up
    assert env.svc._pending == {}


def test_offer_twice_is_accepted_once(env):
    env.offer()
    env.offer()
    assert len(env.receive_cmds()) == 1


def test_oversize_offer_is_never_received_and_answered(env):
    env.offer(size=ib.MAX_FILE_BYTES + 1)
    assert env.receive_cmds() == []
    assert env.sent() == ["This file is too big (50 MB max)."]
    assert len(env.store.in_rows) == 1


def test_exactly_max_size_is_accepted(env):
    env.offer(size=ib.MAX_FILE_BYTES)
    assert len(env.receive_cmds()) == 1


def test_unknown_size_is_not_received(env):
    msg = file_msg()
    item = rcv_item(1, 10, msg)
    item["chatItem"]["file"] = {"fileId": 5, "fileName": "a.pdf"}
    env.feed(new_items(item))
    assert env.receive_cmds() == []
    assert env.sent() == ["Couldn't receive the file, please send it again."]


def test_stranger_offer_is_ignored_and_contact_deleted(env):
    env.offer(contact=2)
    assert env.receive_cmds() == []
    assert env.transport.cmds("/_delete @2 ") == ["/_delete @2 full notify=off"]
    assert env.store.in_rows == [] and env.sent() == []


def test_stranger_file_event_is_ignored(env):
    env.feed(file_event("rcvFileComplete", 2, 11, 6, "x.pdf", 10, str(env.inbox / "x.pdf")))
    assert env.store.file_messages == {} and env.sent() == []


def test_completion_stores_message_with_caption_and_sanitised_name_and_enqueues(env):
    env.offer(caption=MARK, name=NAME_MARK + ".pdf")
    path = accepted_path(env)
    (env.inbox / path).write_bytes(b"%PDF-1.7")
    msg = with_file(rcv_item(1, 10, file_msg(MARK)), 5, "dir/\x07" + NAME_MARK + ".pdf", 8, path)
    env.feed(event("rcvFileComplete", chatItem=msg))
    assert len(env.store.file_messages) == 1
    ((mid, row),) = env.store.file_messages.items()
    assert row["caption"] == MARK
    assert row["file_name"] == "dir" + NAME_MARK + ".pdf"  # separators and control chars stripped
    assert env.store.jobs == [
        ("ingest_file", {"message_id": str(mid), "inbox_name": row["inbox_name"]})
    ]
    payload = json.dumps(env.store.jobs)
    assert MARK not in payload and NAME_MARK not in payload  # ids only
    assert (env.inbox / row["inbox_name"]).exists()
    assert env.sent() == []  # the job answers, not the adapter


def test_completion_reported_under_the_cli_mount_point_is_found_in_our_inbox(env):
    # The CLI container mounts the inbox at /inbox; the backend sees it elsewhere.
    env.offer()
    name = accepted_path(env)
    (env.inbox / name).write_bytes(b"%PDF-1.7")
    env.feed(file_event("rcvFileComplete", 1, 10, 5, "a.pdf", 8, "/inbox/" + name))
    (row,) = env.store.file_messages.values()
    assert row["inbox_name"] == name


def test_completion_with_cli_chosen_name_is_renamed(env):
    (env.inbox / "IMG 001.jpg").write_bytes(b"\xff\xd8\xff")
    env.feed(file_event("rcvFileComplete", 1, 12, 7, "IMG 001.jpg", 3, "/inbox/IMG 001.jpg"))
    (row,) = env.store.file_messages.values()
    assert ib.valid_inbox_name(row["inbox_name"])
    assert [p.name for p in env.inbox.iterdir()] == [row["inbox_name"]]


def test_completion_with_symlink_fails_closed(env, tmp_path):
    target = tmp_path / "secret"
    target.write_bytes(b"s")
    (env.inbox / "l.jpg").symlink_to(target)
    env.feed(file_event("rcvFileComplete", 1, 12, 7, "l.jpg", 3, "/inbox/l.jpg"))
    assert env.store.file_messages == {}
    assert env.sent() == ["Couldn't receive the file, please send it again."]
    assert target.read_bytes() == b"s" and list(env.inbox.iterdir()) == []


def test_completion_with_path_outside_inbox_fails_closed(env, tmp_path):
    env.feed(file_event("rcvFileComplete", 1, 12, 7, "x.jpg", 3, str(tmp_path / "x.jpg")))
    assert env.store.file_messages == {}
    assert env.sent() == ["Couldn't receive the file, please send it again."]


@pytest.mark.parametrize("rel", ["../x.jpg", "sub/x.jpg", "missing.jpg"])
def test_completion_with_relative_path_is_confined_to_the_inbox(env, rel):
    env.feed(file_event("rcvFileComplete", 1, 12, 7, "x.jpg", 3, rel))
    assert env.store.file_messages == {}  # nothing named so exists directly in the inbox
    assert env.sent() == ["Couldn't receive the file, please send it again."]


def test_completion_without_path_fails_closed(env):
    env.feed(file_event("rcvFileComplete", 1, 12, 7, "x.jpg", 3, None))
    assert env.store.file_messages == {}
    assert env.sent() == ["Couldn't receive the file, please send it again."]


def test_redelivered_completion_stores_nothing_twice(env):
    for _ in range(2):
        (env.inbox / "a.jpg").write_bytes(b"\xff\xd8\xff")
        env.feed(file_event("rcvFileComplete", 1, 12, 7, "a.jpg", 3, "/inbox/a.jpg"))
    assert len(env.store.file_messages) == 1
    assert (
        list(env.inbox.iterdir())[0].name
        == next(iter(env.store.file_messages.values()))["inbox_name"]
    )


@pytest.mark.parametrize("etype", ["rcvFileError", "rcvFileSndCancelled"])
def test_failure_events_answer_once_and_delete_partial(env, etype):
    env.offer()
    partial = env.inbox / accepted_path(env)
    partial.write_bytes(b"half")
    env.feed(file_event(etype, 1, 10, 5, "a.pdf", 1000))
    env.feed(file_event(etype, 1, 10, 5, "a.pdf", 1000))  # a second event: no second reply
    assert env.sent() == ["Couldn't receive the file, please send it again."]
    assert not partial.exists()


def test_timeout_cancels_answers_and_cleans_up(env):
    env.offer()
    partial = env.inbox / accepted_path(env)
    partial.write_bytes(b"half")
    env.clock.advance(9 * 60)
    env.svc.tick()
    assert env.sent() == []
    env.clock.advance(2 * 60)
    env.svc.tick()
    env.svc.tick()
    assert env.transport.cmds("/fcancel") == ["/fcancel 5"]
    assert env.sent() == ["Couldn't receive the file, please send it again."]
    assert not partial.exists()


def test_accepted_offer_whose_sender_cancelled_in_response(env, tmp_path):
    def responder(cmd):
        if cmd.startswith("/freceive"):
            return {"type": "rcvFileAcceptedSndCancelled"}
        return default_responder()(cmd)

    (tmp_path / "b").mkdir()
    env2 = Env(tmp_path / "b", responder)
    env2.offer()
    assert env2.sent() == ["Couldn't receive the file, please send it again."]


def test_refused_accept_waits_for_completion_or_timeout(tmp_path):
    def responder(cmd):
        if cmd.startswith("/freceive"):
            return {"type": "chatCmdError", "chatError": {"type": "error"}}
        return default_responder()(cmd)

    d = tmp_path / "c"
    d.mkdir()
    e = Env(d, responder)
    e.offer()
    assert e.sent() == []  # inline files may complete without our accept


def test_files_disabled_answers_unsupported(tmp_path):
    transport = FakeTransport(default_responder())
    store = FakeStore(owner_contact="1")
    svc = SimplexService(Client(transport), store, Clock(T0))  # no inbox
    svc.start()
    svc.handle(
        protocol.decode_frame(new_items(with_file(rcv_item(1, 10, file_msg()), 5, "a.pdf", 10)))
    )
    assert transport.cmds("/freceive") == []
    assert [c for c in transport.cmds("/_send")][0].endswith(
        "This file type isn't supported yet.\"}}]"
    )


# ---- outbox ----------------------------------------------------------------------------------


def test_outbox_reply_is_sent_to_the_messages_contact_and_logged_as_out_row(env):
    mid = uuid.uuid4()
    env.store.file_messages[mid] = {}
    env.outbox.put((mid, "Saved ✓ PDF, 1.2 MB"))
    env.svc.drain_outbox()
    assert env.sent() == ["Saved ✓ PDF, 1.2 MB"]
    assert [r[1] for r in env.store.out_rows] == ["Saved ✓ PDF, 1.2 MB"]
    env.svc.drain_outbox()
    assert len(env.sent()) == 1  # at most once


def test_outbox_reply_for_unknown_message_is_dropped(env):
    env.outbox.put((uuid.uuid4(), "x"))
    env.svc.drain_outbox()
    assert env.sent() == []


def test_outbox_send_failure_is_dropped_not_retried(tmp_path):
    def responder(cmd):
        if cmd.startswith("/_send"):
            return {"type": "chatCmdError"}
        return default_responder()(cmd)

    d = tmp_path / "d"
    d.mkdir()
    e = Env(d, responder)
    mid = uuid.uuid4()
    e.store.file_messages[mid] = {}
    e.outbox.put((mid, "x"))
    e.svc.drain_outbox()
    e.svc.drain_outbox()
    assert len(e.transport.cmds("/_send")) == 1 and e.store.out_rows == []


# ---- files preference (D-A) ------------------------------------------------------------------


def profile_responder(prefs):
    profile = {"displayName": "Bot", "fullName": "", "profileId": 1, "localAlias": ""}
    if prefs is not None:
        profile["preferences"] = prefs

    def respond(cmd):
        if cmd == "/user":
            return {"type": "activeUser", "user": {"userId": 1, "profile": profile}}
        if cmd.startswith("/_profile"):
            return {"type": "userProfileUpdated"}
        return default_responder()(cmd)

    return respond


def profile_cmds(env):
    return env.transport.cmds("/_profile")


def test_files_preference_is_turned_on_when_missing(tmp_path):
    e = Env(tmp_path, profile_responder(None))
    (cmd,) = profile_cmds(e)
    assert cmd.startswith("/_profile 1 ")
    sent = json.loads(cmd.split(" ", 2)[2])
    assert sent["preferences"]["files"] == {"allow": "always"}
    assert sent["displayName"] == "Bot"
    assert "profileId" not in sent and "localAlias" not in sent


def test_files_preference_keeps_other_preferences(tmp_path):
    e = Env(tmp_path, profile_responder({"voice": {"allow": "no"}, "files": {"allow": "no"}}))
    sent = json.loads(profile_cmds(e)[0].split(" ", 2)[2])
    assert sent["preferences"] == {"voice": {"allow": "no"}, "files": {"allow": "always"}}


def test_files_preference_already_on_is_not_touched(tmp_path):
    e = Env(tmp_path, profile_responder({"files": {"allow": "always"}}))
    assert profile_cmds(e) == []


def test_profile_update_failure_does_not_stop_start(tmp_path):
    def responder(cmd):
        if cmd.startswith("/_profile"):
            return {"type": "chatCmdError"}
        return profile_responder(None)(cmd)

    e = Env(tmp_path, responder)
    assert e.svc.paired


# ---- parsers ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "....etcpasswd"),
        ("a\\b/c.pdf", "abc.pdf"),
        ("line\nbreak\r.pdf", "linebreak.pdf"),
        ("\x00\x1f", None),
        ("   ", None),
        ("", None),
        (None, None),
        (5, None),
    ],
)
def test_sanitize_file_name(raw, expected):
    assert protocol.sanitize_file_name(raw) == expected


def test_sanitize_file_name_is_capped_at_255():
    assert len(protocol.sanitize_file_name("x" * 400)) == 255


def test_parse_new_items_file_vs_other():
    item = with_file(rcv_item(1, 10, file_msg("cap")), 5, "a.pdf", 99)
    voice = rcv_item(1, 11, {"type": "voice", "text": ""})
    frame = protocol.decode_frame(new_items(item, voice))
    a, b = protocol.parse_new_items(frame)
    assert (a.kind, a.file_id, a.file_size, a.caption, a.text) == ("file", 5, 99, "cap", None)
    assert b.kind == "other" and b.file_id is None


def test_logs_never_hold_caption_or_file_name(env, caplog):
    with caplog.at_level(logging.DEBUG):
        env.offer(caption=MARK, name=NAME_MARK + ".pdf")
        path = accepted_path(env)
        (env.inbox / path).write_bytes(b"%PDF-1.7")
        msg = with_file(rcv_item(1, 10, file_msg(MARK)), 5, NAME_MARK + ".pdf", 8, path)
        env.feed(event("rcvFileComplete", chatItem=msg))
        env.feed(file_event("rcvFileError", 1, 11, 99, NAME_MARK, 1))
        env.clock.advance(3600)
        env.svc.tick()
    assert MARK not in caplog.text and NAME_MARK not in caplog.text


def test_file_flow_is_logged_at_info_by_ids_only(env, caplog):
    with caplog.at_level(logging.INFO):
        env.offer(caption=MARK, name=NAME_MARK + ".pdf")
        name = accepted_path(env)
        (env.inbox / name).write_bytes(b"%PDF-1.7")
        msg = with_file(rcv_item(1, 10, file_msg(MARK)), 5, NAME_MARK + ".pdf", 8, "/inbox/" + name)
        env.feed(event("rcvFileComplete", chatItem=msg))
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    assert "file offer accepted file=5" in text
    assert "file event rcvFileComplete file=5" in text
    assert "file stored file=5 message=" in text
    assert MARK not in caplog.text and NAME_MARK not in caplog.text and name not in caplog.text


def test_refused_completion_logs_reason_code_only(env, caplog):
    env.offer()
    with caplog.at_level(logging.INFO):
        env.feed(file_event("rcvFileComplete", 1, 10, 5, "a.pdf", 8, "/data/x.part"))
    assert "wrong_dir" in caplog.text and "/data" not in caplog.text


def test_timeout_is_logged(env, caplog):
    env.offer()
    env.clock.advance(11 * 60)
    with caplog.at_level(logging.INFO):
        env.svc.tick()
    assert "file 5 timed out" in caplog.text


def test_ignored_event_type_is_logged_once_per_type_at_info(env, caplog):
    def info_ignored():
        return [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "ignored event type" in r.getMessage()
        ]

    with caplog.at_level(logging.DEBUG):
        env.feed(event("somethingNew"))
        env.feed(event("somethingNew"))
        assert len(info_ignored()) == 1
        env.feed(event("otherNew"))
        assert len(info_ignored()) == 2
    assert "somethingNew" in info_ignored()[0].getMessage()


# ---- T-011: approved relays and fast failure on chatError -----------------------------------


def test_receive_command_option_order_and_setting():
    assert (
        protocol.cmd_receive_file(5, "/inbox/a.part")
        == "/freceive 5 approved_relays=on encrypt=off /inbox/a.part"
    )
    assert (
        protocol.cmd_receive_file(5, "/inbox/a.part", approved_relays=False)
        == "/freceive 5 encrypt=off /inbox/a.part"
    )


def test_setting_false_sends_the_old_command(tmp_path):
    e = Env(tmp_path, approve_relays=False)
    e.offer()
    assert e.receive_cmds()[0].startswith("/freceive 5 encrypt=off /inbox/")


def info_records(caplog, word):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and word in r.getMessage()
    ]


def test_file_not_approved_fails_the_pending_file_at_once(env, caplog):
    env.offer()
    name = accepted_path(env)
    (env.inbox / name).write_bytes(b"partial")
    with caplog.at_level(logging.DEBUG):
        env.feed(chat_error(unknownServers=["xftp://SERVER-ADDRESS-MARKER@relay.example:443"]))
    assert env.sent() == ["Couldn't receive the file, please send it again."]
    assert env.svc._pending == {}
    assert env.transport.cmds("/fcancel 5") == ["/fcancel 5"]
    assert not (env.inbox / name).exists()
    failed = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert failed == ["simplex: file 5 failed (fileNotApproved)"]
    assert "SERVER-ADDRESS-MARKER" not in caplog.text and "relay.example" not in caplog.text
    env.feed(chat_error())  # second error for the same file: no second reply
    assert len(env.sent()) == 1


def test_chat_error_for_unknown_or_missing_file_id_is_only_logged_once(env, caplog):
    with caplog.at_level(logging.DEBUG):
        env.feed(chat_error(file_id=99))
        env.feed(chat_error(file_id=None))
    assert env.sent() == [] and env.transport.cmds("/fcancel") == []
    assert info_records(caplog, "chat error") == ["simplex: chat error fileNotApproved"]
    with caplog.at_level(logging.DEBUG):
        env.feed(chat_error("otherError", file_id=None))
    assert len(info_records(caplog, "chat error")) == 2


def test_unreadable_chat_error_is_logged_as_unknown(env, caplog):
    with caplog.at_level(logging.DEBUG):
        env.feed(event("chatError", chatError={"type": "errorStore"}))
        env.feed(chat_error("bad type!" * 10, file_id=None))
    assert info_records(caplog, "chat error") == ["simplex: chat error unknown"]
    assert env.sent() == []


def test_progress_events_make_no_info_line_but_new_types_do(env, caplog):
    with caplog.at_level(logging.DEBUG):
        for t in sorted(protocol.FILE_PROGRESS_EVENT_TYPES):
            env.feed(event(t))
        assert info_records(caplog, "") == []
        env.feed(event("brandNewType"))
    assert len(info_records(caplog, "brandNewType")) == 1


def test_chat_error_after_owner_gone_drops_pending_silently(env):
    env.offer()
    name = accepted_path(env)
    (env.inbox / name).write_bytes(b"x")
    env.store.owner_contact = None
    env.feed(chat_error())
    assert env.sent() == [] and env.svc._pending == {}
    assert not (env.inbox / name).exists()


def test_failed_fcancel_does_not_stop_the_fast_failure(tmp_path):
    base = default_responder()

    def responder(cmd):
        if cmd.startswith("/fcancel"):
            return {"type": "chatCmdError", "chatError": {"type": "error"}}
        return base(cmd)

    e = Env(tmp_path, responder=responder)
    e.offer()
    name = accepted_path(e)
    (e.inbox / name).write_bytes(b"x")
    e.feed(chat_error())
    assert e.sent() == ["Couldn't receive the file, please send it again."]
    assert not (e.inbox / name).exists()


@pytest.mark.parametrize(
    "raw",
    [
        event("chatError"),
        event("chatError", chatError={"errorType": {"type": "x", "fileId": True}}),
        event("chatError", chatError="text"),
    ],
)
def test_parse_chat_error_is_tolerant(raw):
    info = protocol.parse_chat_error(protocol.decode_frame(raw))
    assert info.file_id is None


def test_timedelta_constant():
    from secondbrain.modules.channels.simplex.service import FILE_TIMEOUT

    assert FILE_TIMEOUT == timedelta(minutes=10)
