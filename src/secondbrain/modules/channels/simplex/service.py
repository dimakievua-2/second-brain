"""Event handling for the SimpleX channel: allowlist, fixed replies, storage, pairing.

Logs hold ids, event type names and counts only: never message text, links or names.
"""

from __future__ import annotations

import logging
import posixpath
import queue
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.protocol import Frame, IncomingItem, ProtocolError
from secondbrain.modules.channels.simplex.store import PairingRow, Store
from secondbrain.modules.channels.simplex.transport import TransportClosed
from secondbrain.modules.documents import inbox as inbox_mod
from secondbrain.modules.documents.ingest import (
    REPLY_NOT_RECEIVED,
    REPLY_TOO_BIG,
    REPLY_UNSUPPORTED,
)

logger = logging.getLogger(__name__)

REPLY_TEXT = "Got it ✓"
REPLY_PING = "pong"
FILE_TIMEOUT = timedelta(minutes=10)


class CaptureGateway(Protocol):
    """What the adapter needs from the capture module (which never imports SimpleX)."""

    def on_text(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> str | None:
        """Store the message and decide. Returns the reply, or None for a redelivery."""
        ...


def reply_for(item: IncomingItem) -> str:
    if item.kind != "text":
        return REPLY_UNSUPPORTED
    if (item.text or "").strip().lower() == "/ping":
        return REPLY_PING
    return REPLY_TEXT


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class _Pending:
    name: str  # our own inbox name `<uuid>.part`
    contact_id: str
    user_id: uuid.UUID
    deadline: datetime


class SimplexService:
    def __init__(
        self,
        client: Client,
        store: Store,
        now: Callable[[], datetime] = utcnow,
        *,
        inbox_dir: str | Path | None = None,
        files_dir: str = "/inbox",
        approve_relays: bool = True,
        outbox: queue.Queue[tuple[uuid.UUID, str]] | None = None,
        capture: CaptureGateway | None = None,
    ) -> None:
        self._capture = capture
        self._approve_relays = approve_relays
        self._seen_errors: set[str] = set()
        self._c = client
        self._store = store
        self._now = now
        self._inbox = Path(inbox_dir) if inbox_dir else None  # None = files are not accepted
        self._files_dir = posixpath.normpath(files_dir)  # the inbox as the CLI sees it
        self._seen_ignored: set[str] = set()
        self._outbox = outbox
        self._user_id: int | None = None
        self._gone: set[str] = set()  # contacts already deleted (avoid repeats)
        self._pending: dict[int, _Pending] = {}  # file id -> accepted offer
        self.paired = False

    # ---- startup -------------------------------------------------------------------------

    def start(self) -> None:
        self._user_id = self._c.load_user()
        self.paired = self._store.owner_paired()
        if self._inbox is not None:
            self._ensure_files_on()
        self._reconcile()

    def _ensure_files_on(self) -> None:
        """Turn the files preference on for the bot profile (idempotent, at every connect)."""
        assert self._user_id is not None
        try:
            profile = protocol.parse_profile(self._c.request(protocol.cmd_active_user()))
            if profile is None:
                logger.warning("simplex: profile unreadable, files preference not checked")
                return
            if protocol.files_allowed(profile):
                return
            self._c.request(
                protocol.cmd_update_profile(self._user_id, protocol.with_files_on(profile))
            )
            logger.info("simplex: files preference turned on")
        except ProtocolError as exc:
            logger.warning("simplex: could not turn files on (%s)", exc)

    def _reconcile(self) -> None:
        """Delete every contact that is neither the owner nor a pending invited connection."""
        assert self._user_id is not None
        owner = self._store.owner_contact_id()
        invited = self._store.invited_conn_ids(self._now())
        frame = self._c.request(protocol.cmd_contacts(self._user_id))
        removed = 0
        for contact in protocol.parse_contacts_list(frame):
            if contact.contact_id == owner or (contact.conn_id and contact.conn_id in invited):
                continue
            self._delete_contact(contact.contact_id)
            removed += 1
        logger.info("simplex: reconciliation removed %d contact(s)", removed)

    def _delete_contact(self, contact_id: str) -> None:
        try:
            self._c.request(protocol.cmd_delete_contact(contact_id))
            self._gone.add(contact_id)
        except ProtocolError as exc:
            logger.warning("simplex: delete contact %s failed (%s)", contact_id, exc)

    # ---- periodic work (pairing hand-off) -----------------------------------------------

    def tick(self) -> None:
        assert self._user_id is not None
        now = self._now()
        self._store.expire_stale(now)
        for row in self._store.requested_pairings(now):
            self._invite(row)
        for pairing_id, conn_id in self._store.dead_conns():
            try:
                self._c.request(protocol.cmd_delete_pending(conn_id))
            except ProtocolError as exc:
                logger.info("simplex: dropping pending connection failed (%s)", exc)
            self._store.clear_conn(pairing_id)  # one attempt only
        self._expire_files()

    def _invite(self, row: PairingRow) -> None:
        assert self._user_id is not None
        try:
            inv = protocol.parse_invitation(self._c.request(protocol.cmd_connect(self._user_id)))
        except ProtocolError as exc:
            logger.warning("simplex: invitation failed (%s)", exc)
            self._store.mark_failed(row.id, self._now())
            return
        self._store.mark_invited(row.id, inv.link, inv.conn_id, self._now())
        logger.info("simplex: invitation created for pairing kind=%s", row.kind)

    # ---- events --------------------------------------------------------------------------

    def handle(self, frame: Frame) -> None:
        try:
            self._dispatch(frame)
        except TransportClosed:
            raise
        except ProtocolError as exc:
            logger.warning("simplex: event %s not handled (%s)", frame.type, exc)
        except Exception as exc:  # noqa: BLE001 - one bad event must not stop the loop
            logger.error("simplex: event %s failed (%s)", frame.type, type(exc).__name__)

    def _dispatch(self, frame: Frame) -> None:
        if frame.type == "newChatItems":
            for item in protocol.parse_new_items(frame):
                self._on_item(item)
        elif frame.type in protocol.FILE_EVENT_TYPES:
            self._on_file_event(protocol.parse_file_event(frame))
        elif frame.type == "contactConnected":
            self._on_connected(protocol.parse_contact(frame))
        elif frame.type == "contactDeletedByContact":
            self._on_deleted_by_contact(protocol.parse_contact(frame).contact_id)
        elif frame.type == "receivedContactRequest":
            req_id = protocol.parse_contact_request_id(frame)
            logger.warning("simplex: unexpected contact request %s rejected", req_id)
            self._c.request(protocol.cmd_reject(req_id))
        elif frame.type == "chatError":
            self._on_chat_error(protocol.parse_chat_error(frame))
        elif frame.type in protocol.FILE_PROGRESS_EVENT_TYPES:
            logger.debug("simplex: event %s", frame.type)
        else:
            if frame.type not in self._seen_ignored:
                self._seen_ignored.add(frame.type)
                logger.info("simplex: ignored event type %s", frame.type)
            else:
                logger.debug("simplex: ignored event type %s", frame.type)

    def _on_item(self, item: IncomingItem) -> None:
        user_id = self._store.find_owner(item.contact_id)
        if user_id is None:
            if item.contact_id not in self._gone:
                logger.warning("simplex: message from unknown contact %s ignored", item.contact_id)
                self._delete_contact(item.contact_id)
            return
        if item.kind == "file" and self._inbox is not None:
            self._on_file_offer(user_id, item)
            return
        received_at = item.sent_at or self._now()
        if self._capture is not None and item.kind == "text" and not self._is_command(item.text):
            reply = self._capture.on_text(user_id, item.external_id, item.text, received_at)
            if reply is None:
                logger.info("simplex: redelivered item %s skipped", item.external_id)
                return
            self._send(item.contact_id, user_id, reply)
            return
        if not self._store.insert_in(user_id, item.external_id, item.text, received_at):
            logger.info("simplex: redelivered item %s skipped", item.external_id)
            return
        self._send(item.contact_id, user_id, reply_for(item))

    @staticmethod
    def _is_command(text: str | None) -> bool:
        return (text or "").lstrip().startswith("/")

    def _send(self, contact_id: str, user_id: uuid.UUID, text: str) -> None:
        self._c.request(protocol.cmd_send_text(contact_id, text))
        self._store.insert_out(user_id, text, self._now())

    # ---- files ---------------------------------------------------------------------------

    def _on_file_offer(self, user_id: uuid.UUID, item: IncomingItem) -> None:
        assert self._inbox is not None and item.file_id is not None
        if item.file_id in self._pending:
            logger.info("simplex: file offer %s already accepted", item.file_id)
            return
        size = item.file_size
        if size is None or size > inbox_mod.MAX_FILE_BYTES:
            received_at = item.sent_at or self._now()
            if self._store.insert_in(user_id, item.external_id, item.caption, received_at):
                self._send(
                    item.contact_id, user_id, REPLY_NOT_RECEIVED if size is None else REPLY_TOO_BIG
                )
            return  # never received
        name = inbox_mod.new_inbox_name()
        self._pending[item.file_id] = _Pending(
            name, item.contact_id, user_id, self._now() + FILE_TIMEOUT
        )
        try:
            frame = self._c.request(
                # Absolute path as the CLI container sees the inbox: a bare name would resolve
                # against the CLI's working directory, not its --files-folder.
                protocol.cmd_receive_file(
                    item.file_id,
                    protocol.cli_inbox_path(self._files_dir, name),
                    approved_relays=self._approve_relays,
                )
            )
        except ProtocolError as exc:
            # An inline file may already be on its way; completion or the timeout decides.
            logger.info("simplex: accepting file %s not confirmed (%s)", item.file_id, exc)
            return
        logger.info("simplex: file offer accepted file=%s item=%s", item.file_id, item.external_id)
        if frame.type == "rcvFileAcceptedSndCancelled":
            logger.info("simplex: file %s accepted but sender cancelled", item.file_id)
            self._file_failed(item.file_id, item.contact_id, user_id)

    def _on_file_event(self, ev: protocol.FileEvent) -> None:
        if self._inbox is None:
            return
        logger.info("simplex: file event %s file=%s", ev.type, ev.file_id)
        pend = self._pending.get(ev.file_id) if ev.file_id is not None else None
        contact_id = ev.contact_id or (pend.contact_id if pend else None)
        user_id = self._store.find_owner(contact_id) if contact_id else None
        if contact_id is None or user_id is None:
            logger.warning("simplex: file event %s from unknown contact ignored", ev.type)
            return
        if ev.type == "rcvFileComplete":
            self._file_complete(ev, contact_id, user_id)
        else:
            self._file_failed(ev.file_id, contact_id, user_id)

    def _file_complete(self, ev: protocol.FileEvent, contact_id: str, user_id: uuid.UUID) -> None:
        assert self._inbox is not None
        pend = self._pending.pop(ev.file_id, None) if ev.file_id is not None else None
        try:
            if ev.file_path is None or ev.external_id is None:
                raise inbox_mod.IntakeError("incomplete_event")
            reported = ev.file_path
            if (
                posixpath.isabs(reported)
                and posixpath.dirname(posixpath.normpath(reported)) != self._files_dir
            ):
                raise inbox_mod.IntakeError("wrong_dir")
            name = inbox_mod.intake_file(self._inbox, reported)
        except inbox_mod.IntakeError as exc:
            logger.warning("simplex: received file refused file=%s (%s)", ev.file_id, exc)
            if pend is not None:
                inbox_mod.delete_quiet(self._inbox / pend.name)
            self._send(contact_id, user_id, REPLY_NOT_RECEIVED)
            return
        try:
            message_id = self._store.insert_file_message(
                user_id,
                ev.external_id,
                ev.caption,
                protocol.sanitize_file_name(ev.file_name),
                ev.sent_at or self._now(),
                name,
            )
        except Exception as exc:  # noqa: BLE001 - no plaintext may linger without a job
            logger.error("simplex: storing file message failed (%s)", type(exc).__name__)
            inbox_mod.delete_quiet(self._inbox / name)
            self._send(contact_id, user_id, REPLY_NOT_RECEIVED)
            return
        if message_id is None:
            logger.info("simplex: redelivered file item %s skipped", ev.external_id)
            inbox_mod.delete_quiet(self._inbox / name)
            return
        logger.info("simplex: file stored file=%s message=%s", ev.file_id, message_id)

    def _file_failed(self, file_id: int | None, contact_id: str, user_id: uuid.UUID) -> None:
        assert self._inbox is not None
        pend = self._pending.pop(file_id, None) if file_id is not None else None
        if pend is None:
            return  # nothing we accepted (or already answered)
        inbox_mod.delete_quiet(self._inbox / pend.name)
        try:
            self._send(contact_id, user_id, REPLY_NOT_RECEIVED)
        except ProtocolError as exc:  # at most once; must not end the session
            logger.warning("simplex: failure reply not sent (%s)", exc)

    def _on_chat_error(self, info: protocol.ChatErrorInfo) -> None:
        """A chatError event: fail a pending file at once, else log the type name once."""
        kind = info.error_type or "unknown"
        pend = self._pending.get(info.file_id) if info.file_id is not None else None
        if info.file_id is None or pend is None:
            if kind not in self._seen_errors:
                self._seen_errors.add(kind)
                logger.info("simplex: chat error %s", kind)
            else:
                logger.debug("simplex: chat error %s", kind)
            return
        assert self._inbox is not None
        logger.info("simplex: file %s failed (%s)", info.file_id, kind)
        try:
            self._c.request(protocol.cmd_cancel_file(info.file_id))
        except ProtocolError as exc:  # may already be reset by the CLI: harmless
            logger.debug("simplex: cancelling file %s failed (%s)", info.file_id, exc)
        user_id = self._store.find_owner(pend.contact_id)
        if user_id is None:
            self._pending.pop(info.file_id, None)
            inbox_mod.delete_quiet(self._inbox / pend.name)
            return
        self._file_failed(info.file_id, pend.contact_id, user_id)

    def _expire_files(self) -> None:
        now = self._now()
        for file_id, pend in list(self._pending.items()):
            if pend.deadline > now:
                continue
            logger.info("simplex: file %s timed out", file_id)
            try:
                self._c.request(protocol.cmd_cancel_file(file_id))
            except ProtocolError as exc:
                logger.info("simplex: cancelling file %s failed (%s)", file_id, exc)
            self._file_failed(file_id, pend.contact_id, pend.user_id)

    def drain_outbox(self) -> None:
        """Send the replies the job runner queued (at most once: a failed send is dropped)."""
        if self._outbox is None:
            return
        while True:
            try:
                message_id, text = self._outbox.get_nowait()
            except queue.Empty:
                return
            target = self._store.contact_for_message(message_id)
            if target is None:
                logger.info("simplex: no contact for reply to message %s", message_id)
                continue
            user_id, contact_id = target
            try:
                self._send(contact_id, user_id, text)
            except ProtocolError as exc:
                logger.warning("simplex: reply to message %s not sent (%s)", message_id, exc)

    def _on_connected(self, contact: protocol.ContactRef) -> None:
        now = self._now()
        owner = self._store.owner_contact_id()
        if owner is not None and contact.contact_id == owner:
            return
        row = self._store.find_invited(contact.conn_id, now) if contact.conn_id else None
        if row is None:
            logger.warning("simplex: unmatched contact %s removed", contact.contact_id)
            self._delete_contact(contact.contact_id)
            return
        if row.kind == "stranger":
            # Stays unbound: its first message is ignored and the contact is deleted (D-D).
            self._store.mark_connected(row.id, now)
            logger.info("simplex: stranger-test contact %s connected", contact.contact_id)
            return
        bound, old = self._store.bind_owner(contact.contact_id, row.name, row.replace)
        if not bound:
            logger.warning("simplex: owner already paired, contact %s removed", contact.contact_id)
            self._store.mark_failed(row.id, now)
            self._delete_contact(contact.contact_id)
            return
        if old is not None:
            self._delete_contact(old)
        self._store.mark_connected(row.id, now)
        self.paired = True
        logger.info("simplex: owner paired with contact %s", contact.contact_id)

    def _on_deleted_by_contact(self, contact_id: str) -> None:
        if self._store.clear_owner_contact(contact_id):
            self.paired = False
            logger.warning("simplex: owner contact %s deleted the chat; not paired", contact_id)
        else:
            logger.info("simplex: contact %s deleted the chat", contact_id)
