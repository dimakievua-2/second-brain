from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from secondbrain.modules.ai.schema import When
from secondbrain.modules.ai.when import NeedsQuestion, ResolvedWhen, resolve

BERLIN = ZoneInfo("Europe/Berlin")


def now(y, m, d, hh=12, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=BERLIN)


THU = now(2026, 12, 10)  # Thursday


def _day(result):
    assert isinstance(result, ResolvedWhen), result
    return result.local_start


@pytest.mark.parametrize(
    ("parts", "at", "expected"),
    [
        ({"day": 15, "month": 12}, THU, date(2026, 12, 15)),
        ({"day": 10, "month": 12}, THU, date(2026, 12, 10)),  # today counts
        ({"day": 9, "month": 12}, THU, date(2027, 12, 9)),  # passed: next year
        ({"day": 5, "month": 1}, THU, date(2027, 1, 5)),  # year rollover
        ({"day": 5, "month": 1, "year": 2030}, THU, date(2030, 1, 5)),
        ({"weekday": "tue"}, THU, date(2026, 12, 15)),
        ({"weekday": "thu"}, THU, date(2026, 12, 17)),  # same weekday: +7
        ({"weekday": "fri"}, THU, date(2026, 12, 11)),
        ({"weekday": "tue", "week_offset": 1}, THU, date(2026, 12, 22)),
        ({"weekday": "mon"}, now(2026, 12, 29), date(2027, 1, 4)),
        ({"day_offset": 0}, THU, date(2026, 12, 10)),
        ({"day_offset": 1}, THU, date(2026, 12, 11)),
        ({"day_offset": 2}, now(2026, 12, 31), date(2027, 1, 2)),
        ({"day": 29, "month": 2}, now(2028, 1, 10), date(2028, 2, 29)),
        ({"day": 29, "month": 2, "year": 2028}, THU, date(2028, 2, 29)),
        ({"day": 15, "month": 12, "weekday": "tue"}, THU, date(2026, 12, 15)),
    ],
)
def test_date_rules(parts, at, expected):
    assert _day(resolve(When(**parts), at)) == expected


@pytest.mark.parametrize(
    ("parts", "at", "reason"),
    [
        ({}, THU, "no_date"),
        ({"time": "10:00"}, THU, "no_date"),
        ({"day": 5}, THU, "incomplete_date"),
        ({"month": 5}, THU, "incomplete_date"),
        ({"day": 31, "month": 2}, THU, "invalid_or_distant_date"),
        ({"day": 29, "month": 2, "year": 2027}, THU, "invalid_date"),
        ({"day": 29, "month": 2}, THU, "invalid_or_distant_date"),  # next one is 2028-02-29
        ({"day": 15, "month": 12, "weekday": "wed"}, THU, "weekday_mismatch"),
        ({"day_offset": 1, "weekday": "fri"}, THU, "conflicting_parts"),
        ({"day": 15, "month": 12, "time": "10:00", "end_time": "10:00"}, THU, "empty_duration"),
        ({"day": 28, "month": 3, "time": "02:30"}, now(2027, 3, 1), "dst_time"),  # gap
        ({"day": 25, "month": 10, "time": "02:30"}, now(2026, 10, 1), "dst_time"),  # repeated
    ],
)
def test_needs_question(parts, at, reason):
    result = resolve(When(**parts), at)
    assert result == NeedsQuestion(reason)


def test_all_day_without_time():
    r = resolve(When(day=15, month=12), THU)
    assert isinstance(r, ResolvedWhen)
    assert r.all_day and r.start_utc is None and r.end_utc is None
    assert r.local_end == date(2026, 12, 15)


def test_time_converted_to_utc_with_default_duration():
    r = resolve(When(day=15, month=12, time="14:30"), THU)
    assert isinstance(r, ResolvedWhen) and not r.all_day
    assert r.start_utc == datetime(2026, 12, 15, 13, 30, tzinfo=UTC)
    assert r.end_utc == datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
    assert r.local_start == datetime(2026, 12, 15, 14, 30)


def test_summer_offset_and_duration_argument():
    r = resolve(When(day=15, month=7, time="10:00"), now(2026, 7, 1), duration_min=90)
    assert isinstance(r, ResolvedWhen)
    assert r.start_utc == datetime(2026, 7, 15, 8, 0, tzinfo=UTC)
    assert r.local_end == datetime(2026, 7, 15, 11, 30)


def test_end_time_and_end_before_start():
    r = resolve(When(day=15, month=12, time="10:00", end_time="11:15"), THU)
    assert isinstance(r, ResolvedWhen) and r.local_end == datetime(2026, 12, 15, 11, 15)
    r = resolve(When(day=15, month=12, time="23:00", end_time="01:00"), THU)
    assert isinstance(r, ResolvedWhen) and r.local_end == datetime(2026, 12, 16, 1, 0)


def test_today_uses_local_date_of_an_utc_now():
    late_utc = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)  # already Friday in Berlin
    assert _day(resolve(When(day_offset=0), late_utc)) == date(2026, 12, 11)


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        resolve(When(day_offset=0), datetime(2026, 12, 10, 12, 0))
