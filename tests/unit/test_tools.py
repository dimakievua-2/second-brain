import logging
import resource
import shutil
import subprocess
from pathlib import Path

import pytest

from secondbrain.modules.documents import tools
from secondbrain.modules.documents.tools import (
    MIB,
    ToolError,
    Tools,
    check_ocr_tools,
    parse_langs,
    parse_pdfinfo,
    run_tool,
)

STDERR_MARKER = b"MARKER-from-stderr-text"


class Recorder:
    def __init__(self, returncode=0, stdout=b"out", raises=None):
        self.returncode, self.stdout, self.raises = returncode, stdout, raises
        self.kwargs = {}
        self.argv = None

    def __call__(self, argv, **kwargs):
        self.argv, self.kwargs = argv, kwargs
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, STDERR_MARKER)


def call(rec, monkeypatch, tmp_path, timeout=30, mem=1536):
    monkeypatch.setattr(tools.subprocess, "run", rec)
    return run_tool(
        "pdftotext", ["pdftotext", "a"], timeout=timeout, cwd=tmp_path, mem_limit_mb=mem
    )


def test_argv_list_no_shell_minimal_env_timeout(monkeypatch, tmp_path):
    rec = Recorder()
    assert call(rec, monkeypatch, tmp_path, timeout=42) == b"out"
    assert rec.argv == ["pdftotext", "a"]
    kw = rec.kwargs
    assert kw["shell"] is False and kw["timeout"] == 42
    assert kw["stdin"] == subprocess.DEVNULL and kw["capture_output"] is True
    assert kw["cwd"] == tmp_path
    assert kw["env"] == {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "OMP_THREAD_LIMIT": "2",
        "HOME": str(tmp_path),
    }
    assert callable(kw["preexec_fn"])


def test_rlimits_are_applied_in_the_child(monkeypatch, tmp_path):
    rec = Recorder()
    call(rec, monkeypatch, tmp_path, timeout=60, mem=2048)
    seen = []
    monkeypatch.setattr(resource, "setrlimit", lambda which, limits: seen.append((which, limits)))
    rec.kwargs["preexec_fn"]()
    assert (resource.RLIMIT_AS, (2048 * MIB, 2048 * MIB)) in seen
    # CPU time sums over threads: twice the timeout (OMP_THREAD_LIMIT=2) plus a margin
    assert (resource.RLIMIT_CPU, (130, 130)) in seen
    assert len(seen) == 2


@pytest.mark.parametrize(
    ("rec", "reason"),
    [
        (Recorder(raises=subprocess.TimeoutExpired("x", 1)), "timeout"),
        (Recorder(returncode=3), "exit_3"),
        (Recorder(returncode=-9), "signal_9"),
        (Recorder(raises=FileNotFoundError("nope")), "missing_tool"),
        (Recorder(raises=PermissionError("nope")), "exec_failed"),
    ],
)
def test_reason_codes_and_no_stderr_leak(rec, reason, monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as err:
        call(rec, monkeypatch, tmp_path)
    assert err.value.reason == reason and err.value.tool == "pdftotext"
    assert "MARKER" not in str(err.value) and "MARKER" not in caplog.text
    assert f"tool pdftotext failed ({reason})" in caplog.text


def test_parse_pdfinfo():
    assert parse_pdfinfo(b"Title: x\nPages:           12\nEncrypted: no\n") == 12
    with pytest.raises(ToolError):
        parse_pdfinfo(b"nothing here")


def test_tools_build_fixed_argvs(monkeypatch, tmp_path):
    rec = Recorder()
    monkeypatch.setattr(tools.subprocess, "run", rec)
    t = Tools(1536, "deu+ukr+eng")
    t.pdf_text(tmp_path, 3)
    assert rec.argv == ["pdftotext", "-f", "3", "-l", "3", "-enc", "UTF-8", "doc.pdf", "-"]
    t.render_page(tmp_path, 4)
    assert rec.argv == [
        "pdftoppm", "-r", "300", "-gray", "-png", "-singlefile", "-f", "4", "-l", "4",
        "doc.pdf", "page",
    ]  # fmt: skip
    t.ocr(tmp_path, "page.png")
    assert rec.argv == ["tesseract", "page.png", "stdout", "-l", "deu+ukr+eng", "--psm", "1", "tsv"]
    assert rec.kwargs["timeout"] == 120
    rec.stdout = b"Pages:   2\n"
    assert t.pdf_pages(tmp_path) == 2
    assert rec.argv == ["pdfinfo", "doc.pdf"]


def test_health_accepts_poppler_version_exit_99(monkeypatch, tmp_path):
    listing = b"List of available languages (4):\ndeu\neng\nosd\nukr\n"

    def fake(argv, **kwargs):
        code = 99 if argv[0] == "pdftoppm" else 0
        return subprocess.CompletedProcess(argv, code, listing, b"")

    monkeypatch.setattr(tools.subprocess, "run", fake)
    assert check_ocr_tools(1536, tmp_path) == "ok"
    # other exit codes of other tools stay failures
    with pytest.raises(ToolError):
        monkeypatch.setattr(
            tools.subprocess,
            "run",
            lambda argv, **kw: subprocess.CompletedProcess(argv, 99, b"", b""),
        )
        run_tool("pdftotext", ["pdftotext"], timeout=5, cwd=tmp_path, mem_limit_mb=256)


def test_parse_langs_and_health(monkeypatch, tmp_path):
    listing = b'List of available languages in "/x" (4):\ndeu\neng\nosd\nukr\n'
    assert parse_langs(listing) == {"deu", "eng", "osd", "ukr"}
    monkeypatch.setattr(tools.subprocess, "run", Recorder(stdout=listing))
    assert check_ocr_tools(1536, tmp_path) == "ok"
    no_ukr = b"List of available languages (3):\ndeu\neng\nosd\n"
    monkeypatch.setattr(tools.subprocess, "run", Recorder(stdout=no_ukr))
    assert check_ocr_tools(1536, tmp_path) == "missing"
    monkeypatch.setattr(tools.subprocess, "run", Recorder(raises=FileNotFoundError()))
    assert check_ocr_tools(1536, tmp_path) == "missing"


@pytest.mark.skipif(
    shutil.which("pdftotext") is None or shutil.which("pdfinfo") is None,
    reason="poppler-utils not installed",
)
def test_real_poppler_reads_a_generated_pdf(tmp_path: Path):
    stream = b"BT /F1 12 Tf 10 50 Td (Hello native) Tj ET"
    pdf = (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 100]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
        + b"4 0 obj<</Length %d>>stream\n" % len(stream)
        + stream
        + b"\nendstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"trailer<</Root 1 0 R/Size 6>>\n%%EOF\n"
    )
    (tmp_path / "doc.pdf").write_bytes(pdf)
    t = Tools(1536, "eng")
    assert t.pdf_pages(tmp_path) == 1
    assert b"Hello native" in t.pdf_text(tmp_path, 1)


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_real_tesseract_lists_languages(tmp_path: Path):
    state = check_ocr_tools(1536, tmp_path)
    assert state in ("ok", "missing")  # "ok" needs the deu/ukr/eng/osd data in the image
