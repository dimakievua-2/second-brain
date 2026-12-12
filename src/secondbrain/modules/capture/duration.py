"""Read an event length ("2 hours", "90 Minuten", "2 години") from a short reply. No model.

`find_duration` returns minutes only if the text holds exactly one distinct length. Phrases that are
not a length of the event (an offset like "in 2 hours", a reminder like "2 hours before", a clock
time like "14h00") are skipped. Never logs or stores the text.
"""

from __future__ import annotations

import re
from typing import NamedTuple

MAX_CHARS = 2000
MIN_MINUTES, MAX_MINUTES = 1, 1440

_NUM = r"\d+(?:[.,]\d+)?"
_LETTER_AFTER = r"(?![^\W\d_])"  # a unit must end at a word boundary (digits may follow: "2h30")
_LB = r"(?<![\d:])(?<!\d[.,])(?<!\d[-–])(?<![^\W\d_])"  # no digit/colon/range before

_HOUR = r"(?:hours|hour|hrs|hr|h|stunden|stunde|std\.?|години|година|годин|год\.?)" + _LETTER_AFTER
_MIN = r"(?:minutes|minute|minuten|mins|min\.?|хвилини|хвилина|хвилин|хв\.?)" + _LETTER_AFTER

# number + hour unit, optionally followed by a minutes phrase ("2 hours 30 minutes")
_HOURS_RE = re.compile(
    _LB + rf"(?P<hn>{_NUM})(?P<sp>\s*)(?P<hu>{_HOUR})"
    rf"(?:\s*(?:(?:and|und|і|та)\s+)?(?P<mn>{_NUM})\s*{_MIN})?"
)
_MINUTES_RE = re.compile(_LB + rf"(?P<mn>{_NUM})\s*{_MIN}")
# glued "2h30" / "2 h 30": a length only for N <= 12, MM 01-59 and no clock word next to it
_GLUED_RE = re.compile(_LB + r"(?P<h>\d{1,2})\s?h\s?(?P<m>\d{2})(?![\d:]|[.,]\d|[^\W\d_])")

_WORDS: dict[str, int] = {
    "half an hour": 30,
    "an hour and a half": 90,
    "one and a half hours": 90,
    "an hour": 60,
    "one hour": 60,
    "eine halbe stunde": 30,
    "halbe stunde": 30,
    "anderthalb stunden": 90,
    "eineinhalb stunden": 90,
    "eine stunde": 60,
    "півгодини": 30,
    "пів години": 30,
    "півтори години": 90,
    "одна година": 60,
    "годину": 60,
}
_WORDS_RE = re.compile(
    r"(?<![^\W\d_])(?P<w>"
    + "|".join(re.escape(w) for w in sorted(_WORDS, key=len, reverse=True))
    + r")"
    + _LETTER_AFTER
)

_FILLERS = frozenset(
    "about approx approximately roughly ca circa etwa ungefähr rund приблизно близько десь".split()
)
_OFFSET_BEFORE = frozenset("in через за nach after within".split())
_CLOCK_BEFORE = frozenset("um at gegen bis until till ab о об до".split())
_SKIP_AFTER = frozenset("before earlier later vorher früher später раніше пізніше до".split())
_CLOCK_WORDS = frozenset(["uhr", "am", "pm", "o'clock"])


class _Hit(NamedTuple):
    start: int
    end: int
    minutes: int | None  # None: a clock time, never a length


def _to_minutes(hours: float, minutes: float = 0.0) -> int:
    return int(hours * 60 + minutes + 0.5)


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def _word(token: str) -> str:
    return re.sub(r"^\W+|\W+$", "", token)


def _before_words(text: str, start: int) -> list[str]:
    return [_word(t) for t in text[:start].split()]


def _after_word(text: str, end: int) -> str:
    rest = text[end:].split(None, 1)
    return _word(rest[0]) if rest else ""


def _candidates(text: str) -> list[_Hit]:
    hits: list[_Hit] = []
    for m in _GLUED_RE.finditer(text):
        before = _before_words(text, m.start())
        near = {before[-1] if before else "", _after_word(text, m.end())}
        hours, mins = int(m["h"]), int(m["m"])
        ok = hours <= 12 and 1 <= mins <= 59 and not (near & _CLOCK_WORDS)
        hits.append(_Hit(m.start(), m.end(), hours * 60 + mins if ok else None))
    for m in _HOURS_RE.finditer(text):
        hours = _num(m["hn"])
        if m["mn"] is None:
            glued_clock = m["hu"] == "h" and not m["sp"] and hours >= 13 and "." not in m["hn"]
            minutes = None if glued_clock else _to_minutes(hours)
        else:
            minutes = _to_minutes(hours, _num(m["mn"]))
        hits.append(_Hit(m.start(), m.end(), minutes))
    hits += [
        _Hit(m.start(), m.end(), _to_minutes(0, _num(m["mn"]))) for m in _MINUTES_RE.finditer(text)
    ]
    hits += [_Hit(m.start(), m.end(), _WORDS[m["w"]]) for m in _WORDS_RE.finditer(text)]
    return hits


def _non_overlapping(hits: list[_Hit]) -> list[_Hit]:
    kept: list[_Hit] = []
    for h in sorted(hits, key=lambda h: (-(h.end - h.start), h.start)):  # longest first
        if all(h.end <= k.start or h.start >= k.end for k in kept):
            kept.append(h)
    return kept


def _is_length(text: str, hit: _Hit) -> bool:
    if hit.minutes is None:
        return False
    words = _before_words(text, hit.start)
    if words and words[-1] in _FILLERS:
        words = words[:-1]  # one filler at most
    if words and (words[-1] in _OFFSET_BEFORE or words[-1] in _CLOCK_BEFORE):
        return False
    return _after_word(text, hit.end) not in _SKIP_AFTER


def find_duration(text: str | None) -> int | None:
    """Minutes (1-1440) if `text` has exactly one distinct length phrase, else None."""
    if not text or not text.strip():
        return None
    norm = re.sub(r"\s+", " ", text[:MAX_CHARS].casefold()).strip()
    values = {h.minutes for h in _non_overlapping(_candidates(norm)) if _is_length(norm, h)}
    if len(values) != 1:
        return None
    (value,) = values
    assert value is not None
    return value if MIN_MINUTES <= value <= MAX_MINUTES else None
