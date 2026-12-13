"""`question_range` and the agenda text (T-023). Pure functions; all texts are invented."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from secondbrain.modules.ai.schema import When
from secondbrain.modules.events.query import AgendaItem, Range, bounds_utc, question_range
from secondbrain.modules.events.texts import agenda_text

TZ = "Europe/Berlin"
THU = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)  # Thu 10 Dec 2026, 10:00 in Berlin
MON = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
SUN = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


def rng(now: datetime, **parts) -> Range:
    return question_range(When(**parts), now, TZ)


@pytest.mark.parametrize(
    ("now", "parts", "start", "end", "label", "phrase"),
    [
        (
            THU,
            {"week_offset": 1},
            (2026, 12, 14),
            (2026, 12, 21),
            "Next week (14–20 Dec)",
            "next week (14–20 Dec)",
        ),
        (
            THU,
            {"week_offset": 0},
            (2026, 12, 10),
            (2026, 12, 14),
            "This week (until Sun 13 Dec)",
            "this week (until Sun 13 Dec)",
        ),
        (
            SUN,
            {"week_offset": 0},
            (2026, 12, 13),
            (2026, 12, 14),
            "This week (until Sun 13 Dec)",
            "this week (until Sun 13 Dec)",
        ),
        (
            MON,
            {"week_offset": 0},
            (2026, 12, 28),
            (2027, 1, 4),
            "This week (until Sun 3 Jan)",
            "this week (until Sun 3 Jan)",
        ),
        (
            datetime(2026, 12, 21, 9, 0, tzinfo=UTC),
            {"week_offset": 1},
            (2026, 12, 28),
            (2027, 1, 4),
            "Next week (28 Dec–3 Jan)",
            "next week (28 Dec–3 Jan)",
        ),
        (
            THU,
            {"week_offset": 2},
            (2026, 12, 21),
            (2026, 12, 28),
            "In 2 weeks (21–27 Dec)",
            "in 2 weeks (21–27 Dec)",
        ),
        (
            THU,
            {"day_offset": 0},
            (2026, 12, 10),
            (2026, 12, 11),
            "Today, Thu 10 Dec",
            "today, Thu 10 Dec",
        ),
        (
            THU,
            {"day_offset": 1},
            (2026, 12, 11),
            (2026, 12, 12),
            "Tomorrow, Fri 11 Dec",
            "tomorrow, Fri 11 Dec",
        ),
        (THU, {"day_offset": 2}, (2026, 12, 12), (2026, 12, 13), "Sat 12 Dec", "on Sat 12 Dec"),
        (THU, {"weekday": "wed"}, (2026, 12, 16), (2026, 12, 17), "Wed 16 Dec", "on Wed 16 Dec"),
        (THU, {"weekday": "thu"}, (2026, 12, 17), (2026, 12, 18), "Thu 17 Dec", "on Thu 17 Dec"),
        (
            THU,
            {"weekday": "wed", "time": "10:00", "end_time": "11:00"},
            (2026, 12, 16),
            (2026, 12, 17),
            "Wed 16 Dec",
            "on Wed 16 Dec",
        ),
        (
            THU,
            {"day": 25, "month": 12},
            (2026, 12, 25),
            (2026, 12, 26),
            "Fri 25 Dec",
            "on Fri 25 Dec",
        ),
        (THU, {"day": 5, "month": 1}, (2027, 1, 5), (2027, 1, 6), "Tue 5 Jan", "on Tue 5 Jan"),
        (THU, {"month": 12}, (2026, 12, 10), (2027, 1, 1), "December", "in December"),
        (THU, {"month": 2}, (2027, 2, 1), (2027, 3, 1), "February 2027", "in February 2027"),
        (
            THU,
            {"month": 1, "year": 2027},
            (2027, 1, 1),
            (2027, 2, 1),
            "January 2027",
            "in January 2027",
        ),
        (
            THU,
            {},
            (2026, 12, 10),
            (2026, 12, 17),
            "Next 7 days (10–16 Dec)",
            "in the next 7 days (10–16 Dec)",
        ),
        (
            MON,
            {},
            (2026, 12, 28),
            (2027, 1, 4),
            "Next 7 days (28 Dec–3 Jan)",
            "in the next 7 days (28 Dec–3 Jan)",
        ),
    ],
)
def test_question_range_table(now, parts, start, end, label, phrase):
    r = rng(now, **parts)
    assert (r.start, r.end, r.label, r.phrase) == (date(*start), date(*end), label, phrase)


@pytest.mark.parametrize(
    "parts",
    [
        {"day": 5},  # a day without a month: not resolvable, no clarifying question
        {"year": 2027},
        {"weekday": "mon", "day_offset": 1},  # conflicting parts
        {"day": 31, "month": 2},  # not a date
    ],
)
def test_unusable_when_falls_back_to_seven_days(parts):
    r = rng(THU, **parts)
    assert (r.start, r.end) == (date(2026, 12, 10), date(2026, 12, 17))


def test_time_zone_decides_today():
    late = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)  # already Fri 11 Dec in Berlin
    assert rng(late, day_offset=0).start == date(2026, 12, 11)


def test_naive_now_is_refused():
    with pytest.raises(ValueError):
        question_range(When(), datetime(2026, 12, 10, 9, 0), TZ)


def test_bounds_utc_winter():
    start, end = bounds_utc(rng(THU, week_offset=1), TZ)
    assert start == datetime(2026, 12, 13, 23, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 20, 23, 0, tzinfo=UTC)


def test_bounds_utc_dst_week_after_the_change():
    # Clocks go forward on Sun 28 Mar 2027; the week of Mon 29 Mar starts at 00:00 CEST.
    start, end = bounds_utc(rng(datetime(2027, 3, 24, 9, 0, tzinfo=UTC), week_offset=1), TZ)
    assert start == datetime(2027, 3, 28, 22, 0, tzinfo=UTC)
    assert end == datetime(2027, 4, 4, 22, 0, tzinfo=UTC)


def test_bounds_utc_week_with_the_change_is_167_hours():
    start, end = bounds_utc(rng(datetime(2027, 3, 22, 9, 0, tzinfo=UTC), week_offset=0), TZ)
    assert start == datetime(2027, 3, 21, 23, 0, tzinfo=UTC)
    assert end == datetime(2027, 3, 28, 22, 0, tzinfo=UTC)
    assert (end - start).total_seconds() == 167 * 3600


# ---- texts ---------------------------------------------------------------------------------


def item(**kw) -> AgendaItem:
    base = {
        "starts_at": datetime(2026, 12, 14, 9, 0, tzinfo=UTC),  # Mon 14 Dec 10:00
        "ends_at": datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        "all_day": False,
        "title": "Dentist",
        "location": "Praxis Weber",
        "organisation": None,
        "prep_items": (),
        "file_name": None,
    }
    return AgendaItem(**{**base, **kw})


NEXT = rng(THU, week_offset=1)


def test_nothing_planned_uses_the_phrase():
    assert agenda_text(NEXT, [], 0, TZ) == "Nothing planned next week (14–20 Dec)."
    assert agenda_text(rng(THU, day_offset=1), [], 0, TZ) == "Nothing planned tomorrow, Fri 11 Dec."
    assert agenda_text(rng(THU, month=12), [], 0, TZ) == "Nothing planned in December."


def test_one_timed_event_with_prep_and_file():
    text = agenda_text(
        NEXT, [item(prep_items=("insurance card", "referral"), file_name="letter.pdf")], 0, TZ
    )
    assert text == (
        "Next week (14–20 Dec):\n"
        "Mon 14 Dec 10:00–11:00 Dentist · Praxis Weber\n"
        "  Bring: insurance card, referral\n"
        "  File: letter.pdf"
    )


def test_all_day_no_end_and_organisation():
    all_day = item(
        starts_at=datetime(2026, 12, 15, 23, 0, tzinfo=UTC),  # local midnight of Wed 16 Dec
        ends_at=None,
        all_day=True,
        title="School trip",
        location=None,
    )
    no_end = item(ends_at=None, location=None, organisation="Clinic")
    text = agenda_text(NEXT, [no_end, all_day], 0, TZ)
    assert text.splitlines()[1:] == [
        "Mon 14 Dec 10:00 Dentist · Clinic",
        "Wed 16 Dec (all day) School trip",
    ]


def test_event_over_midnight_shows_both_days():
    over = item(
        starts_at=datetime(2026, 12, 14, 21, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 15, 1, 0, tzinfo=UTC),
    )
    assert (
        agenda_text(NEXT, [over], 0, TZ)
        .splitlines()[1]
        .startswith("Mon 14 Dec 22:00 – Tue 15 Dec 02:00 Dentist")
    )


def test_stored_text_is_one_line_cut_and_untitled():
    odd = item(
        title="  ",
        location="a\nb",
        prep_items=("x\ny", "  "),
        file_name="n" * 60 + "\n.pdf",
    )
    lines = agenda_text(NEXT, [odd], 0, TZ).splitlines()
    assert lines[1] == "Mon 14 Dec 10:00–11:00 (untitled) · a b"
    assert lines[2] == "  Bring: x y"
    assert lines[3] == "  File: " + "n" * 40
    assert len(lines) == 4


def test_more_line():
    items = [item(title=f"E{i}") for i in range(15)]
    lines = agenda_text(NEXT, items, 1, TZ).splitlines()
    assert lines[-1] == "…and 1 more." and len(lines) == 1 + 15 * 1 + 1
