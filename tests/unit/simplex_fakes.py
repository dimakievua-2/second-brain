"""In-memory fakes for the SimpleX adapter tests. All samples are hand-written, no personal data."""

from __future__ import annotations

import json
import uuid
from collections import deque
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta

from secondbrain.modules.channels.simplex.store import PairingInProgress, PairingRow
from secondbrain.modules.channels.simplex.transport import TransportClosed

# ---- sample frames ----------------------------------------------------------------------------


def event(resp_type: str, **fields) -> str:
    return json.dumps({"resp": {"type": resp_type, **fields}})


def contact(contact_id: int, conn_id: int) -> dict:
    return {"contactId": contact_id, "activeConn": {"connId": conn_id}, "extra": {"x": 1}}


def rcv_item(contact_id: int, item_id: int, msg: dict, *, ts: str | None = None) -> dict:
    meta = {"itemId": item_id}
    if ts:
        meta["itemTs"] = ts
    return {
        "chatInfo": {"type": "direct", "contact": contact(contact_id, 900 + contact_id)},
        "chatItem": {
            "chatDir": {"type": "directRcv"},
            "meta": meta,
            "content": {"type": "rcvMsgContent", "msgContent": msg},
        },
    }


def snd_item(contact_id: int, item_id: int, text: str) -> dict:
    return {
        "chatInfo": {"type": "direct", "contact": contact(contact_id, 900 + contact_id)},
        "chatItem": {
            "chatDir": {"type": "directSnd"},
            "meta": {"itemId": item_id},
            "content": {"type": "sndMsgContent", "msgContent": {"type": "text", "text": text}},
        },
    }


def file_msg(caption: str = "") -> dict:
    return {"type": "file", "text": caption}


def with_file(item: dict, file_id: int, name: str, size: int, path: str | None = None) -> dict:
    """Attach a CIFile to an item (offer: no path yet; complete: filePath set)."""
    file = {"fileId": file_id, "fileName": name, "fileSize": size}
    if path is not None:
        file["fileSource"] = {"filePath": path}
    item["chatItem"]["file"] = file
    return item


def file_event(
    resp_type: str, contact_id: int, item_id: int, file_id: int, name: str, size: int, path=None
) -> str:
    item = with_file(rcv_item(contact_id, item_id, file_msg()), file_id, name, size, path)
    return event(resp_type, chatItem=item)


def new_items(*items: dict) -> str:
    return event("newChatItems", chatItems=list(items))


def text_msg(text: str) -> dict:
    return {"type": "text", "text": text}


# ---- transport ---------------------------------------------------------------------------------


class FakeTransport:
    """responder(cmd) -> resp dict (or None for no answer). Events are queued with push()."""

    def __init__(self, responder=None):
        self.responder = responder or (lambda cmd: {"type": "cmdOk"})
        self.inbox: deque[str] = deque()
        self.sent_cmds: list[str] = []
        self.connected = False
        self.closed = False
        self.connect_error: Exception | None = None

    def connect(self):
        if self.connect_error:
            raise self.connect_error
        self.connected = True

    def push(self, raw: str) -> None:
        self.inbox.append(raw)

    def send(self, data: str) -> None:
        if self.closed:
            raise TransportClosed("closed")
        msg = json.loads(data)
        self.sent_cmds.append(msg["cmd"])
        resp = self.responder(msg["cmd"])
        if resp is not None:
            self.inbox.append(json.dumps({"corrId": msg["corrId"], "resp": resp}))

    def recv(self, timeout: float):
        if self.closed:
            raise TransportClosed("closed")
        return self.inbox.popleft() if self.inbox else None

    def close(self) -> None:
        self.closed = True

    def cmds(self, prefix: str) -> list[str]:
        return [c for c in self.sent_cmds if c.startswith(prefix)]


def default_responder(user_id: int = 1, contacts: list[dict] | None = None, invite=(2001, 77)):
    def respond(cmd: str):
        if cmd == "/user":
            return {"type": "activeUser", "user": {"userId": user_id}}
        if cmd.startswith("/_contacts"):
            return {"type": "contactsList", "contacts": contacts or []}
        if cmd.startswith("/_connect"):
            return {
                "type": "invitation",
                "connLinkInvitation": {
                    "connFullLink": "FULL-LINK-MARKER",
                    "connShortLink": f"SHORT-LINK-MARKER-{invite[0]}",
                },
                "connection": {"pccConnId": invite[1]},
            }
        return {"type": "cmdOk"}

    return respond


# ---- store -------------------------------------------------------------------------------------


class FakeStore:
    def __init__(self, owner_contact: str | None = None):
        self.owner_user = uuid.uuid4()
        self.owner_contact = owner_contact
        self.user_exists = owner_contact is not None
        self.user_name: str | None = None
        self.in_rows: list[tuple] = []
        self.out_rows: list[tuple] = []
        self.file_messages: dict[uuid.UUID, dict] = {}
        self.jobs: list[tuple[str, dict]] = []
        self.pairings: dict[uuid.UUID, PairingRow] = {}

    def find_owner(self, contact_id):
        return self.owner_user if self.owner_contact == contact_id else None

    def insert_in(self, user_id, external_id, text, received_at):
        if any(r[1] == external_id for r in self.in_rows):
            return False
        self.in_rows.append((user_id, external_id, text, received_at))
        return True

    def insert_out(self, user_id, text, sent_at):
        self.out_rows.append((user_id, text, sent_at))

    def insert_file_message(
        self, user_id, external_id, caption, file_name, received_at, inbox_name
    ):
        if any(r[1] == external_id for r in self.in_rows):
            return None
        self.in_rows.append((user_id, external_id, caption, received_at))
        message_id = uuid.uuid4()
        self.file_messages[message_id] = {
            "user_id": user_id,
            "caption": caption,
            "file_name": file_name,
            "inbox_name": inbox_name,
        }
        self.jobs.append(("ingest_file", {"message_id": str(message_id), "inbox_name": inbox_name}))
        return message_id

    def contact_for_message(self, message_id):
        if message_id in self.file_messages and self.owner_contact is not None:
            return self.owner_user, self.owner_contact
        return None

    def owner_paired(self):
        return self.owner_contact is not None

    def owner_contact_id(self):
        return self.owner_contact

    def bind_owner(self, contact_id, name, replace):
        if self.owner_contact is not None:
            if not replace:
                return False, None
            old, self.owner_contact = self.owner_contact, contact_id
            return True, old
        if not self.user_exists:
            self.user_exists, self.user_name = True, name or "Owner"
        self.owner_contact = contact_id
        return True, None

    def clear_owner_contact(self, contact_id):
        if self.owner_contact == contact_id:
            self.owner_contact = None
            return True
        return False

    def _set(self, pid, **kw):
        self.pairings[pid] = dc_replace(self.pairings[pid], **kw)

    def expire_stale(self, now):
        for pid, p in list(self.pairings.items()):
            if p.state in ("requested", "invited") and p.expires_at <= now:
                self._set(pid, state="expired", invitation_link=None)

    def requested_pairings(self, now):
        return [p for p in self.pairings.values() if p.state == "requested" and p.expires_at > now]

    def mark_invited(self, pairing_id, link, conn_id, now):
        self._set(pairing_id, state="invited", invitation_link=link, conn_id=conn_id)

    def mark_failed(self, pairing_id, now):
        self._set(pairing_id, state="failed", invitation_link=None)

    def find_invited(self, conn_id, now):
        for p in self.pairings.values():
            if p.state == "invited" and p.conn_id == conn_id and p.expires_at > now:
                return p
        return None

    def invited_conn_ids(self, now):
        return {
            p.conn_id
            for p in self.pairings.values()
            if p.state == "invited" and p.expires_at > now and p.conn_id
        }

    def mark_connected(self, pairing_id, now):
        self._set(pairing_id, state="connected", invitation_link=None)

    def dead_conns(self):
        return [
            (p.id, p.conn_id)
            for p in self.pairings.values()
            if p.state in ("cancelled", "expired", "failed") and p.conn_id
        ]

    def clear_conn(self, pairing_id):
        self._set(pairing_id, conn_id=None)

    def create_pairing(self, kind, name, replace, now, ttl: timedelta):
        self.expire_stale(now)
        if any(
            p.kind == kind and p.state in ("requested", "invited") for p in self.pairings.values()
        ):
            raise PairingInProgress(kind)
        pid = uuid.uuid4()
        self.pairings[pid] = PairingRow(
            pid, kind, name, replace, "requested", None, None, now + ttl
        )
        return pid

    def get_pairing(self, pairing_id):
        return self.pairings.get(pairing_id)

    def cancel_pairing(self, pairing_id, now):
        p = self.pairings[pairing_id]
        if p.state in ("requested", "invited"):
            self._set(pairing_id, state="cancelled", invitation_link=None)


class Clock:
    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)
