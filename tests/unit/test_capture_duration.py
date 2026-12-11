"""Table tests for the reply length parser. All texts are invented."""

from __future__ import annotations

import pytest

from secondbrain.modules.capture.duration import find_duration


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("duration 2 hours", 120),
        ("2 hrs", 120),
        ("2 hr", 120),
        ("1 hour", 60),
        ("2 h", 120),
        ("2h", 120),
        ("90min", 90),
        ("90 mins", 90),
        ("45 minutes", 45),
        ("1,5h", 90),
        ("1.5 hours", 90),
        ("0.5 hours", 30),
        ("2h30", 150),
        ("2h 30", 150),
        ("2 hours 30 minutes", 150),
        ("2 hours and 30 minutes", 150),
        ("Dauer 90 Minuten", 90),
        ("90 Min.", 90),
        ("90 Min", 90),
        ("1 Minute", 1),
        ("2 Stunden", 120),
        ("2 Std.", 120),
        ("2 Std", 120),
        ("1 Stunde", 60),
        ("2 Std. 30 Min.", 150),
        ("2 Stunden und 30 Minuten", 150),
        ("2 години", 120),
        ("2 год.", 120),
        ("2 год", 120),
        ("1 година", 60),
        ("5 годин", 300),
        ("90 хв", 90),
        ("90 хв.", 90),
        ("1 хвилина", 1),
        ("2 хвилини", 2),
        ("20 хвилин", 20),
        ("2 години 30 хвилин", 150),
        ("2 години та 30 хвилин", 150),
        ("тривалість 2 години", 120),
        ("half an hour", 30),
        ("an hour", 60),
        ("one hour", 60),
        ("an hour and a half", 90),
        ("one and a half hours", 90),
        ("eine halbe Stunde", 30),
        ("halbe Stunde", 30),
        ("eine Stunde", 60),
        ("anderthalb Stunden", 90),
        ("eineinhalb Stunden", 90),
        ("півгодини", 30),
        ("пів години", 30),
        ("одна година", 60),
        ("годину", 60),
        ("тривалість півтори години", 90),
        ("DURATION 2 HOURS", 120),
        ("it takes 2 hours.", 120),
        ("(2 hours)", 120),
        # same length twice counts once
        ("2 hours, that is 120 minutes", 120),
        # fillers alone do not skip
        ("about 2 hours", 120),
        ("roughly 2 hours", 120),
        ("etwa 90 Minuten", 90),
        ("Dauer von 2 Stunden", 120),
        ("from 2 hours", 120),
        # punctuation right after a glued form
        ("it takes 2h30.", 150),
        ("2h30, ok", 150),
        ("(2h30)", 150),
        ("10h00, 2 hours", 120),
        ("2 Std., ok", 120),
        # glued forms that are lengths
        ("1h05", 65),
        ("12h30", 750),
    ],
)
def test_reads_one_length(text, minutes):
    assert find_duration(text) == minutes


@pytest.mark.parametrize(
    "text",
    [
        # offsets: about the start, not the length
        "in 2 hours",
        "in 2 Stunden",
        "через 2 години",
        "за 2 години",
        "after 2 hours",
        "nach 2 Stunden",
        "within 2 hours",
        # reminders / later
        "2 hours before",
        "2 Stunden vorher",
        "2 години раніше",
        "2 hours later",
        "2 hours earlier",
        "2 Stunden später",
        "2 години пізніше",
        # one filler between
        "in about 2 hours",
        "in ca. 2 Stunden",
        "in etwa 2 Stunden",
        "через приблизно 2 години",
        "за близько 2 години",
        "in approximately 2 hours",
        # clock markers
        "um 14h",
        "at 2h",
        "at about 2h",
        "о 14 год",
        "об 11 год",
        "bis 16 Uhr",
        "um 14 Std",
        "14h",
        "13h",
        # clock times
        "at 10:30",
        "um 14 Uhr",
        "10.30 Uhr",
        "14h00",
        "10h00",
        "13h30",
        "2h30 pm",
        "2h30 Uhr",
        "2h00",
        "10h00.",
        "2h00.",
        # ranges are not one length
        "2-3 hours",
        "in 2-3 hours",
        "at 10:30 or 11:00",
        # two different lengths
        "1 hour or 2 hours",
        "1 Stunde und 2 Stunden",
        "2 години або 3 години",
        # out of range
        "0 min",
        "1441 min",
        "25 hours",
        # nothing
        None,
        "",
        "   ",
        "Meeting 3",
        "make it 11",
        "minister",
        "Stundenplan",
        "годинник",
        "2 minister",
        "3 Stundenplan",
        "5 годинник",
    ],
)
def test_no_length(text):
    assert find_duration(text) is None


def test_long_input_is_cut():
    assert find_duration("x " * 5000 + "2 hours") is None
    assert find_duration("2 hours " + "x " * 5000) == 120
