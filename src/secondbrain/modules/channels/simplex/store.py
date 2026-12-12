"""Storage for the SimpleX adapter: a Protocol (faked in unit tests) and the SQLAlchemy version."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import AppUser, ChannelMessage, SimplexPairing
from secondbrain.modules.capture.intake import queue_file_capture, utcnow
from secondbrain.modules.capture.repo import SqlCaptureTx
from secondbrain.modules.jobs.store import enqueue

CHANNEL = "simplex"
ACTIVE_STATES = ("requested", "invited")
DEAD_STATES = ("cancelled", "expired", "failed")


class PairingInProgress(Exception):
    """A pairing of this kind is already waiting for a connection."""


@dataclass(frozen=True)
class PairingRow:
    id: uuid.UUID
    kind: str
    name: str | None
    replace: bool
    state: str
    invitation_link: str | None
    conn_id: str | None
    expires_at: datetime


class Store(Protocol):
    # messages
    def find_owner(self, contact_id: str) -> uuid.UUID | None: ...
    def insert_in(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> bool: ...
    def insert_out(self, user_id: uuid.UUID, text: str, sent_at: datetime) -> None: ...
    def insert_file_message(
        self,
        user_id: uuid.UUID,
        external_id: str,
        caption: str | None,
        file_name: str | None,
        received_at: datetime,
        inbox_name: str,
    ) -> uuid.UUID | None: ...
    def contact_for_message(self, message_id: uuid.UUID) -> tuple[uuid.UUID, str] | None: ...
    # owner binding
    def owner_paired(self) -> bool: ...
    def owner_contact_id(self) -> str | None: ...
    def bind_owner(
        self, contact_id: str, name: str | None, replace: bool
    ) -> tuple[bool, str | None]: ...
    def clear_owner_contact(self, contact_id: str) -> bool: ...
    # pairing (adapter side)
    def expire_stale(self, now: datetime) -> None: ...
    def requested_pairings(self, now: datetime) -> list[PairingRow]: ...
    def mark_invited(
        self, pairing_id: uuid.UUID, link: str, conn_id: str, now: datetime
    ) -> None: ...
    def mark_failed(self, pairing_id: uuid.UUID, now: datetime) -> None: ...
    def find_invited(self, conn_id: str, now: datetime) -> PairingRow | None: ...
    def invited_conn_ids(self, now: datetime) -> set[str]: ...
    def mark_connected(self, pairing_id: uuid.UUID, now: datetime) -> None: ...
    def dead_conns(self) -> list[tuple[uuid.UUID, str]]: ...
    def clear_conn(self, pairing_id: uuid.UUID) -> None: ...
    # pairing (CLI side)
    def create_pairing(
        self, kind: str, name: str | None, replace: bool, now: datetime, ttl: timedelta
    ) -> uuid.UUID: ...
    def get_pairing(self, pairing_id: uuid.UUID) -> PairingRow | None: ...
    def cancel_pairing(self, pairing_id: uuid.UUID, now: datetime) -> None: ...


def _row(p: SimplexPairing) -> PairingRow:
    return PairingRow(
        id=p.id,
        kind=p.kind,
        name=p.name,
        replace=p.replace,
        state=p.state,
        invitation_link=p.invitation_link,
        conn_id=p.conn_id,
        expires_at=p.expires_at,
    )


class SqlStore:
    """One short transaction per call."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    # messages
    def find_owner(self, contact_id: str) -> uuid.UUID | None:
        with self._sf() as s:
            return s.scalar(
                select(AppUser.id).where(
                    AppUser.simplex_contact_id == contact_id, AppUser.deleted_at.is_(None)
                )
            )

    def insert_in(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> bool:
        stmt = (
            pg_insert(ChannelMessage)
            .values(
                user_id=user_id,
                channel=CHANNEL,
                direction="in",
                external_id=external_id,
                text=text,
                received_at=received_at,
            )
            .on_conflict_do_nothing(
                index_elements=["channel", "external_id"],
                index_where=ChannelMessage.external_id.is_not(None),
            )
            .returning(ChannelMessage.id)
        )
        with self._sf.begin() as s:
            return s.execute(stmt).scalar_one_or_none() is not None

    def insert_out(self, user_id: uuid.UUID, text: str, sent_at: datetime) -> None:
        with self._sf.begin() as s:
            s.add(
                ChannelMessage(
                    user_id=user_id,
                    channel=CHANNEL,
                    direction="out",
                    text=text,
                    received_at=sent_at,
                )
            )

    def insert_file_message(
        self,
        user_id: uuid.UUID,
        external_id: str,
        caption: str | None,
        file_name: str | None,
        received_at: datetime,
        inbox_name: str,
    ) -> uuid.UUID | None:
        """Message row and `ingest_file` job in one transaction. None = already stored."""
        stmt = (
            pg_insert(ChannelMessage)
            .values(
                user_id=user_id,
                channel=CHANNEL,
                direction="in",
                external_id=external_id,
                text=caption,
                file_name=file_name,
                received_at=received_at,
            )
            .on_conflict_do_nothing(
                index_elements=["channel", "external_id"],
                index_where=ChannelMessage.external_id.is_not(None),
            )
            .returning(ChannelMessage.id)
        )
        with self._sf.begin() as s:
            message_id = s.execute(stmt).scalar_one_or_none()
            if message_id is None:
                return None
            enqueue(s, "ingest_file", {"message_id": str(message_id), "inbox_name": inbox_name})
            # Same transaction: the file is also a capture (the draft card comes from its text).
            queue_file_capture(SqlCaptureTx(s), user_id, message_id, utcnow())
            return message_id

    def contact_for_message(self, message_id: uuid.UUID) -> tuple[uuid.UUID, str] | None:
        with self._sf() as s:
            row = s.execute(
                select(AppUser.id, AppUser.simplex_contact_id)
                .join(ChannelMessage, ChannelMessage.user_id == AppUser.id)
                .where(
                    ChannelMessage.id == message_id,
                    AppUser.simplex_contact_id.is_not(None),
                    AppUser.deleted_at.is_(None),
                )
            ).first()
            return (row[0], row[1]) if row else None

    # owner binding
    def owner_paired(self) -> bool:
        return self.owner_contact_id() is not None

    def owner_contact_id(self) -> str | None:
        with self._sf() as s:
            return s.scalar(
                select(AppUser.simplex_contact_id)
                .where(AppUser.simplex_contact_id.is_not(None), AppUser.deleted_at.is_(None))
                .limit(1)
            )

    def bind_owner(
        self, contact_id: str, name: str | None, replace: bool
    ) -> tuple[bool, str | None]:
        """Returns (bound, old_contact_id). Refuses when an owner is set and replace is False."""
        with self._sf.begin() as s:
            paired = s.scalars(
                select(AppUser)
                .where(AppUser.simplex_contact_id.is_not(None), AppUser.deleted_at.is_(None))
                .with_for_update()
            ).first()
            if paired is not None:
                if not replace:
                    return False, None
                old = paired.simplex_contact_id
                paired.simplex_contact_id = None
                s.flush()
                paired.simplex_contact_id = contact_id
                return True, old
            user = s.scalars(
                select(AppUser)
                .where(AppUser.deleted_at.is_(None))
                .order_by(AppUser.created_at)
                .limit(1)
                .with_for_update()
            ).first()
            if user is None:
                user = AppUser(display_name=name or "Owner")
                s.add(user)
            user.simplex_contact_id = contact_id
            return True, None

    def clear_owner_contact(self, contact_id: str) -> bool:
        with self._sf.begin() as s:
            res = s.execute(
                update(AppUser)
                .where(AppUser.simplex_contact_id == contact_id)
                .values(simplex_contact_id=None)
            )
            return res.rowcount > 0

    # pairing, adapter side
    def expire_stale(self, now: datetime) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing)
                .where(SimplexPairing.state.in_(ACTIVE_STATES), SimplexPairing.expires_at <= now)
                .values(state="expired", invitation_link=None, updated_at=now)
            )

    def requested_pairings(self, now: datetime) -> list[PairingRow]:
        with self._sf() as s:
            rows = s.scalars(
                select(SimplexPairing).where(
                    SimplexPairing.state == "requested", SimplexPairing.expires_at > now
                )
            ).all()
            return [_row(r) for r in rows]

    def mark_invited(self, pairing_id: uuid.UUID, link: str, conn_id: str, now: datetime) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing)
                .where(SimplexPairing.id == pairing_id)
                .values(state="invited", invitation_link=link, conn_id=conn_id, updated_at=now)
            )

    def mark_failed(self, pairing_id: uuid.UUID, now: datetime) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing)
                .where(SimplexPairing.id == pairing_id)
                .values(state="failed", invitation_link=None, updated_at=now)
            )

    def find_invited(self, conn_id: str, now: datetime) -> PairingRow | None:
        with self._sf() as s:
            row = s.scalars(
                select(SimplexPairing).where(
                    SimplexPairing.state == "invited",
                    SimplexPairing.conn_id == conn_id,
                    SimplexPairing.expires_at > now,
                )
            ).first()
            return _row(row) if row else None

    def invited_conn_ids(self, now: datetime) -> set[str]:
        with self._sf() as s:
            return {
                c
                for c in s.scalars(
                    select(SimplexPairing.conn_id).where(
                        SimplexPairing.state == "invited",
                        SimplexPairing.expires_at > now,
                        SimplexPairing.conn_id.is_not(None),
                    )
                )
                if c
            }

    def mark_connected(self, pairing_id: uuid.UUID, now: datetime) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing)
                .where(SimplexPairing.id == pairing_id)
                .values(state="connected", invitation_link=None, updated_at=now)
            )

    def dead_conns(self) -> list[tuple[uuid.UUID, str]]:
        with self._sf() as s:
            rows = s.execute(
                select(SimplexPairing.id, SimplexPairing.conn_id).where(
                    SimplexPairing.state.in_(DEAD_STATES), SimplexPairing.conn_id.is_not(None)
                )
            ).all()
            return [(r[0], r[1]) for r in rows]

    def clear_conn(self, pairing_id: uuid.UUID) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing).where(SimplexPairing.id == pairing_id).values(conn_id=None)
            )

    # pairing, CLI side
    def create_pairing(
        self, kind: str, name: str | None, replace: bool, now: datetime, ttl: timedelta
    ) -> uuid.UUID:
        self.expire_stale(now)
        try:
            with self._sf.begin() as s:
                row = SimplexPairing(
                    kind=kind, name=name, replace=replace, state="requested", expires_at=now + ttl
                )
                s.add(row)
                s.flush()
                return row.id
        except IntegrityError:
            raise PairingInProgress(kind) from None

    def get_pairing(self, pairing_id: uuid.UUID) -> PairingRow | None:
        with self._sf() as s:
            row = s.get(SimplexPairing, pairing_id)
            return _row(row) if row else None

    def cancel_pairing(self, pairing_id: uuid.UUID, now: datetime) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(SimplexPairing)
                .where(SimplexPairing.id == pairing_id, SimplexPairing.state.in_(ACTIVE_STATES))
                .values(state="cancelled", invitation_link=None, updated_at=now)
            )
