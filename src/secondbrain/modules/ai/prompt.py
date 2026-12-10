"""Prompt for the extraction. The same prompt goes to every model. Examples are invented."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

SYSTEM_PROMPT = """\
You read one short message (German, Ukrainian or English) and fill a JSON object. Output JSON only.

Fields:
- intent: new_event (the user wants to note an appointment), question, correction (changes an \
earlier draft, e.g. "no, at 5pm"), confirmation (yes/no/ok), or other.
- title: short title in the message's language. location, organisation, document_role: null if \
not stated.
- prep_items: things to bring or prepare, each a few words. Empty list if none.
- duration_min: only if the message states a length.
- when_text: the date/time phrase exactly as written, or null.
- when: the parts of that phrase. NEVER calculate a date. Copy what is written:
  day (1-31), month (1-12), year (only if written), weekday (mon..sun, only if a weekday is named),
  week_offset (0 normally; 1 only for "the week after next", "übernächste", "через тиждень"),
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
]


def build_messages(text: str, now: datetime, tz: str = "Europe/Berlin") -> list[dict[str, str]]:
    local = now.astimezone(ZoneInfo(tz))
    system = f"{SYSTEM_PROMPT}\nToday is {local:%A}, {local:%Y-%m-%d}."
    messages = [{"role": "system", "content": system}]
    for example_text, expected in EXAMPLES:
        messages.append({"role": "user", "content": example_text})
        messages.append({"role": "assistant", "content": json.dumps(expected, ensure_ascii=False)})
    messages.append({"role": "user", "content": text})
    return messages
