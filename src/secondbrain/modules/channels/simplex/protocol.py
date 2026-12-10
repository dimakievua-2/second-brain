"""SimpleX CLI JSON protocol: every command string and every decoder lives in this file.

Frames: command {"corrId", "cmd"}; response {"corrId", "resp": {"type", ...}};
event {"resp": {"type", ...}} without corrId. The decoder is tolerant: unknown types and extra
fields are ignored. Nothing here logs; callers log type names only, never content.
"""

from __future__ import annotations

import json
import posixpath
import re
import unicodedata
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


PROFILE_KEYS = (
    "displayName",
    "fullName",
    "shortDescr",
    "image",
    "contactLink",
    "peerType",
    "preferences",
)


def cmd_update_profile(user_id: int, profile: dict[str, Any]) -> str:
    return f"/_profile {int(user_id)} {json.dumps(profile, ensure_ascii=False)}"


def cli_inbox_path(files_dir: str, name: str) -> str:
    """Absolute path of `name` in the inbox as the CLI container sees it."""
    return posixpath.join(files_dir, name)


def cmd_receive_file(file_id: int | str, path: str, *, approved_relays: bool = True) -> str:
    """Accept a file offer and write it to `path` (absolute, CLI-side, our `<uuid>.part`).

    Option order matters to the CLI parser: approved_relays, encrypt, then the path.
    """
    relays = "approved_relays=on " if approved_relays else ""
    return f"/freceive {int(file_id)} {relays}encrypt=off {path}"


def cmd_cancel_file(file_id: int | str) -> str:
    return f"/fcancel {int(file_id)}"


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
    kind: str  # "text", "file" (has a file offer) or "other"
    text: str | None  # text message body (kind "text" only)
    sent_at: datetime | None
    caption: str | None = None  # text that came with a file
    file_id: int | None = None
    file_name: str | None = None  # as sent: untrusted metadata, never a path
    file_size: int | None = None


@dataclass(frozen=True)
class FileEvent:
    """rcvFileComplete / rcvFileError / rcvFileSndCancelled, reduced to what the adapter needs."""

    type: str
    contact_id: str | None
    external_id: str | None
    file_id: int | None
    file_path: str | None
    file_name: str | None
    file_size: int | None
    caption: str | None
    sent_at: datetime | None


MAX_FILE_NAME_CHARS = 255


def sanitize_file_name(name: object) -> str | None:
    """Metadata copy of a sender's file name: no control characters, no path separators."""
    if not isinstance(name, str):
        return None
    cleaned = "".join(
        c for c in name if c not in "/\\" and not unicodedata.category(c).startswith("C")
    )
    cleaned = cleaned.strip()[:MAX_FILE_NAME_CHARS].strip()
    return cleaned or None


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
        file = _dig(entry, "chatItem", "file")
        file_id = _dig(file, "fileId")
        has_file = not is_text and isinstance(file_id, int) and not isinstance(file_id, bool)
        size = _dig(file, "fileSize")
        out.append(
            IncomingItem(
                contact_id=str(contact_id),
                external_id=str(item_id),
                kind="text" if is_text else ("file" if has_file else "other"),
                text=text if is_text else None,
                sent_at=_parse_ts(_dig(entry, "chatItem", "meta", "itemTs")),
                caption=text if has_file and isinstance(text, str) and text else None,
                file_id=file_id if has_file else None,
                file_name=_dig(file, "fileName") if has_file else None,
                file_size=size if has_file and isinstance(size, int) else None,
            )
        )
    return out


FILE_EVENT_TYPES = frozenset({"rcvFileComplete", "rcvFileError", "rcvFileSndCancelled"})


def parse_file_event(frame: Frame) -> FileEvent:
    """Tolerant: whatever is missing stays None (the caller fails closed)."""
    ci = frame.resp.get("chatItem") or frame.resp.get("chatItem_")
    chat_item = _dig(ci, "chatItem")
    file = _dig(chat_item, "file")
    transfer = frame.resp.get("rcvFileTransfer")
    file_id = _dig(file, "fileId")
    if not isinstance(file_id, int):
        file_id = _dig(transfer, "fileId")
    contact_id = _dig(ci, "chatInfo", "contact", "contactId")
    item_id = _dig(chat_item, "meta", "itemId")
    path = _dig(file, "fileSource", "filePath")
    size = _dig(file, "fileSize")
    caption = _dig(chat_item, "content", "msgContent", "text")
    return FileEvent(
        type=frame.type,
        contact_id=str(contact_id) if isinstance(contact_id, int) else None,
        external_id=str(item_id) if isinstance(item_id, int) else None,
        file_id=file_id if isinstance(file_id, int) else None,
        file_path=path if isinstance(path, str) else None,
        file_name=_dig(file, "fileName"),
        file_size=size if isinstance(size, int) else None,
        caption=caption if isinstance(caption, str) and caption else None,
        sent_at=_parse_ts(_dig(chat_item, "meta", "itemTs")),
    )


# Events of a running file transfer that need no action (debug log only).
FILE_PROGRESS_EVENT_TYPES = frozenset(
    {
        "rcvFileDescrReady",
        "rcvFileStart",
        "rcvFileProgressXFTP",
        "rcvFileAccepted",
        "chatItemUpdated",
        "chatItemsStatusesUpdated",
        "chatItemsDeleted",
    }
)

_ERROR_TYPE_RE = re.compile(r"[A-Za-z0-9]{1,40}")


@dataclass(frozen=True)
class ChatErrorInfo:
    error_type: str | None  # type name only; None = missing or not a short plain name
    file_id: int | None


def parse_chat_error(frame: Frame) -> ChatErrorInfo:
    """Reads `errorType.type` and `errorType.fileId` only; no other field is ever looked at."""
    typ = _dig(frame.resp, "chatError", "errorType", "type")
    file_id = _dig(frame.resp, "chatError", "errorType", "fileId")
    return ChatErrorInfo(
        error_type=typ if isinstance(typ, str) and _ERROR_TYPE_RE.fullmatch(typ) else None,
        file_id=file_id if isinstance(file_id, int) and not isinstance(file_id, bool) else None,
    )


def parse_profile(frame: Frame) -> dict[str, Any] | None:
    """The active user's profile reduced to the keys `/_profile` accepts (None if unreadable)."""
    profile = _dig(frame.resp, "user", "profile")
    if not isinstance(profile, dict) or not isinstance(profile.get("displayName"), str):
        return None
    return {k: profile[k] for k in PROFILE_KEYS if profile.get(k) is not None}


def files_allowed(profile: dict[str, Any]) -> bool:
    return _dig(profile, "preferences", "files", "allow") == "always"


def with_files_on(profile: dict[str, Any]) -> dict[str, Any]:
    prefs = dict(profile.get("preferences") or {})
    prefs["files"] = {"allow": "always"}
    return {**profile, "preferences": prefs}
