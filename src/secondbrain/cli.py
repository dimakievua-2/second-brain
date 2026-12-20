"""Command line tools.

`python -m secondbrain.cli simplex-pair [--name NAME] [--replace] [--stranger-test]`.
`python -m secondbrain.cli doc-verify (--all | <document id>)`: prints ok/refused with id and size.
`doc-extract (--pending | --retry-failed)`, `doc-search "<query>"` (ids only),
`doc-text <id> [--page N]`.
`ai-bench --models a,b [--repeat N] [--show-failures] < messages.jsonl`: compares local models.
`capture-stats [--since YYYY-MM-DD]`: counts of drafts by outcome and median time to card.
`events-backfill [--dry-run]`: events and reminders for confirmed captures without one (counts).

`google-check`: gets a service account token and lists one calendar event; prints one word
(ok, no_key_file, bad_key_file, calendar_id_missing, token_denied, calendar_not_shared,
no_permission, network).
`calendar-push-backfill [--dry-run]`: queue Calendar pushes for confirmed future events (counts).

The pairing link is printed to the terminal only (with a QR code). It is never logged.
"""

from __future__ import annotations

import argparse
import io
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol, TextIO

import httpx
import segno

from secondbrain.modules.ai.ollama import OllamaClient
from secondbrain.modules.channels.simplex.store import PairingInProgress, Store
from secondbrain.modules.documents.pages import PageRepo
from secondbrain.modules.documents.repo import DocumentRepo
from secondbrain.modules.documents.service import VerifyResult, verify_documents
from secondbrain.modules.documents.store import FileStore
from secondbrain.modules.events.backfill import BackfillRepo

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


def doc_verify(
    repo: DocumentRepo,
    store: FileStore,
    *,
    document_id: uuid.UUID | None,
    out: TextIO,
) -> int:
    """Decrypt each document and compare its hash. Prints id and size only; 1 if any refused."""
    ids = [document_id] if document_id is not None else repo.list_ids()

    def show(res: VerifyResult) -> None:
        size = "?" if res.size is None else f"{res.size} bytes"
        print(f"{'ok' if res.ok else 'refused'} {res.document_id} {size}", file=out)

    results = verify_documents(repo, store, ids, show)
    refused = sum(1 for r in results if not r.ok)
    print(f"{len(results)} checked, {refused} refused", file=out)
    return 1 if refused else 0


def _verify_from_settings(document_id: uuid.UUID | None) -> int:
    from sqlalchemy.orm import sessionmaker

    from secondbrain.config import load_settings
    from secondbrain.db.session import get_engine
    from secondbrain.modules.documents.keyring import Keyring, KeyringError
    from secondbrain.modules.documents.repo import SqlDocumentRepo

    settings = load_settings()
    # Own tmpfs copy of the keyring (and own gpg agent), removed on exit.
    keyring = Keyring(settings.secrets_dir, settings.gpg_tmp_dir, settings.file_gpg_recipient)
    try:
        keyring.open()
        store = FileStore(settings.files_dir, keyring.hmac_key, keyring)
    except KeyringError as exc:
        print(f"keys unusable: {exc}", file=sys.stderr)
        return 2
    try:
        repo = SqlDocumentRepo(sessionmaker(get_engine(), expire_on_commit=False))
        return doc_verify(repo, store, document_id=document_id, out=sys.stdout)
    finally:
        keyring.close()


def doc_extract(pages: PageRepo, *, retry_failed: bool, out: TextIO) -> int:
    """Queue `extract_text` (no reply) for pending, or with retry for failed, documents."""
    ids = pages.failed_ids() if retry_failed else pages.pending_ids()
    queued = 0
    for document_id in ids:
        if retry_failed:  # nothing is deleted: failed OCR pages are marked, stored pages stay
            pages.mark_retry(document_id)
        if pages.has_open_extract_job(document_id):
            continue
        pages.enqueue_extract(document_id, notify=False)
        queued += 1
    print(f"{queued} queued", file=out)
    return 0


def doc_search(pages: PageRepo, query: str, *, out: TextIO) -> int:
    """Ids, page numbers, method and rank only: never the text."""
    hits = pages.search(query)
    for hit in hits:
        print(f"{hit.document_id} {hit.page_no} {hit.method} {hit.rank:.3f}", file=out)
    print(f"{len(hits)} match(es)", file=out)
    return 0


def doc_text(pages: PageRepo, document_id: uuid.UUID, page: int | None, *, out: TextIO) -> int:
    """The owner's own text to the terminal. Never logged."""
    rows = pages.pages(document_id, page)
    if not rows:
        print("no text stored for this document/page", file=sys.stderr)
        return 1
    for page_no, text in rows:
        if page is None and len(rows) > 1:
            print(f"--- page {page_no} ---", file=out)
        print(text, file=out)
    return 0


def _page_repo():  # noqa: ANN202
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.documents.pages import SqlPageRepo

    return SqlPageRepo(sessionmaker(get_engine(), expire_on_commit=False))


def ai_bench(
    client: OllamaClient,
    source: str,
    models: list[str],
    *,
    repeat: int,
    show_failures: bool,
    out: TextIO,
    err: TextIO,
) -> int:
    """Compare local models on a private test set. Report has ids and numbers only. Exit 0 even
    when models score badly; 2 on a bad test set or an unreachable Ollama."""
    from secondbrain.modules.ai import bench
    from secondbrain.modules.ai.ollama import OllamaUnavailable

    try:
        cases = bench.parse_cases(source)
        reports = bench.run_bench(
            client, cases, models, repeat=repeat, show_failures=show_failures, progress=err
        )
    except bench.BenchInputError as exc:
        print(f"test set rejected: {exc}", file=err)
        return 2
    except OllamaUnavailable as exc:
        print(f"ollama not usable: {exc}", file=err)
        return 2
    finally:
        client.close()
    print(bench.render_report(reports, len(cases), repeat), file=out)
    if show_failures:
        print(bench.render_failures(reports), file=err)
    return 0


def capture_stats(
    rows_for: Callable[[datetime | None], list], since: str | None, *, out: TextIO
) -> int:
    """Numbers only. `since` is a Berlin-local date (midnight). 2 on a bad date."""
    from secondbrain.modules.capture import stats

    since_dt = None
    if since is not None:
        try:
            since_dt = stats.since_utc(since)
        except ValueError:
            print("--since must be a date like 2026-12-01", file=sys.stderr)
            return 2
    print(stats.render(stats.compute(rows_for(since_dt))), file=out)
    return 0


def _stats_rows(since: datetime | None) -> list:
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.capture.stats import fetch_rows

    return fetch_rows(sessionmaker(get_engine(), expire_on_commit=False), since)


def events_backfill(
    repo: BackfillRepo,
    timezone: str,
    *,
    dry_run: bool,
    out: TextIO,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Event rows (and reminders) for confirmed captures that have none. Counts only; 1 on error."""
    from secondbrain.modules.events.backfill import run_backfill

    try:
        result = run_backfill(repo, timezone, now(), dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - class name only, the message may hold text
        print(f"backfill failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(("dry run, nothing written. " if dry_run else "") + result.render(), file=out)
    return 0


def _backfill_from_settings(dry_run: bool) -> int:
    from sqlalchemy.orm import sessionmaker

    from secondbrain.config import load_settings
    from secondbrain.db.session import get_engine
    from secondbrain.modules.events.repo import SqlBackfillRepo

    tz = load_settings().app_timezone
    repo = SqlBackfillRepo(sessionmaker(get_engine(), expire_on_commit=False), tz)
    return events_backfill(repo, tz, dry_run=dry_run, out=sys.stdout)


GOOGLE_KEY_DEFAULT = "/run/sb-secrets/google_service_account.json"
_CHECK_WORDS = {"no_key_file", "bad_key_file", "calendar_not_shared", "no_permission"}


def _google_settings() -> tuple[str, str]:
    """Read from the environment only: the check must run without database settings."""
    return (
        os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE") or GOOGLE_KEY_DEFAULT,
        os.environ.get("GOOGLE_CALENDAR_ID", ""),
    )


def google_check(
    key_file: str, calendar_id: str, *, http: httpx.Client | None = None, out: TextIO
) -> int:
    """Token + one events.list call (one result). Prints exactly one word: ok, no_key_file,
    bad_key_file, calendar_id_missing, token_denied, calendar_not_shared, no_permission or network.
    No secrets."""
    from secondbrain.modules.google import calendar, errors, service_account

    word = "ok"
    own = http is None
    client = http or httpx.Client()
    cid = calendar_id.strip()
    try:
        if not cid or cid.lower() == "primary":
            word = "calendar_id_missing"
        else:
            key = service_account.read_key_file(key_file)
            tokens = service_account.ServiceAccountTokens(client, key)
            calendar.CalendarClient(client, tokens).check(cid)  # events.list, not calendars.get
    except errors.GoogleTemporary:
        word = "network"
    except errors.AuthExpired:
        word = "token_denied"
    except errors.GoogleError as exc:
        word = exc.code if exc.code in _CHECK_WORDS else "network"
    finally:
        if own:
            client.close()
    print(word, file=out)
    return 0 if word == "ok" else 1


class PushBackfillRepo(Protocol):
    def count_backfill(self, now: datetime) -> int: ...
    def enqueue_backfill(self, now: datetime) -> int: ...


def calendar_push_backfill(
    repo: PushBackfillRepo,
    enabled: tuple[bool, str],
    *,
    dry_run: bool,
    out: TextIO,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Queue `calendar_push` for confirmed future events without a Google id. Counts only."""
    if not enabled[0]:
        print(f"Google Calendar is not enabled ({enabled[1]}).", file=out)
        return 2
    try:
        if dry_run:
            print(f"dry run, nothing written. {repo.count_backfill(now())} to queue", file=out)
        else:
            queued = repo.enqueue_backfill(now())
            print(f"{queued} queued", file=out)
            if queued > 0:
                print(
                    "(the backend must have been restarted after the setup to process them)",
                    file=out,
                )
    except Exception as exc:  # noqa: BLE001 - class name only
        print(f"backfill failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


def _push_repo():  # noqa: ANN202
    from sqlalchemy.orm import sessionmaker

    from secondbrain.db.session import get_engine
    from secondbrain.modules.events.repo import SqlPushRepo

    return SqlPushRepo(sessionmaker(get_engine(), expire_on_commit=False))


def _ollama_client() -> OllamaClient:
    from secondbrain.config import load_settings

    s = load_settings()
    return OllamaClient(s.ollama_url, timeout=s.ollama_timeout_seconds, num_ctx=s.ollama_num_ctx)


def main(
    argv: Sequence[str] | None = None,
    store: Store | None = None,
    ai_client: OllamaClient | None = None,
    stdin: TextIO | None = None,
    stats_rows: Callable[[datetime | None], list] | None = None,
    backfill_repo: BackfillRepo | None = None,
    backfill_tz: str = "Europe/Berlin",
    google_http: httpx.Client | None = None,
    google_files: tuple[str, str] | None = None,
    push_repo: PushBackfillRepo | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="secondbrain.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    extract = sub.add_parser("doc-extract", help="queue text extraction for stored documents")
    mode = extract.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pending", action="store_true", help="documents with text_status pending")
    mode.add_argument("--retry-failed", action="store_true", help="redo documents that failed")
    search = sub.add_parser("doc-search", help="find pages by words (ids only)")
    search.add_argument("query")
    show = sub.add_parser("doc-text", help="print the stored text of a document")
    show.add_argument("document_id", type=uuid.UUID)
    show.add_argument("--page", type=int, help="one page only")
    verify = sub.add_parser("doc-verify", help="decrypt stored files and check their hashes")
    verify.add_argument("--all", action="store_true", help="check every document")
    verify.add_argument("document_id", nargs="?", type=uuid.UUID, help="check one document")
    pair = sub.add_parser("simplex-pair", help="pair the owner's phone with the bot")
    pair.add_argument("--name", help="display name for a newly created owner")
    pair.add_argument("--replace", action="store_true", help="replace an existing owner contact")
    pair.add_argument("--stranger-test", action="store_true", help="unbound test link (D-D check)")
    bench = sub.add_parser("ai-bench", help="compare local models on a test set read from stdin")
    bench.add_argument("--models", required=True, help="comma-separated Ollama tags")
    bench.add_argument("--repeat", type=int, default=1, help="runs of the whole set (default 1)")
    bench.add_argument(
        "--show-failures",
        action="store_true",
        help="print model output of failed items to stderr (private, don't paste)",
    )
    cstats = sub.add_parser("capture-stats", help="how the text capture flow performed")
    cstats.add_argument("--since", help="only messages from this date (YYYY-MM-DD, Berlin time)")
    backfill = sub.add_parser("events-backfill", help="events for confirmed captures without one")
    backfill.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    sub.add_parser("google-check", help="check the Google service account and calendar sharing")
    push = sub.add_parser("calendar-push-backfill", help="push future events to Google Calendar")
    push.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    args = parser.parse_args(argv)
    if args.command == "google-check":
        key_file, calendar_id = google_files or _google_settings()
        return google_check(key_file, calendar_id, http=google_http, out=sys.stdout)
    if args.command == "calendar-push-backfill":
        from secondbrain.modules.google.service_account import calendar_enabled

        key_file, calendar_id = google_files or _google_settings()
        return calendar_push_backfill(
            push_repo or _push_repo(),
            calendar_enabled(key_file, calendar_id),
            dry_run=args.dry_run,
            out=sys.stdout,
        )
    if args.command == "events-backfill":
        if backfill_repo is not None:
            return events_backfill(backfill_repo, backfill_tz, dry_run=args.dry_run, out=sys.stdout)
        return _backfill_from_settings(args.dry_run)
    if args.command == "capture-stats":
        return capture_stats(stats_rows or _stats_rows, args.since, out=sys.stdout)
    if args.command == "ai-bench":
        models = [m.strip() for m in args.models.split(",") if m.strip()]
        if not models:
            parser.error("--models needs at least one tag")
        if args.repeat < 1:
            parser.error("--repeat must be at least 1")
        return ai_bench(
            ai_client or _ollama_client(),
            (stdin or sys.stdin).read(),
            models,
            repeat=args.repeat,
            show_failures=args.show_failures,
            out=sys.stdout,
            err=sys.stderr,
        )
    if args.command == "doc-extract":
        return doc_extract(_page_repo(), retry_failed=args.retry_failed, out=sys.stdout)
    if args.command == "doc-search":
        return doc_search(_page_repo(), args.query, out=sys.stdout)
    if args.command == "doc-text":
        if args.page is not None and args.page < 1:
            parser.error("--page must be at least 1")
        return doc_text(_page_repo(), args.document_id, args.page, out=sys.stdout)
    if args.command == "doc-verify":
        if args.all == (args.document_id is not None):
            parser.error("doc-verify needs exactly one of --all or a document id")
        return _verify_from_settings(None if args.all else args.document_id)
    return simplex_pair(
        store or _build_store(),
        name=args.name,
        replace=args.replace,
        stranger_test=args.stranger_test,
        out=sys.stdout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
