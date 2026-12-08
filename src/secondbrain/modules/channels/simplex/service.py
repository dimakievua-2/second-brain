"""Event handling for the SimpleX channel: allowlist, fixed replies, storage, pairing.

Logs hold ids, event type names and counts only: never message text, links or names.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from secondbrain.modules.channels.simplex import protocol
from secondbrain.modules.channels.simplex.client import Client
from secondbrain.modules.channels.simplex.protocol import Frame, IncomingItem, ProtocolError
from secondbrain.modules.channels.simplex.store import PairingRow, Store
from secondbrain.modules.channels.simplex.transport import TransportClosed

logger = logging.getLogger(__name__)

REPLY_TEXT = "Got it ✓"
REPLY_PING = "pong"
REPLY_FILES = "Files come in the next version."


def reply_for(item: IncomingItem) -> str:
    if item.kind != "text":
        return REPLY_FILES
    if (item.text or "").strip().lower() == "/ping":
        return REPLY_PING
    return REPLY_TEXT


def utcnow() -> datetime:
    return datetime.now(UTC)


class SimplexService:
    def __init__(self, client: Client, store: Store, now: Callable[[], datetime] = utcnow) -> None:
        self._c = client
        self._store = store
        self._now = now
        self._user_id: int | None = None
        self._gone: set[str] = set()  # contacts already deleted (avoid repeats)
        self.paired = False

    # ---- startup -------------------------------------------------------------------------

    def start(self) -> None:
        self._user_id = self._c.load_user()
        self.paired = self._store.owner_paired()
        self._reconcile()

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
        elif frame.type == "contactConnected":
            self._on_connected(protocol.parse_contact(frame))
        elif frame.type == "contactDeletedByContact":
            self._on_deleted_by_contact(protocol.parse_contact(frame).contact_id)
        elif frame.type == "receivedContactRequest":
            req_id = protocol.parse_contact_request_id(frame)
            logger.warning("simplex: unexpected contact request %s rejected", req_id)
            self._c.request(protocol.cmd_reject(req_id))
        else:
            logger.debug("simplex: ignored event type %s", frame.type)

    def _on_item(self, item: IncomingItem) -> None:
        user_id = self._store.find_owner(item.contact_id)
        if user_id is None:
            if item.contact_id not in self._gone:
                logger.warning("simplex: message from unknown contact %s ignored", item.contact_id)
                self._delete_contact(item.contact_id)
            return
        received_at = item.sent_at or self._now()
        if not self._store.insert_in(user_id, item.external_id, item.text, received_at):
            logger.info("simplex: redelivered item %s skipped", item.external_id)
            return
        reply = reply_for(item)
        self._c.request(protocol.cmd_send_text(item.contact_id, reply))
        self._store.insert_out(user_id, reply, self._now())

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
