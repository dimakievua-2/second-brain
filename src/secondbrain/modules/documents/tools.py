"""Calls to poppler and Tesseract: fixed argument lists, no shell, minimal env, resource limits.

stderr is captured and dropped: never logged, never put into an exception. Failures carry a
reason code only (`timeout`, `exit_N`, `signal_N`, `missing_tool`).
"""

from __future__ import annotations

import logging
import re
import resource
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
CPU_MARGIN_SECONDS = 10
OMP_THREADS = 2

PDFINFO_TIMEOUT = 30
PDFTOTEXT_TIMEOUT = 30
PDFTOPPM_TIMEOUT = 60
TESSERACT_TIMEOUT = 120
CHECK_TIMEOUT = 10

REQUIRED_LANGS = ("deu", "ukr", "eng", "osd")

# Constant names inside the work dir; the original file name is never used.
PDF_NAME = "doc.pdf"
IMAGE_NAME = "image.bin"
PAGE_PNG = "page.png"


class ToolError(Exception):
    """A tool call failed. `reason` is a fixed code, safe for logs and `last_error`."""

    def __init__(self, tool: str, reason: str) -> None:
        super().__init__(f"{tool}: {reason}")
        self.tool = tool
        self.reason = reason


def _limits(timeout: int, mem_mb: int) -> Callable[[], None]:
    """Child-side limits: two setrlimit calls only (it runs between fork and exec)."""
    mem = mem_mb * MIB
    # CPU time is summed over threads (OMP_THREAD_LIMIT=2), so allow twice the wall-clock timeout.
    cpu = timeout * OMP_THREADS + CPU_MARGIN_SECONDS

    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))

    return apply


def run_tool(
    name: str,
    argv: Sequence[str],
    *,
    timeout: int,
    cwd: Path,
    mem_limit_mb: int,
    ok_codes: Sequence[int] = (0,),
) -> bytes:
    """Run one tool inside `cwd` (a private work subdir); return stdout."""
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "OMP_THREAD_LIMIT": str(OMP_THREADS),
        "HOME": str(cwd),
    }
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv list, shell=False
            list(argv),
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            cwd=cwd,
            env=env,
            # Accepted risk (plan): preexec_fn with threads; the function only calls setrlimit.
            # Alternative if it ever hangs: util-linux `prlimit` in the argv.
            preexec_fn=_limits(timeout, mem_limit_mb),  # noqa: PLW1509
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise _failed(name, "timeout") from None
    except FileNotFoundError:
        raise _failed(name, "missing_tool") from None
    except OSError:
        raise _failed(name, "exec_failed") from None
    if proc.returncode < 0:
        raise _failed(name, f"signal_{-proc.returncode}")
    if proc.returncode > 0 and proc.returncode not in ok_codes:
        raise _failed(name, f"exit_{proc.returncode}")
    return proc.stdout


def _failed(name: str, reason: str) -> ToolError:
    logger.warning("tool %s failed (%s)", name, reason)
    return ToolError(name, reason)


_PAGES = re.compile(rb"^Pages:\s+(\d+)\s*$", re.M)


def parse_pdfinfo(raw: bytes) -> int:
    match = _PAGES.search(raw)
    if match is None:
        raise ToolError("pdfinfo", "no_page_count")
    return int(match.group(1))


class Tools:
    """The tool calls used by the extractor; the handler gets a fake of this in unit tests."""

    def __init__(self, mem_limit_mb: int, ocr_langs: str) -> None:
        self._mem = mem_limit_mb
        self._langs = ocr_langs

    def _run(self, name: str, argv: Sequence[str], timeout: int, cwd: Path) -> bytes:
        return run_tool(name, argv, timeout=timeout, cwd=cwd, mem_limit_mb=self._mem)

    def pdf_pages(self, cwd: Path) -> int:
        out = self._run("pdfinfo", ["pdfinfo", PDF_NAME], PDFINFO_TIMEOUT, cwd)
        return parse_pdfinfo(out)

    def pdf_text(self, cwd: Path, page: int) -> bytes:
        n = str(page)
        argv = ["pdftotext", "-f", n, "-l", n, "-enc", "UTF-8", PDF_NAME, "-"]
        return self._run("pdftotext", argv, PDFTOTEXT_TIMEOUT, cwd)

    def render_page(self, cwd: Path, page: int) -> None:
        n = str(page)
        argv = ["pdftoppm", "-r", "300", "-gray", "-png", "-singlefile", "-f", n, "-l", n]
        self._run("pdftoppm", [*argv, PDF_NAME, "page"], PDFTOPPM_TIMEOUT, cwd)

    def ocr(self, cwd: Path, image: str) -> bytes:
        argv = ["tesseract", image, "stdout", "-l", self._langs, "--psm", "1", "tsv"]
        return self._run("tesseract", argv, TESSERACT_TIMEOUT, cwd)


def parse_langs(raw: bytes) -> set[str]:
    langs = set()
    for line in raw.decode("utf-8", errors="replace").splitlines()[1:]:
        line = line.strip()
        if line:
            langs.add(line)
    return langs


def check_ocr_tools(mem_limit_mb: int, cwd: Path) -> str:
    """'ok' when Tesseract lists deu, ukr, eng, osd and pdftoppm runs; else 'missing'."""
    try:
        out = run_tool(
            "tesseract",
            ["tesseract", "--list-langs"],
            timeout=CHECK_TIMEOUT,
            cwd=cwd,
            mem_limit_mb=mem_limit_mb,
        )
        # Tesseract prints the list on stdout (older builds on stderr, which we drop).
        if not set(REQUIRED_LANGS) <= parse_langs(out):
            return "missing"
        # `pdftoppm -v` prints its version on stderr and exits 0.
        run_tool(
            "pdftoppm",
            ["pdftoppm", "-v"],
            timeout=CHECK_TIMEOUT,
            cwd=cwd,
            mem_limit_mb=mem_limit_mb,
            ok_codes=(0, 99),  # poppler tools may exit 99 after printing the version
        )
    except ToolError:
        return "missing"
    return "ok"
