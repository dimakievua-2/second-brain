import io
import logging

import pytest
from doc_fakes import PDF_BYTES, T0, FakeCrypto, FakeJobStore, FakeRepo
from simplex_fakes import Clock

from secondbrain.logging_config import configure_logging
from secondbrain.modules.documents.ingest import IngestHandler
from secondbrain.modules.documents.store import FileStore
from secondbrain.modules.jobs.registry import JobKind
from secondbrain.modules.jobs.runner import MAX_ATTEMPTS, JobRunner

MARKERS = ("MARKER-MESSAGE-TEXT", "MARKER-CAPTION-TEXT", "MARKER-FILE-NAME")


@pytest.fixture
def log_stream():
    """A fresh configured `secondbrain` logger writing to a buffer."""
    logger = logging.getLogger("secondbrain")
    saved = (list(logger.handlers), logger.level, logger.propagate)
    logger.handlers = []
    buf = io.StringIO()
    configure_logging(stream=buf)
    yield buf
    logger.handlers, logger.level, logger.propagate = saved[0], saved[1], saved[2]


def test_configure_is_idempotent_one_line_format_no_propagation(log_stream):
    configure_logging(stream=io.StringIO())  # second call adds nothing
    logger = logging.getLogger("secondbrain.test")
    logger.info("hello %s", "world")
    lines = log_stream.getvalue().splitlines()
    assert len(lines) == 1
    assert "INFO secondbrain.test: hello world" in lines[0]
    assert logging.getLogger("secondbrain").propagate is False
    handlers = logging.getLogger("secondbrain").handlers
    ours = [h for h in handlers if hasattr(h, "_secondbrain_handler")]
    assert len(ours) == 1


def test_debug_is_not_shown_at_info(log_stream):
    logging.getLogger("secondbrain.x").debug("hidden")
    assert log_stream.getvalue() == ""


def test_markers_from_message_caption_and_file_name_never_reach_the_log(log_stream, tmp_path):
    # Job path: success, then retries ending in failure, with the markers where the app stores them.
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    crypto = FakeCrypto()
    repo = FakeRepo()
    store = FileStore(tmp_path / "files", bytes(range(32)), crypto)
    replies = []
    handler = IngestHandler(repo, store, inbox, lambda m, t: replies.append(t))
    message = repo.add_message(MARKERS[2] + ".pdf")
    from secondbrain.modules.documents import inbox as ib

    name = ib.new_inbox_name()
    (inbox / name).write_bytes(PDF_BYTES)
    clock = Clock(T0)
    jobs = FakeJobStore()
    runner = JobRunner(jobs, {"ingest_file": JobKind(handler, handler.on_final_failure)}, now=clock)
    jobs.add("ingest_file", {"message_id": str(message.id), "inbox_name": name})
    runner.run_once()  # success

    bad = repo.add_message(MARKERS[2] + ".pdf")
    jobs.add("ingest_file", {"message_id": str(bad.id), "inbox_name": ib.new_inbox_name()})
    for _ in range(MAX_ATTEMPTS):  # file missing every time -> retries -> failed
        runner.run_once()
        clock.advance(1000)
    out = log_stream.getvalue()
    assert "done" in out and "giving up" in out
    for marker in MARKERS:
        assert marker not in out
    assert replies[-1] == "Couldn't save the file, please send it again."


def test_health_filter_still_hides_access_lines():
    from secondbrain.main import _HEALTH_FILTER

    rec = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "GET /health HTTP/1.1", None, None
    )
    assert _HEALTH_FILTER.filter(rec) is False
