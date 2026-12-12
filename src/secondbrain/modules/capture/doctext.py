"""Pure helpers for the model input of a file capture. Text is private: held in memory only."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

MARKER = "\n[…]"
CAPTION_FREE = 300  # caption characters that do not shrink the document limit
MIN_LIMIT = 1000
NAME_MAX = 40


def join_pages(pages: Sequence[str]) -> str:
    """Non-empty pages, in the given order, separated by a blank line."""
    return "\n\n".join(p.strip() for p in pages if p and p.strip())


def truncate(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters, with a marker when something was cut.

    Cut at a page boundary (blank line) inside the last 10 % of the allowed length, else at a line
    break inside that window, else hard.
    """
    if len(text) <= limit:
        return text
    allowed = max(limit - len(MARKER), 0)
    head = text[:allowed]
    window_start = allowed - allowed // 10
    cut = head.rfind("\n\n", window_start)
    if cut < 0:
        cut = head.rfind("\n", window_start)
    if cut > 0:
        head = head[:cut]
    return head.rstrip() + MARKER if head.strip() else MARKER.strip()[:limit]


def effective_limit(caption: str | None, max_chars: int) -> int:
    """A caption longer than 300 characters takes its length from the document's share."""
    extra = max(len(caption or "") - CAPTION_FREE, 0)
    return max(max_chars - extra, min(MIN_LIMIT, max_chars))


def file_turn(caption: str | None, text: str, max_chars: int) -> str:
    """The user turn: `Message: …` and the (truncated) document text."""
    body = truncate(text, effective_limit(caption, max_chars))
    message = caption.strip() if caption and caption.strip() else "(none)"
    return f"Message: {message}\nDocument text:\n{body}"


def one_line(value: str, limit: int | None = None) -> str:
    line = " ".join(value.split())
    return line[:limit] if limit is not None else line


def draft_summary(extraction: dict[str, Any] | None) -> str:
    """The stored draft as short lines (only set fields). Used as `Original:` for a file draft."""
    data = extraction or {}
    lines: list[str] = []

    def add(label: str, value: object) -> None:
        if isinstance(value, str) and value.strip():
            lines.append(f"{label}: {one_line(value)}")

    add("Title", data.get("title"))
    when_text = data.get("when_text")
    if isinstance(when_text, str) and when_text.strip():
        add("When", when_text)
    else:
        when = data.get("when") or {}
        parts = [
            f"{k}={when[k]}"
            for k in ("day", "month", "year", "weekday", "time", "end_time")
            if isinstance(when, dict) and when.get(k) is not None
        ]
        if parts:
            lines.append("When: " + " ".join(parts))
    add("Where", data.get("location"))
    add("Organisation", data.get("organisation"))
    items = [one_line(i) for i in data.get("prep_items") or [] if isinstance(i, str) and i.strip()]
    if items:
        lines.append("Bring: " + ", ".join(items))
    duration = data.get("duration_min")
    if isinstance(duration, int) and not isinstance(duration, bool):
        lines.append(f"Duration: {duration} min")
    return "\n".join(lines)
