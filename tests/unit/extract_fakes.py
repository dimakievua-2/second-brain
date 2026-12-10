"""Fakes for the extract tests: in-memory page repo, scripted tools, a TSV builder."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from doc_fakes import FakeCrypto, FakeRepo

from secondbrain.modules.documents.pages import PageCounts, SearchHit, StoredPage
from secondbrain.modules.documents.store import FileStore
from secondbrain.modules.documents.tools import ToolError

TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def tsv(*lines: str, conf: float = 90.0) -> bytes:
    """One paragraph, one line per argument, words split on spaces."""
    rows = [TSV_HEADER]
    for line_no, line in enumerate(lines, start=1):
        for word_no, word in enumerate(line.split(), start=1):
            rows.append(f"5\t1\t1\t1\t{line_no}\t{word_no}\t0\t0\t1\t1\t{conf}\t{word}")
    return ("\n".join(rows) + "\n").encode()


class FakePages:
    """Stands in for SqlPageRepo; `fail_commit_at` simulates a crash while storing a page."""

    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo
        self.status: dict[uuid.UUID, str] = {}
        self.rows: dict[tuple[uuid.UUID, int], dict] = {}
        self.first_message: dict[uuid.UUID, uuid.UUID] = {}
        self.enqueued: list[tuple[uuid.UUID, bool]] = []
        self.open_jobs: set[uuid.UUID] = set()
        self.log: list[str] = []

    def get_status(self, document_id):
        return self.status.get(document_id)

    def set_status(self, document_id, status):
        self.status[document_id] = status

    def stored_pages(self, document_id):
        out = []
        for (doc, no), r in sorted(self.rows.items(), key=lambda kv: kv[0][1]):
            if doc == document_id:
                out.append(StoredPage(no, r["method"], r["note"], bool(r["text"])))
        return out

    def upsert_page(self, document_id, page_no, text, method, confidence, note):
        self.log.append(f"upsert {page_no}")
        self.rows[(document_id, page_no)] = {
            "text": text,
            "method": method,
            "confidence": confidence,
            "note": note,
        }

    def counts(self, document_id):
        rows = [r for (d, _), r in self.rows.items() if d == document_id]
        with_text = [r for r in rows if r["text"]]
        return PageCounts(
            len(with_text),
            sum(1 for r in with_text if r["method"] == "ocr"),
            sum(1 for r in rows if r["note"] == "ocr_failed"),
            any(r["note"] == "ocr_skipped_limit" for r in rows),
        )

    def first_message_id(self, document_id):
        return self.first_message.get(document_id)

    def pending_ids(self):
        return [d for d, s in self.status.items() if s == "pending"]

    def failed_ids(self):
        return [d for d, s in self.status.items() if s == "failed"]

    def has_open_extract_job(self, document_id):
        return document_id in self.open_jobs

    def enqueue_extract(self, document_id, notify):
        self.enqueued.append((document_id, notify))
        self.open_jobs.add(document_id)

    def mark_retry(self, document_id):
        for (d, _), r in self.rows.items():
            if d == document_id and r["note"] == "ocr_failed":
                r["note"] = "ocr_retry"
        self.status[document_id] = "pending"

    def pages(self, document_id, page=None):
        return [
            (no, r["text"])
            for (d, no), r in sorted(self.rows.items(), key=lambda kv: kv[0][1])
            if d == document_id and (page is None or no == page)
        ]

    def search(self, query):
        return [
            SearchHit(d, no, r["method"], 0.5)
            for (d, no), r in self.rows.items()
            if query.lower() in r["text"].lower()
        ]


class FakeTools:
    """Scripted pdfinfo/pdftotext/pdftoppm/tesseract. Failures: {(tool, page): reason}."""

    def __init__(self, total: int = 1) -> None:
        self.total = total
        self.native: dict[int, str] = {}
        self.ocr_out: dict[int, bytes] = {}
        self.fail: dict[tuple[str, int], str] = {}
        self.calls: list[tuple[str, int | None]] = []
        self.cwds: list[Path] = []
        self.on_ocr = lambda: None
        self._rendered = 1

    def _maybe_fail(self, tool: str, page: int) -> None:
        reason = self.fail.get((tool, page))
        if reason:
            raise ToolError(tool, reason)

    def pdf_pages(self, cwd):
        self.calls.append(("pdfinfo", None))
        self.cwds.append(cwd)
        assert (cwd / "doc.pdf").exists()
        self._maybe_fail("pdfinfo", 0)
        return self.total

    def pdf_text(self, cwd, page):
        self.calls.append(("pdftotext", page))
        self._maybe_fail("pdftotext", page)
        return self.native.get(page, "").encode()

    def render_page(self, cwd, page):
        self.calls.append(("pdftoppm", page))
        self._maybe_fail("pdftoppm", page)
        self._rendered = page

    def ocr(self, cwd, image):
        page = 1 if image == "image.bin" else self._rendered
        if image == "image.bin":
            assert (cwd / image).exists()
        self.calls.append(("tesseract", page))
        self._maybe_fail("tesseract", page)
        self.on_ocr()
        return self.ocr_out.get(page, tsv())

    def ocr_pages(self) -> list[int]:
        return [p for t, p in self.calls if t == "tesseract"]


class Env:
    """Everything an ExtractHandler needs, with one stored document."""

    def __init__(self, tmp_path: Path, mime: str = "application/pdf") -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.repo = FakeRepo()
        self.pages = FakePages(self.repo)
        self.crypto = FakeCrypto()
        self.store = FileStore(tmp_path / "files", bytes(range(32)), self.crypto)
        self.work = tmp_path / "work"
        self.work.mkdir()
        data = b"%PDF-1.7 pretend " + uuid.uuid4().bytes
        src = tmp_path / "in.bin"
        src.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        stored = self.store.put(src, sha, len(data))
        self.message = self.repo.add_message("SECRET-NAME.pdf")
        rec = self.repo.record(self.message, sha, stored.storage_key, len(data), mime)
        self.doc_id = rec.doc.id
        self.pages.status[self.doc_id] = "pending"
        self.pages.first_message[self.doc_id] = self.message.id
        self.replies: list[tuple[uuid.UUID, str]] = []

    def reply(self, message_id, text):
        self.replies.append((message_id, text))
