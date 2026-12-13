"""Prompt for the extraction. The same prompt goes to every model. Examples are invented."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

SYSTEM_PROMPT = """\
You read one short message (German, Ukrainian or English) and fill a JSON object. Output JSON only.

Fields:
- intent: new_event (an appointment with a date or time to note), question, correction (changes \
an earlier draft, e.g. "no, at 5pm"), confirmation (yes/no/ok), or other. A reminder or task \
without any date or time ("Remember to ...", "Nicht vergessen ...") is other.
- title: short title in the message's language. location, organisation, document_role: null if \
not stated.
- prep_items: things to bring or prepare, each a few words. Empty list if none.
- duration_min: only if the message states a length.
- when_text: the date/time phrase exactly as written, or null.
- when: the parts of that phrase. NEVER calculate a date. Copy what is written:
  day (1-31), month (1-12), year (only if written), weekday (mon..sun, only if a weekday is named),
  week_offset (0 normally, also for "next Tuesday", "nächsten Dienstag", "наступного вівторка": \
that is the coming one; 1 only for "the week after next", "übernächste", "через тиждень"),
  day_offset (0 today, 1 tomorrow, 2 the day after tomorrow, only for such words),
  time (HH:MM, 24 h), end_time (HH:MM). Use null for every part that is not written.
- uncertain_fields: names of fields you had to guess. Prefer null and listing the field here to \
guessing.

Today's date is given below only to understand words like "today" and "tomorrow"."""

# (message, expected JSON) pairs; shown to the model as earlier turns.
EXAMPLES: list[tuple[str, dict]] = [
    (
        "Zahnarzt am 14. Januar um 9:30, Versicherungskarte mitbringen",
        {
            "intent": "new_event",
            "title": "Zahnarzt",
            "prep_items": ["Versicherungskarte"],
            "when_text": "am 14. Januar um 9:30",
            "when": {"day": 14, "month": 1, "time": "09:30"},
        },
    ),
    (
        "Зустріч з вчителем наступного вівторка о 16:00 у школі",
        {
            "intent": "new_event",
            "title": "Зустріч з вчителем",
            "location": "школа",
            "when_text": "наступного вівторка о 16:00",
            "when": {"weekday": "tue", "time": "16:00"},
        },
    ),
    (
        "Dinner with Sam tomorrow from 7pm to 9pm at Luigi's",
        {
            "intent": "new_event",
            "title": "Dinner with Sam",
            "location": "Luigi's",
            "when_text": "tomorrow from 7pm to 9pm",
            "when": {"day_offset": 1, "time": "19:00", "end_time": "21:00"},
        },
    ),
    (
        "Ich muss noch Brot kaufen",
        {"intent": "other", "title": "Brot kaufen", "uncertain_fields": ["when"]},
    ),
    (
        "No, make it 5pm",
        {
            "intent": "correction",
            "when_text": "5pm",
            "when": {"time": "17:00"},
        },
    ),
    (
        "Haircut next Friday at 14:30",
        {
            "intent": "new_event",
            "title": "Haircut",
            "when_text": "next Friday at 14:30",
            "when": {"weekday": "fri", "week_offset": 0, "time": "14:30"},
        },
    ),
    (
        "Yoga on Monday of the week after next at 18:00",
        {
            "intent": "new_event",
            "title": "Yoga",
            "when_text": "Monday of the week after next at 18:00",
            "when": {"weekday": "mon", "week_offset": 1, "time": "18:00"},
        },
    ),
    (
        "Remember to water the plants",
        {"intent": "other", "title": "water the plants"},
    ),
]

# Text mode only (not the correction or document prompts); invented.
QUESTION_EXAMPLES: list[tuple[str, dict]] = [
    (
        "Was habe ich nächste Woche?",
        {"intent": "question", "when_text": "nächste Woche", "when": {"week_offset": 1}},
    ),
    (
        "Що в мене завтра?",
        {"intent": "question", "when_text": "завтра", "when": {"day_offset": 1}},
    ),
    (
        "What's planned this week?",
        {"intent": "question", "when_text": "this week", "when": {"week_offset": 0}},
    ),
]

CORRECTION_SYSTEM = (
    "A draft exists. The user message lists the original text and the corrections so far. "
    "If the last correction changes or answers that draft, return the FULL updated extraction "
    "(all fields, not only the change) with intent correction. "
    "Use new_event only if it is a different event."
)

# (user turn, expected JSON) pairs for the correction mode; invented.
CORRECTION_EXAMPLES: list[tuple[str, dict]] = [
    (
        "Original: Meeting with Anna at the cafe\nCorrection: Tue 10:00",
        {
            "intent": "correction",
            "title": "Meeting with Anna",
            "location": "the cafe",
            "when_text": "Tue 10:00",
            "when": {"weekday": "tue", "week_offset": 0, "time": "10:00"},
        },
    ),
    (
        "Original: Zahnarzt am 14. Januar um 9:30, Versicherungskarte mitbringen\n"
        "Correction: nein, um 11 Uhr",
        {
            "intent": "correction",
            "title": "Zahnarzt",
            "prep_items": ["Versicherungskarte"],
            "when_text": "14. Januar um 11 Uhr",
            "when": {"day": 14, "month": 1, "time": "11:00"},
        },
    ),
    (
        "Original: Elternabend in der Schule\nCorrection: Donnerstag 19 Uhr",
        {
            "intent": "correction",
            "title": "Elternabend",
            "location": "Schule",
            "when_text": "Donnerstag 19 Uhr",
            "when": {"weekday": "thu", "week_offset": 0, "time": "19:00"},
        },
    ),
    (
        "Original: Team workshop on Saturday at 10\nCorrection: duration 2 hours",
        {
            "intent": "correction",
            "title": "Team workshop",
            "when_text": "Saturday at 10",
            "when": {"weekday": "sat", "week_offset": 0, "time": "10:00"},
            "duration_min": 120,
        },
    ),
]


DOC_SENTENCE = (
    "The user turn may include `Document text`: a letter or form the user received. "
    "Take the appointment from it. The `Message` line wins on conflicts. "
    "If the document names no appointment, the intent is other."
)

# Document mode only (a file with extracted text); invented.
DOC_EXAMPLE: tuple[str, dict] = (
    "Message: (none)\n"
    "Document text:\n"
    "Praxis Dr. Muster\n"
    "Beispielstraße 12, 12345 Musterstadt\n"
    "Einladung zur Vorsorgeuntersuchung\n"
    "Ihr Termin: Dienstag, 20.01.2026, 10:15 Uhr\n"
    "Bitte mitbringen: Versichertenkarte, Überweisung",
    {
        "intent": "new_event",
        "title": "Vorsorgeuntersuchung",
        "location": "Beispielstraße 12, 12345 Musterstadt",
        "organisation": "Praxis Dr. Muster",
        "document_role": "Einladung",
        "prep_items": ["Versichertenkarte", "Überweisung"],
        "when_text": "Dienstag, 20.01.2026, 10:15 Uhr",
        "when": {"day": 20, "month": 1, "year": 2026, "weekday": "tue", "time": "10:15"},
    },
)


def _base(system_extra: str, now: datetime, tz: str) -> list[dict[str, str]]:
    local = now.astimezone(ZoneInfo(tz))
    system = f"{SYSTEM_PROMPT}\nToday is {local:%A}, {local:%Y-%m-%d}."
    if system_extra:
        system += f"\n{system_extra}"
    messages = [{"role": "system", "content": system}]
    return messages


def _shots(messages: list[dict[str, str]], shots: list[tuple[str, dict]]) -> None:
    for example_text, expected in shots:
        messages.append({"role": "user", "content": example_text})
        messages.append({"role": "assistant", "content": json.dumps(expected, ensure_ascii=False)})


def build_messages(
    text: str, now: datetime, tz: str = "Europe/Berlin", *, document: bool = False
) -> list[dict[str, str]]:
    """`document=True`: the user turn holds `Document text` (adds a sentence and one example)."""
    messages = _base(DOC_SENTENCE if document else "", now, tz)
    _shots(messages, EXAMPLES)
    if document:
        _shots(messages, [DOC_EXAMPLE])
    else:
        _shots(messages, QUESTION_EXAMPLES)
    messages.append({"role": "user", "content": text})
    return messages


def build_correction_messages(
    original: str,
    corrections: list[str],
    now: datetime,
    tz: str = "Europe/Berlin",
) -> list[dict[str, str]]:
    """Correction mode: one user turn `Original: ... / Correction: ...` (earlier ones in order).

    `now` is the receive time of the newest message (it resolves "today"/"tomorrow").
    """
    messages = _base(CORRECTION_SYSTEM, now, tz)
    _shots(messages, EXAMPLES)
    _shots(messages, CORRECTION_EXAMPLES)
    turn = "\n".join([f"Original: {original}", *(f"Correction: {c}" for c in corrections)])
    messages.append({"role": "user", "content": turn})
    return messages
