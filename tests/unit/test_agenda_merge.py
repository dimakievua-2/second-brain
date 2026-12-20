"""Agenda merge (own + Google), the clash rule and the texts built from them. Pure, no DB."""

from __future__ import annotations

from datetime import UTC, datetime

from secondbrain.modules.capture import card
from secondbrain.modules.events.merge import clashes, merge_agenda
from secondbrain.modules.events.query import AgendaItem, ClashItem, Range
from secondbrain.modules.events.texts import GOOGLE_FAILED_NOTE, agenda_text
from secondbrain.modules.google.calendar import GoogleEvent

TZ = "Europe/Berlin"
START = datetime(2026, 12, 13, 23, 0, tzinfo=UTC)  # Mon 14 Dec 00:00 local
END = datetime(2026, 12, 20, 23, 0, tzinfo=UTC)
RNG = Range(
    START.date(), END.date(), "Next week (14–20 Dec)", "next week (14–20 Dec)"
)  # dates are not used by the text


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def own(title="Own", start=None, end=None, **kw) -> AgendaItem:
    start = start or at(14, 9)
    base = {
        "starts_at": start,
        "ends_at": end if end is not None else at(14, 10),
        "all_day": False,
        "title": title,
        "location": None,
        "organisation": None,
        "prep_items": (),
        "file_name": None,
    }
    return AgendaItem(**{**base, **kw})


def goog(id="g1", title="Theirs", start=None, end=None, **kw) -> GoogleEvent:
    base = {
        "id": id,
        "title": title,
        "location": None,
        "starts_at": start or at(14, 9),
        "ends_at": end or at(14, 10),
        "all_day": False,
        "busy": True,
    }
    return GoogleEvent(**{**base, **kw})


def merge(own_items=(), total=None, google=(), truncated=False, ids=(), limit=15):
    total = len(own_items) if total is None else total
    return merge_agenda(
        list(own_items), total, list(google), truncated, set(ids), START, END, limit
    )


# ---- merge -------------------------------------------------------------------------------------


def test_merge_sorts_by_start_and_own_goes_first_at_the_same_start():
    m = merge(
        [own("A", at(14, 9)), own("C", at(15, 9))],
        google=[
            goog("g1", "B", at(14, 8)),
            goog("g2", "Same", at(14, 9)),
            goog("g3", "D", at(16, 9)),
        ],
    )
    assert [i.title for i in m.items] == ["B", "A", "Same", "C", "D"]
    assert (m.more, m.more_unknown) == (0, False)


def test_merge_keeps_sql_order_of_own_and_googles_order_at_the_same_start():
    m = merge(
        [own("first"), own("second")],
        google=[goog("g1", "zzz"), goog("g2", "aaa")],  # no title sort: Google's order stays
    )
    assert [i.title for i in m.items] == ["first", "second", "zzz", "aaa"]


def test_merge_drops_google_copies_of_own_events():
    m = merge([own("Mine")], google=[goog("abc", "Mine copy"), goog("g2", "Other")], ids={"abc"})
    assert [i.title for i in m.items] == ["Mine", "Other"]


def test_merge_marks_google_items_and_hides_bring_and_file():
    (item,) = merge(google=[goog("g1", "Phone event", location="Cafe")]).items
    assert item.from_google and item.google_event_id == "g1"
    assert item.prep_items == () and item.file_name is None and item.location == "Cafe"


def test_merge_limit_and_more_count_both_sources():
    items = [own(f"O{i}", at(14, 9 + i % 5)) for i in range(15)]
    google = [goog(f"g{i}", f"G{i}", at(14, 10)) for i in range(4)]
    m = merge(items, total=20, google=google)  # 20 own in total, 15 loaded
    assert len(m.items) == 15
    own_shown = sum(1 for i in m.items if not i.from_google)
    google_shown = 15 - own_shown
    assert m.more == (20 - own_shown) + (4 - google_shown)


def test_merge_transparent_events_are_listed():
    m = merge(google=[goog("g1", "Free slot", busy=False)])
    assert [i.title for i in m.items] == ["Free slot"]


def test_merge_truncated_flag_is_passed_on():
    assert merge(google=[goog()], truncated=True).more_unknown is True


def test_merge_drops_google_events_outside_the_agenda_rule():
    before_all_day = goog("a", "Day before", at(13, 0), START, all_day=True)  # ends at the start
    ends_at_start = goog("b", "Ends at start", at(13, 22), START)
    starts_at_end = goog("c", "Starts at end", END, at(21, 1))
    straddles = goog("d", "Straddles start", at(13, 22), at(14, 1))
    starts_at_start = goog("e", "At start", START, at(14, 1))
    m = merge(google=[before_all_day, ends_at_start, starts_at_end, straddles, starts_at_start])
    assert [i.title for i in m.items] == ["Straddles start", "At start"]


def test_merge_with_no_google_events_equals_own_only():
    m = merge([own("A"), own("B", at(15, 9))], total=3)
    assert [i.title for i in m.items] == ["A", "B"] and m.more == 1


# ---- texts -------------------------------------------------------------------------------------


def test_default_agenda_text_is_unchanged():
    text = agenda_text(RNG, [own("Dentist", location="Praxis")], 2, TZ)
    assert text == "Next week (14–20 Dec):\nMon 14 Dec 10:00–11:00 Dentist · Praxis\n…and 2 more."
    assert agenda_text(RNG, [], 0, TZ) == "Nothing planned next week (14–20 Dec)."


def test_google_item_gets_the_suffix_after_the_place():
    (item,) = merge(google=[goog("g1", "Phone event", location="Cafe")]).items
    text = agenda_text(RNG, [item], 0, TZ)
    assert text.splitlines()[1] == "Mon 14 Dec 10:00–11:00 Phone event · Cafe (Google)"
    assert "Bring" not in text and "File" not in text


def test_more_unknown_says_and_more():
    assert agenda_text(RNG, [own()], 3, TZ, more_unknown=True).splitlines()[-1] == "…and more."
    assert agenda_text(RNG, [own()], 0, TZ, more_unknown=True).splitlines()[-1] == "…and more."


def test_google_failed_note_is_the_last_line_also_when_nothing_is_planned():
    text = agenda_text(RNG, [own()], 0, TZ, google_failed=True)
    assert text.splitlines()[-1] == GOOGLE_FAILED_NOTE
    assert GOOGLE_FAILED_NOTE == "(Google Calendar not reachable — showing saved events only.)"
    assert agenda_text(RNG, [], 0, TZ, google_failed=True) == (
        "Nothing planned next week (14–20 Dec).\n" + GOOGLE_FAILED_NOTE
    )
    more = agenda_text(RNG, [own()], 2, TZ, google_failed=True).splitlines()
    assert more[-2:] == ["…and 2 more.", GOOGLE_FAILED_NOTE]


def test_nothing_planned_when_both_sources_are_empty():
    m = merge()
    assert agenda_text(RNG, m.items, m.more, TZ) == "Nothing planned next week (14–20 Dec)."


# ---- clash rule --------------------------------------------------------------------------------

W_START, W_END = at(15, 9), at(15, 10)


def mine(title="Dentist", start=None, end=None, ids=("own1",)) -> ClashItem:
    return ClashItem(start or at(15, 9, 30), end or at(15, 10, 30), title, frozenset(ids))


def test_clash_overlap_touching_and_all_day():
    touching_after = goog("a", "After", at(15, 10), at(15, 11))
    touching_before = goog("b", "Before", at(15, 8), at(15, 9))
    inside = goog("c", "Inside", at(15, 9, 15), at(15, 9, 45))
    all_day = goog("d", "Holiday", at(14, 23), at(15, 23), all_day=True)
    assert [c.title for c in clashes(W_START, W_END, [], [touching_after, touching_before])] == []
    assert [c.title for c in clashes(W_START, W_END, [], [inside, all_day])] == ["Inside"]


def test_clash_ignores_free_google_events_but_not_own():
    free = goog("a", "Free", at(15, 9), at(15, 10), busy=False)
    assert clashes(W_START, W_END, [], [free]) == []
    assert [c.title for c in clashes(W_START, W_END, [mine()], [])] == ["Dentist"]


def test_clash_own_touching_is_no_clash_and_rule_is_rechecked():
    assert clashes(W_START, W_END, [mine(start=at(15, 10), end=at(15, 11))], []) == []
    assert clashes(W_START, W_END, [mine(start=at(15, 8), end=at(15, 9))], []) == []


def test_clash_own_vs_google_dedup_by_google_event_id_or_hex_id():
    twin_by_google_id = mine("Mine", ids=("own-hex", "gid-1"))
    twin = goog("gid-1", "Mine in Google")
    assert [c.title for c in clashes(W_START, W_END, [twin_by_google_id], [twin])] == ["Mine"]
    never_stored = mine("Mine", ids=("own-hex",))  # google_event_id still NULL (R1)
    twin_hex = goog("own-hex", "Mine in Google")
    assert [c.title for c in clashes(W_START, W_END, [never_stored], [twin_hex])] == ["Mine"]


def test_clash_sorted_by_start_own_first_at_the_same_start():
    items = clashes(
        W_START,
        W_END,
        [mine("O", at(15, 9, 30), at(15, 9, 40))],
        [
            goog("g1", "G2", at(15, 9, 30), at(15, 9, 50)),
            goog("g2", "G1", at(15, 9, 5), at(15, 9, 6)),
        ],
    )
    assert [c.title for c in items] == ["G1", "O", "G2"]


# ---- clash text --------------------------------------------------------------------------------


def test_clash_line_single_two_and_more():
    one = ClashItem(at(22, 9), at(22, 10), "Dentist")
    assert card.clash_line([one], TZ) == "Clash: Tue 22 Dec 10:00–11:00 Dentist"
    two = ClashItem(at(22, 12), at(22, 13), "Lunch")
    assert card.clash_line([one, two], TZ) == (
        "Clash: Tue 22 Dec 10:00–11:00 Dentist; Tue 22 Dec 13:00–14:00 Lunch"
    )
    assert card.clash_line([one, two, two, two], TZ).endswith("Lunch (+2 more)")
    assert card.clash_line([], TZ) is None


def test_clash_line_multi_day_cut_title_and_one_line():
    long = ClashItem(at(22, 9), at(23, 8), "Trip\n" + "x" * 80)
    line = card.clash_line([long], TZ)
    assert line.startswith("Clash: Tue 22 Dec 10:00 – Wed 23 Dec 09:00 Trip xxx")
    assert "\n" not in line and line.endswith("x" * 35)
    assert len(line.split("09:00 ", 1)[1]) == 40
    assert card.clash_line([ClashItem(at(22, 9), at(22, 10), "  ")], TZ).endswith("(untitled)")
