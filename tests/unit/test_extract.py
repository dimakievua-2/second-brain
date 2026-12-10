import logging

import pytest
from extract_fakes import Env, FakeTools, tsv

from secondbrain.modules.documents.extract import (
    REPLY_FAILED,
    REPLY_NONE,
    ExtractHandler,
    sweep_work_dir,
)
from secondbrain.modules.jobs.registry import JobContinue, JobError, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

LONG = "This page has plenty of native text on it."


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def build(tmp_path, mime="application/pdf", pages=1, **opts):
    env = Env(tmp_path, mime)
    tools = FakeTools(pages)
    clock = Clock()
    opts.setdefault("slice_seconds", 10_000)
    handler = ExtractHandler(
        env.repo,
        env.pages,
        env.store,
        tools,
        env.reply,
        work_dir=env.work,
        clock=clock,
        **opts,
    )
    return env, tools, clock, handler


def run(env, handler, notify=True):
    handler({"document_id": str(env.doc_id), "notify": notify})


def rows(env):
    return {no: r for (_, no), r in env.pages.rows.items()}


def test_native_pdf(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2)
    tools.native = {1: LONG, 2: LONG + " two"}
    run(env, handler)
    r = rows(env)
    assert [r[1]["method"], r[2]["method"]] == ["native", "native"]
    assert r[1]["confidence"] is None and r[1]["note"] is None
    assert tools.ocr_pages() == []
    assert env.pages.status[env.doc_id] == "done"
    assert env.replies == [(env.message.id, "Text ready ✓ 2 pages (0 by OCR)")]


def test_scanned_page_uses_ocr_and_singular_reply(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.native = {1: "  \n "}
    tools.ocr_out = {1: tsv("Guten Tag Welt", conf=80)}
    run(env, handler)
    assert rows(env)[1] == {
        "text": "Guten Tag Welt",
        "method": "ocr",
        "confidence": 80.0,
        "note": None,
    }
    assert env.replies[-1][1] == "Text ready ✓ 1 page (1 by OCR)"


def test_mixed_pages_counts(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=3)
    tools.native = {1: LONG, 3: LONG}
    tools.ocr_out = {2: tsv("scanned words here")}
    run(env, handler)
    assert [rows(env)[n]["method"] for n in (1, 2, 3)] == ["native", "ocr", "native"]
    assert env.replies[-1][1] == "Text ready ✓ 3 pages (1 by OCR)"


def test_ocr_limit_keeps_native_text_and_says_so(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=4, ocr_max_pages=2)
    tools.native = {n: "x" for n in range(1, 5)}  # too short: wants OCR everywhere
    tools.ocr_out = {n: tsv(f"ocr text number {n}") for n in range(1, 5)}
    run(env, handler)
    r = rows(env)
    assert tools.ocr_pages() == [1, 2]
    assert [r[n]["note"] for n in (3, 4)] == ["ocr_skipped_limit"] * 2
    assert [r[n]["method"] for n in (3, 4)] == ["native", "native"]
    assert env.replies[-1][1] == (
        "Text ready ✓ 4 pages (2 by OCR)\nOnly the first 2 pages were OCR'd."
    )


def test_page_level_tool_failure_is_stored_and_the_job_goes_on(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=3)
    tools.native = {1: LONG, 3: LONG}
    tools.fail = {("tesseract", 2): "timeout"}
    run(env, handler)
    r = rows(env)
    assert r[2] == {"text": "", "method": "ocr", "confidence": None, "note": "ocr_failed"}
    assert r[1]["text"] and r[3]["text"]
    assert env.pages.status[env.doc_id] == "done"
    assert env.replies[-1][1] == "Text ready ✓ 2 pages (0 by OCR)\n1 page could not be read."


def test_pdftoppm_failure_is_page_level_too(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2)
    tools.native = {2: LONG}
    tools.fail = {("pdftoppm", 1): "signal_9"}
    run(env, handler)
    assert rows(env)[1]["note"] == "ocr_failed"
    assert env.pages.status[env.doc_id] == "done"


def test_all_pages_failed_ends_failed(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2)
    tools.fail = {("tesseract", 1): "exit_1", ("tesseract", 2): "timeout"}
    run(env, handler)
    assert env.pages.status[env.doc_id] == "failed"
    assert env.replies[-1][1] == REPLY_FAILED


def test_pdfinfo_timeout_is_document_level_retry(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.fail = {("pdfinfo", 0): "timeout"}
    with pytest.raises(JobError) as err:
        run(env, handler)
    assert not isinstance(err.value, PermanentJobError)
    assert err.value.reason == "pdfinfo_timeout"
    assert env.pages.rows == {} and env.pages.status[env.doc_id] == "pending"


@pytest.mark.parametrize("reason", ["exit_1", "signal_9", "no_page_count"])
def test_pdfinfo_deterministic_failure_is_permanent(tmp_path, reason):
    env, tools, _, handler = build(tmp_path)
    tools.fail = {("pdfinfo", 0): reason}
    with pytest.raises(PermanentJobError) as err:
        run(env, handler)
    assert err.value.reason == f"pdfinfo_{reason}"
    assert env.pages.rows == {}


def test_short_native_text_is_kept_when_ocr_finds_nothing(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.native = {1: "Ref 4711"}
    run(env, handler)  # OCR returns no words
    assert rows(env)[1] == {
        "text": "Ref 4711",
        "method": "native",
        "confidence": None,
        "note": None,
    }
    assert env.pages.status[env.doc_id] == "done"


def test_short_native_text_is_kept_when_ocr_fails_and_budget_counts_it(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2, ocr_max_pages=1)
    tools.native = {1: "Ref 4711", 2: "x"}
    tools.fail = {("tesseract", 1): "timeout"}
    run(env, handler)
    assert rows(env)[1]["text"] == "Ref 4711" and rows(env)[1]["note"] == "ocr_failed"
    assert rows(env)[2]["note"] == "ocr_skipped_limit"  # the failed attempt used the budget
    assert env.pages.status[env.doc_id] == "done"


def test_page_image_is_removed_between_pages(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2)
    seen = []
    original = tools.render_page

    def render(cwd, page):
        seen.append((cwd / "page.png").exists())  # must not exist before rendering
        original(cwd, page)
        (cwd / "page.png").write_bytes(b"png")

    tools.render_page = render
    run(env, handler)
    assert seen == [False, False]


def test_missing_tool_is_document_level(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.fail = {("tesseract", 1): "missing_tool"}
    with pytest.raises(JobError) as err:
        run(env, handler)
    assert err.value.reason == "tesseract_missing_tool"
    env2, tools2, _, handler2 = build(tmp_path / "b")
    tools2.fail = {("pdftotext", 1): "missing_tool"}
    with pytest.raises(JobError):
        run(env2, handler2)


def test_pdftotext_failure_falls_through_to_ocr(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.fail = {("pdftotext", 1): "timeout"}
    tools.ocr_out = {1: tsv("rescued by ocr")}
    run(env, handler)
    assert rows(env)[1]["text"] == "rescued by ocr"


def test_resume_after_failure_at_page_three(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=4)
    tools.native = {n: LONG for n in range(1, 5)}
    tools.fail = {("pdftotext", 3): "missing_tool"}
    with pytest.raises(JobError):
        run(env, handler)
    assert sorted(rows(env)) == [1, 2]  # committed page by page
    assert env.pages.status[env.doc_id] == "pending"
    tools.fail = {}
    tools.calls.clear()
    run(env, handler)
    assert [p for t, p in tools.calls if t == "pdftotext"] == [3, 4]  # 1 and 2 are not redone
    assert sorted(rows(env)) == [1, 2, 3, 4]
    assert env.replies == [(env.message.id, "Text ready ✓ 4 pages (0 by OCR)")]


def test_time_slices_continue_at_page_boundaries_and_reply_once(tmp_path):
    env, tools, clock, handler = build(tmp_path, pages=6, slice_seconds=50)
    tools.native = {}  # every page is scanned
    tools.ocr_out = {n: tsv(f"page {n} words here") for n in range(1, 7)}
    tools.on_ocr = lambda: setattr(clock, "t", clock.t + 30)  # 30 s per OCR page
    slices = 0
    while True:
        slices += 1
        before = set(rows(env))
        clock.t = 0  # each slice is a new job run
        try:
            run(env, handler)
        except JobContinue:
            assert env.replies == []  # no reply while continuing
            assert env.pages.status[env.doc_id] == "pending"
            assert len(set(rows(env)) - before) == 2  # 30 s, 60 s >= 50 s: two pages per slice
            continue
        break
    assert slices == 3
    assert ocr_once(tools) == [1, 2, 3, 4, 5, 6]
    assert env.pages.status[env.doc_id] == "done"
    assert env.replies == [(env.message.id, "Text ready ✓ 6 pages (6 by OCR)")]


def ocr_once(tools):
    return tools.ocr_pages()


def test_slices_take_ocr_budget_and_failed_counts_from_stored_rows(tmp_path):
    env, tools, clock, handler = build(tmp_path, pages=4, slice_seconds=1, ocr_max_pages=2)
    tools.ocr_out = {n: tsv(f"words on page {n}") for n in range(1, 5)}
    tools.on_ocr = lambda: setattr(clock, "t", clock.t + 5)
    tools.fail = {("tesseract", 2): "timeout"}
    for _ in range(10):
        clock.t = 0
        try:
            run(env, handler)
            break
        except JobContinue:
            pass
    r = rows(env)
    assert r[2]["note"] == "ocr_failed"  # a failed attempt uses up OCR budget
    assert [r[n]["note"] for n in (3, 4)] == ["ocr_skipped_limit"] * 2
    assert tools.ocr_pages() == [1, 2]
    assert env.replies[-1][1] == (
        "Text ready ✓ 1 page (1 by OCR)\n"
        "Only the first 2 pages were OCR'd.\n"
        "1 page could not be read."
    )
    assert len(env.replies) == 1  # only the last slice replies


def test_image_is_ocrd_directly(tmp_path):
    env, tools, _, handler = build(tmp_path, mime="image/jpeg")
    tools.ocr_out = {1: tsv("Ein Foto mit Text")}
    run(env, handler)
    assert ("pdfinfo", None) not in tools.calls
    assert rows(env)[1]["method"] == "ocr" and rows(env)[1]["text"] == "Ein Foto mit Text"
    assert env.replies[-1][1] == "Text ready ✓ 1 page (1 by OCR)"


def test_image_tool_failure_is_stored_as_failed_page(tmp_path):
    env, tools, _, handler = build(tmp_path, mime="image/png")
    tools.fail = {("tesseract", 1): "timeout"}
    run(env, handler)
    assert rows(env)[1]["note"] == "ocr_failed"
    assert env.pages.status[env.doc_id] == "failed"


@pytest.mark.parametrize("mime", ["image/heic", "image/heif", "application/zip"])
def test_heic_and_unknown_are_none_without_work_or_reply(tmp_path, mime):
    env, tools, _, handler = build(tmp_path, mime=mime)
    run(env, handler)
    assert env.pages.status[env.doc_id] == "none"
    assert tools.calls == [] and env.replies == [] and env.pages.rows == {}


def test_empty_text_is_none(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=2)
    run(env, handler)  # nothing native, OCR finds no words
    assert env.pages.status[env.doc_id] == "none"
    assert env.replies[-1][1] == REPLY_NONE
    assert sorted(rows(env)) == [1, 2]  # a row for every page, empty ones included


def test_backfill_sends_no_reply(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.native = {1: LONG}
    run(env, handler, notify=False)
    assert env.pages.status[env.doc_id] == "done" and env.replies == []


def test_not_pending_is_a_harmless_redelivery(tmp_path):
    env, tools, _, handler = build(tmp_path)
    env.pages.status[env.doc_id] = "done"
    run(env, handler)
    assert tools.calls == [] and env.replies == []


def test_refused_document_is_permanent_and_hook_marks_failed(tmp_path):
    env, tools, _, handler = build(tmp_path)
    path = env.store.path_for(env.repo.get(env.doc_id).storage_key)
    path.write_bytes(b"garbage")
    with pytest.raises(PermanentJobError) as err:
        run(env, handler)
    assert err.value.reason == "document_refused"
    assert tools.calls == []
    job = JobRecord(env.doc_id, "extract_text", {"document_id": str(env.doc_id), "notify": True}, 1)
    handler.on_final_failure(job)
    assert env.pages.status[env.doc_id] == "failed"
    assert env.replies == [(env.message.id, REPLY_FAILED)]


def test_final_failure_of_a_backfill_is_silent(tmp_path):
    env, _, _, handler = build(tmp_path)
    handler.on_final_failure(
        JobRecord(env.doc_id, "extract_text", {"document_id": str(env.doc_id), "notify": False}, 5)
    )
    assert env.pages.status[env.doc_id] == "failed" and env.replies == []


def test_bad_payload_and_missing_document_are_permanent(tmp_path):
    env, _, _, handler = build(tmp_path)
    for payload in ({}, {"document_id": "nope"}):
        with pytest.raises(PermanentJobError):
            handler(payload)
    import uuid

    with pytest.raises(PermanentJobError):
        handler({"document_id": str(uuid.uuid4())})


def test_no_file_store_is_a_retryable_error(tmp_path):
    env = Env(tmp_path)
    handler = ExtractHandler(env.repo, env.pages, None, FakeTools(), env.reply, work_dir=env.work)
    with pytest.raises(JobError) as err:
        run(env, handler)
    assert err.value.reason == "file_store_unavailable"
    assert not isinstance(err.value, PermanentJobError)


def test_missing_work_dir_never_falls_back_to_disk(tmp_path):
    env, tools, _, _ = build(tmp_path)
    handler = ExtractHandler(
        env.repo, env.pages, env.store, tools, env.reply, work_dir=tmp_path / "absent"
    )
    with pytest.raises(JobError) as err:
        run(env, handler)
    assert err.value.reason == "work_dir_missing"
    assert tools.calls == []


def test_work_dir_is_cleaned_after_success_failure_and_continue(tmp_path):
    env, tools, clock, handler = build(tmp_path, pages=3, slice_seconds=1)
    tools.native = {n: LONG for n in range(1, 4)}
    tools.on_ocr = lambda: None

    original = tools.pdf_text

    def slow(cwd, page):
        clock.t += 5
        return original(cwd, page)

    tools.pdf_text = slow
    with pytest.raises(JobContinue):
        run(env, handler)
    assert list(env.work.iterdir()) == []
    tools.fail = {("pdfinfo", 0): "exit_1"}
    with pytest.raises(JobError):
        run(env, handler)
    assert list(env.work.iterdir()) == []
    tools.fail = {}
    clock.t = 0
    tools.pdf_text = original
    run(env, handler)
    assert list(env.work.iterdir()) == []
    assert all(c.parent == env.work for c in tools.cwds)  # always a private subdir


def test_reply_goes_to_the_first_linked_message_and_failure_is_contained(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.native = {1: LONG}

    def boom(message_id, text):
        raise RuntimeError("outbox down")

    handler._reply = boom
    run(env, handler)  # does not raise
    assert env.pages.status[env.doc_id] == "done"
    env.pages.first_message[env.doc_id] = None  # no linked message: no reply, no error
    env.pages.status[env.doc_id] = "pending"
    handler._reply = env.reply
    run(env, handler)
    assert env.replies == []


def test_ocr_retry_pages_are_redone_once_and_others_kept(tmp_path):
    env, tools, _, handler = build(tmp_path, pages=3)
    tools.native = {1: LONG, 3: LONG}
    tools.fail = {("tesseract", 2): "timeout"}
    run(env, handler)
    assert env.pages.status[env.doc_id] == "done"
    env.pages.status[env.doc_id] = "failed"  # as `--retry-failed` would find it
    env.pages.mark_retry(env.doc_id)
    assert rows(env)[2]["note"] == "ocr_retry"
    tools.fail = {}
    tools.ocr_out = {2: tsv("now it reads")}
    tools.calls.clear()
    run(env, handler, notify=False)
    assert [p for t, p in tools.calls if t == "pdftotext"] == [2]
    assert rows(env)[2]["text"] == "now it reads" and rows(env)[2]["note"] is None
    assert tools.ocr_pages() == [2]


def test_retry_that_fails_again_is_not_looped(tmp_path):
    env, tools, _, handler = build(tmp_path)
    tools.fail = {("tesseract", 1): "timeout"}
    run(env, handler, notify=False)
    env.pages.mark_retry(env.doc_id)
    run(env, handler, notify=False)
    assert rows(env)[1]["note"] == "ocr_failed"
    assert tools.ocr_pages() == [1, 1]  # once per run
    assert env.pages.status[env.doc_id] == "failed"


def test_sweep_work_dir_removes_leftover_subdirs(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "doc.pdf").write_bytes(b"x")
    (tmp_path / "b").mkdir()
    assert sweep_work_dir(tmp_path) == 2
    assert list(tmp_path.iterdir()) == []
    assert sweep_work_dir(tmp_path / "missing") == 0


def test_marker_text_never_reaches_logs_errors_or_replies(tmp_path, caplog):
    marker = "ZEBRA-MARKER-4711"
    env, tools, _, handler = build(tmp_path, pages=3)
    tools.native = {1: f"{LONG} {marker}"}
    tools.ocr_out = {2: tsv(f"scan {marker} words"), 3: tsv("clean words here")}
    tools.fail = {("tesseract", 3): "timeout"}
    with caplog.at_level(logging.DEBUG):
        run(env, handler)
        env.pages.status[env.doc_id] = "pending"
        tools.fail = {("pdfinfo", 0): "exit_2"}
        with pytest.raises(JobError) as err:
            run(env, handler)
        handler.on_final_failure(
            JobRecord(env.doc_id, "extract_text", {"document_id": str(env.doc_id)}, 5)
        )
    assert marker not in caplog.text and marker not in str(err.value)
    assert all(marker not in text for _, text in env.replies)
    assert "SECRET-NAME" not in caplog.text
    assert str(env.doc_id) in caplog.text  # ids are what the log is for
