"""Command line tools.

`python -m secondbrain.cli simplex-pair [--name NAME] [--replace] [--stranger-test]`.

The pairing link is printed to the terminal only (with a QR code). It is never logged.
"""

from __future__ import annotations

import argparse
import io
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TextIO

import segno

from secondbrain.modules.channels.simplex.store import PairingInProgress, Store

PAIRING_TTL = timedelta(minutes=10)
POLL_SECONDS = 1.0


def render_qr(link: str) -> str:
    buf = io.StringIO()
    segno.make(link, error="l").terminal(out=buf, compact=True)
    return buf.getvalue()


def simplex_pair(
    store: Store,
    *,
    name: str | None,
    replace: bool,
    stranger_test: bool,
    out: TextIO,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    ttl: timedelta = PAIRING_TTL,
) -> int:
    kind = "stranger" if stranger_test else "owner"
    if kind == "owner" and store.owner_paired() and not replace:
        print("Refused: an owner is already paired. Use --replace to pair a new phone.", file=out)
        return 2
    try:
        pairing_id = store.create_pairing(
            kind, name if kind == "owner" else None, replace and kind == "owner", now(), ttl
        )
    except PairingInProgress:
        print(
            "A pairing is already in progress. Wait for it to expire (10 min) and retry.", file=out
        )
        return 3

    if stranger_test:
        print(
            "TEST LINK: a second SimpleX profile may connect with it. Its messages are ignored\n"
            "and the contact is deleted. The owner binding is not touched.",
            file=out,
        )
    deadline = now() + ttl
    shown = False
    try:
        while True:
            row = store.get_pairing(pairing_id)
            if row is None or row.state in ("failed", "expired", "cancelled"):
                print("Pairing failed. Is the simplex container running?", file=out)
                return 1
            if row.state == "connected":
                print("paired" if kind == "owner" else "stranger test: connected", file=out)
                return 0
            if row.state == "invited" and row.invitation_link and not shown:
                print("Open this one-time link in the SimpleX app (or scan the QR code):", file=out)
                print(row.invitation_link, file=out)
                print(render_qr(row.invitation_link), file=out)
                print("Waiting up to 10 minutes ...", file=out)
                shown = True
            if now() >= deadline:
                store.cancel_pairing(pairing_id, now())
                print("timed out", file=out)
                return 1
            sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        store.cancel_pairing(pairing_id, now())  # the one-time link must not stay valid
        print("cancelled", file=out)
        return 130


def _build_store() -> Store:
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.channels.simplex.store import SqlStore

    return SqlStore(sessionmaker(get_engine(), expire_on_commit=False))


def main(argv: Sequence[str] | None = None, store: Store | None = None) -> int:
    parser = argparse.ArgumentParser(prog="secondbrain.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    pair = sub.add_parser("simplex-pair", help="pair the owner's phone with the bot")
    pair.add_argument("--name", help="display name for a newly created owner")
    pair.add_argument("--replace", action="store_true", help="replace an existing owner contact")
    pair.add_argument("--stranger-test", action="store_true", help="unbound test link (D-D check)")
    args = parser.parse_args(argv)
    return simplex_pair(
        store or _build_store(),
        name=args.name,
        replace=args.replace,
        stranger_test=args.stranger_test,
        out=sys.stdout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
