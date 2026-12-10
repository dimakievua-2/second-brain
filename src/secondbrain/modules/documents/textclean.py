"""Pure text helpers: cleaning, the native-vs-OCR decision and Tesseract TSV parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass

# C0 controls except \n and \t, plus DEL and C1 controls.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_text(value: str | bytes) -> str:
    """Safe for a PostgreSQL text column: no NUL, no invalid UTF-8, no control characters."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\x00", "").replace("�", "")
    return _CONTROL.sub("", value).strip()


def needs_ocr(text: str, min_chars: int) -> bool:
    """A page with fewer than `min_chars` non-whitespace characters has no usable native text."""
    return sum(1 for c in text if not c.isspace()) < min_chars


@dataclass(frozen=True)
class OcrResult:
    text: str
    confidence: float | None  # mean word confidence 0-100, None without words


def parse_tsv(raw: bytes | str) -> OcrResult:
    """Words (level 5) of Tesseract TSV output -> lines and paragraphs, mean confidence."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    lines: dict[tuple[int, int, int], list[str]] = {}
    confs: list[float] = []
    for row in raw.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        word = clean_text("\t".join(cols[11:]))
        if not word:
            continue
        try:
            key = (int(cols[2]), int(cols[3]), int(cols[4]))
            conf = float(cols[10])
        except ValueError:
            continue
        lines.setdefault(key, []).append(word)
        if conf >= 0:
            confs.append(conf)
    out: list[str] = []
    previous: tuple[int, int] | None = None
    for (block, par, _line), words in lines.items():
        if previous is not None and previous != (block, par):
            out.append("")
        out.append(" ".join(words))
        previous = (block, par)
    confidence = None
    if confs:
        confidence = round(min(100.0, max(0.0, sum(confs) / len(confs))), 1)
    return OcrResult(clean_text("\n".join(out)), confidence)
