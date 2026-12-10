"""The `extract_text` job: stored document -> text per page in `document_page`.

Payload: `{"document_id": <uuid>, "notify": <bool>}`: ids only. Plaintext lives in memory and in a
private subdir of the tmpfs work dir (removed in `finally`), never on the volume. Every page is
committed on its own, so a retry or a next time slice continues where the last one stopped. After
`extract_slice_seconds` the handler stops at a page boundary with `JobContinue` so that a long
scan does not hold back `ingest_file` jobs. Logs hold ids, counts and reason codes, never text.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from secondbrain.modules.documents.pages import PageCounts, PageRepo
from secondbrain.modules.documents.repo import DocumentRepo
from secondbrain.modules.documents.service import open_document
from secondbrain.modules.documents.store import FileStore, TamperedDocument
from secondbrain.modules.documents.textclean import clean_text, needs_ocr, parse_tsv
from secondbrain.modules.documents.tools import IMAGE_NAME, PAGE_PNG, PDF_NAME, ToolError
from secondbrain.modules.jobs.registry import JobContinue, JobError, JobKind, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

logger = logging.getLogger(__name__)

KIND = "extract_text"

PDF_MIME = "application/pdf"
OCR_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})

REPLY_NONE = "No text found in this file."
REPLY_FAILED = "Couldn't read the text of this file."

Reply = Callable[[uuid.UUID, str], None]


class ToolBox(Protocol):
    def pdf_pages(self, cwd: Path) -> int: ...
    def pdf_text(self, cwd: Path, page: int) -> bytes: ...
    def render_page(self, cwd: Path, page: int) -> None: ...
    def ocr(self, cwd: Path, image: str) -> bytes: ...


def _plural(n: int, word: str = "page") -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def reply_text(result: str, counts: PageCounts, ocr_max_pages: int) -> str:
    extras = []
    if counts.skipped_limit:
        extras.append(f"Only the first {ocr_max_pages} pages were OCR'd.")
    if counts.ocr_failed:
        extras.append(
            f"{counts.ocr_failed} {'page' if counts.ocr_failed == 1 else 'pages'} "
            "could not be read."
        )
    if result == "failed":
        return REPLY_FAILED
    if result == "none":
        head = REPLY_NONE
    else:
        head = f"Text ready ✓ {_plural(counts.with_text)} ({counts.ocr_with_text} by OCR)"
    return "\n".join([head, *extras])


def sweep_work_dir(work_dir: str | Path) -> int:
    """Remove job subdirs left behind by a crash. Returns how many were removed."""
    root = Path(work_dir)
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


class ExtractHandler:
    def __init__(
        self,
        repo: DocumentRepo,
        pages: PageRepo,
        store: FileStore | None,
        tools: ToolBox,
        reply: Reply,
        *,
        work_dir: str | Path,
        text_min_chars: int = 25,
        ocr_max_pages: int = 30,
        slice_seconds: float = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._pages = pages
        self._store = store
        self._tools = tools
        self._reply = reply
        self._work_dir = Path(work_dir)
        self._min_chars = text_min_chars
        self._ocr_max = ocr_max_pages
        self._slice = slice_seconds
        self._clock = clock

    def kind(self) -> JobKind:
        return JobKind(self, self.on_final_failure)

    # -- job entry points -------------------------------------------------------------------

    def __call__(self, payload: dict[str, Any]) -> None:
        started = self._clock()
        try:
            document_id = uuid.UUID(str(payload["document_id"]))
        except (KeyError, ValueError):
            raise PermanentJobError("bad_payload") from None
        notify = payload.get("notify", True) is not False

        status = self._pages.get_status(document_id)
        if status is None:
            raise PermanentJobError("document_missing")
        if status != "pending":
            return  # a repeated delivery: nothing to do, no second reply
        doc = self._repo.get(document_id)
        if doc is None:
            raise PermanentJobError("document_missing")
        if doc.mime == PDF_MIME:
            is_pdf = True
        elif doc.mime in OCR_IMAGE_MIMES:
            is_pdf = False
        else:  # HEIC/HEIF (Tesseract can't read it) and anything unknown
            self._pages.set_status(document_id, "none")
            return

        if self._store is None:
            raise JobError("file_store_unavailable")
        try:
            data = open_document(self._repo, self._store, document_id)
        except TamperedDocument:
            raise PermanentJobError("document_refused") from None

        workdir = self._make_workdir()
        try:
            name = PDF_NAME if is_pdf else IMAGE_NAME
            (workdir / name).write_bytes(data)
            del data
            if is_pdf:
                self._run_pdf(document_id, workdir, started)
            else:
                self._run_image(document_id, workdir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        self._finish(document_id, notify, started)

    def on_final_failure(self, job: JobRecord) -> None:
        """Ids only: mark the document failed and tell the owner (unless it is a backfill)."""
        try:
            document_id = uuid.UUID(str(job.payload["document_id"]))
        except (KeyError, ValueError):
            return
        self._pages.set_status(document_id, "failed")
        if job.payload.get("notify", True) is not False:
            self._say(document_id, REPLY_FAILED)

    # -- steps --------------------------------------------------------------------------------

    def _make_workdir(self) -> Path:
        if not self._work_dir.is_dir():
            raise JobError("work_dir_missing")
        try:
            return Path(tempfile.mkdtemp(dir=self._work_dir))
        except OSError:
            raise JobError("work_dir_missing") from None

    def _run_pdf(self, document_id: uuid.UUID, workdir: Path, started: float) -> None:
        try:
            total = self._tools.pdf_pages(workdir)
        except ToolError as exc:
            code = f"{exc.tool}_{exc.reason}"
            # A broken or encrypted PDF will not get better: no five retries with backoff.
            if exc.reason.startswith(("exit_", "signal_")) or exc.reason == "no_page_count":
                raise PermanentJobError(code) from None
            raise JobError(code) from None
        stored = {p.page_no: p for p in self._pages.stored_pages(document_id)}
        if not stored:
            logger.info("extract: document %s start pages=%d", document_id, total)
        todo = [n for n in range(1, total + 1) if n not in stored or stored[n].note == "ocr_retry"]
        # OCR budget from stored rows: pages OCR was attempted on (retry rows are about to be
        # redone, so they don't count).
        ocr_used = sum(
            1
            for p in stored.values()
            if (p.method == "ocr" or p.note == "ocr_failed") and p.note != "ocr_retry"
        )
        for index, page_no in enumerate(todo):
            ocr_used += self._pdf_page(document_id, workdir, page_no, ocr_used < self._ocr_max)
            if index + 1 < len(todo) and self._clock() - started >= self._slice:
                logger.info(
                    "extract: document %s slice done pages=%d seconds=%d",
                    document_id,
                    len(stored) + index + 1,
                    int(self._clock() - started),
                )
                raise JobContinue()

    def _pdf_page(
        self, document_id: uuid.UUID, workdir: Path, page_no: int, ocr_allowed: bool
    ) -> int:
        """Store one page. Returns 1 if OCR was attempted (counts against the budget)."""
        native = ""
        try:
            native = clean_text(self._tools.pdf_text(workdir, page_no))
        except ToolError as exc:
            if exc.reason == "missing_tool":
                raise JobError("pdftotext_missing_tool") from None
        if not needs_ocr(native, self._min_chars):
            self._pages.upsert_page(document_id, page_no, native, "native", None, None)
            return 0
        if not ocr_allowed:
            self._pages.upsert_page(
                document_id, page_no, native, "native", None, "ocr_skipped_limit"
            )
            return 0
        image = workdir / PAGE_PNG
        image.unlink(missing_ok=True)  # never OCR the previous page's image
        try:
            self._tools.render_page(workdir, page_no)
            raw = self._tools.ocr(workdir, PAGE_PNG)
        except ToolError as exc:
            self._page_failed(document_id, page_no, exc, native)
            return 1
        finally:
            image.unlink(missing_ok=True)
        result = parse_tsv(raw)
        if not result.text and native:  # keep a short native text layer rather than nothing
            self._pages.upsert_page(document_id, page_no, native, "native", None, None)
        else:
            self._pages.upsert_page(
                document_id, page_no, result.text, "ocr", result.confidence, None
            )
        return 1

    def _run_image(self, document_id: uuid.UUID, workdir: Path) -> None:
        stored = {p.page_no: p for p in self._pages.stored_pages(document_id)}
        if 1 in stored and stored[1].note != "ocr_retry":
            return
        if not stored:
            logger.info("extract: document %s start pages=1", document_id)
        try:
            raw = self._tools.ocr(workdir, IMAGE_NAME)
        except ToolError as exc:
            self._page_failed(document_id, 1, exc)
            return
        result = parse_tsv(raw)
        self._pages.upsert_page(document_id, 1, result.text, "ocr", result.confidence, None)

    def _page_failed(
        self, document_id: uuid.UUID, page_no: int, exc: ToolError, native: str = ""
    ) -> None:
        """A page-level tool failure must not stop the document (a missing tool still does)."""
        if exc.reason == "missing_tool":
            raise JobError(f"{exc.tool}_missing_tool") from None
        if native:  # a short native text layer is still better than an empty page
            self._pages.upsert_page(document_id, page_no, native, "native", None, "ocr_failed")
        else:
            self._pages.upsert_page(document_id, page_no, "", "ocr", None, "ocr_failed")

    def _finish(self, document_id: uuid.UUID, notify: bool, started: float) -> None:
        counts = self._pages.counts(document_id)
        if counts.with_text > 0:
            result = "done"
        elif counts.ocr_failed > 0:
            result = "failed"
        else:
            result = "none"
        self._pages.set_status(document_id, result)
        logger.info(
            "extract: document %s done pages=%d native=%d ocr=%d failed_pages=%d seconds=%d "
            "result=%s",
            document_id,
            counts.with_text,
            counts.with_text - counts.ocr_with_text,
            counts.ocr_with_text,
            counts.ocr_failed,
            int(self._clock() - started),
            result,
        )
        if notify:
            self._say(document_id, reply_text(result, counts, self._ocr_max))

    def _say(self, document_id: uuid.UUID, text: str) -> None:
        try:
            message_id = self._pages.first_message_id(document_id)
            if message_id is not None:
                self._reply(message_id, text)
        except Exception as exc:  # noqa: BLE001 - at-most-once: a lost reply is not a failed job
            logger.warning("extract: reply not queued (%s)", type(exc).__name__)
