"""SimpleX CLI JSON protocol: every command string and every decoder lives in this file.

Frames: command {"corrId", "cmd"}; response {"corrId", "resp": {"type", ...}};
event {"resp": {"type", ...}} without corrId. The decoder is tolerant: unknown types and extra
fields are ignored. Nothing here logs; callers log type names only, never content.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

ERROR_TYPES = frozenset({"chatCmdError", "chatError"})


class ProtocolError(Exception):
    """A frame could not be decoded or the CLI answered with an error. Carries a type name only."""


# ---- commands -------------------------------------------------------------------------------


def encode_command(corr_id: str, cmd: str) -> str:
    return json.dumps({"corrId": corr_id, "cmd": cmd}, ensure_ascii=False)


def cmd_active_user() -> str:
    return "/user"


def cmd_connect(user_id: int) -> str:
    """Create a one-time invitation."""
    return f"/_connect {int(user_id)}"


def cmd_send_text(contact_id: int | str, text: str) -> str:
    payload = [{"msgContent": {"type": "text", "text": text}}]
    return f"/_send @{int(contact_id)} json {json.dumps(payload, ensure_ascii=False)}"


def cmd_delete_contact(contact_id: int | str) -> str:
    return f"/_delete @{int(contact_id)} full notify=off"


def cmd_delete_pending(conn_id: int | str) -> str:
    """Drop a pending (unused) invitation connection."""
    return f"/_delete :{int(conn_id)} full notify=off"


def cmd_contacts(user_id: int) -> str:
    return f"/_contacts {int(user_id)}"


def cmd_reject(request_id: int | str) -> str:
    return f"/_reject {int(request_id)}"


# ---- frames ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    corr_id: str | None
    type: str
    resp: dict[str, Any]


def decode_frame(raw: str | bytes) -> Frame:
    try:
        data = json.loads(raw)
    except ValueError:
        raise ProtocolError("bad_json") from None
    resp = data.get("resp") if isinstance(data, dict) else None
    if not isinstance(resp, dict):
        raise ProtocolError("no_resp")
    typ = resp.get("type")
    if not isinstance(typ, str):
        raise ProtocolError("no_type")
    corr = data.get("corrId")
    return Frame(corr if isinstance(corr, str) else None, typ, resp)


# ---- typed views (tolerant: extra fields ignored) --------------------------------------------


class _M(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Conn(_M):
    connId: int


class _Contact(_M):
    contactId: int
    activeConn: _Conn | None = None

    @property
    def conn_id(self) -> str | None:
        return str(self.activeConn.connId) if self.activeConn else None


class _User(_M):
    userId: int


class _ActiveUser(_M):
    user: _User


class _Link(_M):
    connFullLink: str
    connShortLink: str | None = None


class _Pcc(_M):
    pccConnId: int


class _Invitation(_M):
    connLinkInvitation: _Link
    connection: _Pcc


class _ContactEvent(_M):
    contact: _Contact


class _ContactsList(_M):
    contacts: list[_Contact]


class _ContactRequestRef(_M):
    contactRequestId: int


class _ContactRequestEvent(_M):
    contactRequest: _ContactRequestRef


@dataclass(frozen=True)
class Invitation:
    link: str
    conn_id: str


@dataclass(frozen=True)
class ContactRef:
    contact_id: str
    conn_id: str | None


@dataclass(frozen=True)
class IncomingItem:
    contact_id: str
    external_id: str
    kind: str  # "text" or "other"
    text: str | None
    sent_at: datetime | None


def _validate(model: type[_M], resp: dict[str, Any]) -> Any:
    try:
        return model.model_validate(resp)
    except ValidationError:
        raise ProtocolError("bad_shape") from None


def check_not_error(frame: Frame) -> Frame:
    if frame.type in ERROR_TYPES:
        raise ProtocolError(frame.type)
    return frame


def parse_active_user(frame: Frame) -> int:
    return _validate(_ActiveUser, frame.resp).user.userId


def parse_invitation(frame: Frame) -> Invitation:
    inv = _validate(_Invitation, frame.resp)
    link = inv.connLinkInvitation.connShortLink or inv.connLinkInvitation.connFullLink
    return Invitation(link=link, conn_id=str(inv.connection.pccConnId))


def parse_contact(frame: Frame) -> ContactRef:
    """contactConnected, contactDeleted, contactDeletedByContact."""
    c = _validate(_ContactEvent, frame.resp).contact
    return ContactRef(str(c.contactId), c.conn_id)


def parse_contacts_list(frame: Frame) -> list[ContactRef]:
    return [
        ContactRef(str(c.contactId), c.conn_id)
        for c in _validate(_ContactsList, frame.resp).contacts
    ]


def parse_contact_request_id(frame: Frame) -> str:
    return str(_validate(_ContactRequestEvent, frame.resp).contactRequest.contactRequestId)


def _dig(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else None


def parse_new_items(frame: Frame) -> list[IncomingItem]:
    """Received direct items only. Own sent items (also sent as newChatItems) are dropped here."""
    items = frame.resp.get("chatItems")
    if not isinstance(items, list):
        return []
    out: list[IncomingItem] = []
    for entry in items:
        if _dig(entry, "chatInfo", "type") != "direct":
            continue
        if _dig(entry, "chatItem", "chatDir", "type") != "directRcv":
            continue
        content = _dig(entry, "chatItem", "content")
        if _dig(content, "type") != "rcvMsgContent":
            continue
        contact_id = _dig(entry, "chatInfo", "contact", "contactId")
        item_id = _dig(entry, "chatItem", "meta", "itemId")
        if not isinstance(contact_id, int) or not isinstance(item_id, int):
            continue
        msg = _dig(content, "msgContent")
        text = _dig(msg, "text")
        is_text = _dig(msg, "type") == "text" and isinstance(text, str)
        out.append(
            IncomingItem(
                contact_id=str(contact_id),
                external_id=str(item_id),
                kind="text" if is_text else "other",
                text=text if is_text else None,
                sent_at=_parse_ts(_dig(entry, "chatItem", "meta", "itemTs")),
            )
        )
    return out
