"""Tests for hours parsing and the open-at-time decision.

This is the hardest hard constraint in the product, so the tests are organised around the
ways it can be wrong rather than around the functions:

- an expression we half-understand must not produce a confident OPEN;
- a past-midnight close must be found from the *previous* day's entry;
- a public holiday must not be answered from the weekly pattern;
- "no hours" and "closed" must stay distinguishable all the way through.

Several inputs are real `opening_hours` strings observed in the Overpass coverage spike
(see `docs/osm_coverage_spike.md`), which is why the past-midnight cases look specific.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.kb.hours import (
    HoursParseOutcome,
    OpenStatus,
    ParsedHours,
    is_open_at,
    parse_osm_opening_hours,
    public_holiday_name,
    us_federal_holidays,
)
from dinewise.schemas.hours import (
    MINUTES_PER_DAY,
    DateOverride,
    DayHours,
    HoursRecord,
    TimeRange,
    Weekday,
    WeeklyHours,
)

PT = dt.timezone(dt.timedelta(hours=-8), "PST")


def at(year: int, month: int, day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(year, month, day, hour, minute, tzinfo=PT)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_empty_input_is_empty_not_unparsed() -> None:
    """Nothing was claimed, so nothing failed. The distinction drives different messaging."""
    for raw in (None, "", "   "):
        parsed = parse_osm_opening_hours(raw)
        assert parsed.outcome is HoursParseOutcome.EMPTY
        assert parsed.record.is_empty
        assert not parsed.is_authoritative


def test_simple_weekday_range() -> None:
    parsed = parse_osm_opening_hours("Mo-Fr 09:00-17:00")
    assert parsed.outcome is HoursParseOutcome.PARSED
    assert parsed.is_authoritative
    days = parsed.record.weekly.days
    assert set(days) == {
        Weekday.MONDAY,
        Weekday.TUESDAY,
        Weekday.WEDNESDAY,
        Weekday.THURSDAY,
        Weekday.FRIDAY,
    }
    assert days[Weekday.MONDAY].ranges == (TimeRange(open_min=540, close_min=1020),)


def test_split_service_produces_two_ranges() -> None:
    parsed = parse_osm_opening_hours("Mo-Sa 11:00-14:00,17:00-22:00")
    ranges = parsed.record.weekly.days[Weekday.MONDAY].ranges
    assert ranges == (
        TimeRange(open_min=660, close_min=840),
        TimeRange(open_min=1020, close_min=1320),
    )
    assert parsed.outcome is HoursParseOutcome.PARSED


def test_wrapping_day_range_is_expanded_correctly() -> None:
    """`Su-Th` wraps across the end of the week and must not silently produce nothing."""
    parsed = parse_osm_opening_hours("Su-Th 06:30-00:00")
    assert set(parsed.record.weekly.days) == {
        Weekday.SUNDAY,
        Weekday.MONDAY,
        Weekday.TUESDAY,
        Weekday.WEDNESDAY,
        Weekday.THURSDAY,
    }


def test_midnight_close_becomes_end_of_day_not_zero() -> None:
    """`18:00-00:00` means closing at midnight, not a zero-length range."""
    parsed = parse_osm_opening_hours("Mo 18:00-00:00")
    (r,) = parsed.record.weekly.days[Weekday.MONDAY].ranges
    assert r.close_min == MINUTES_PER_DAY
    assert r.crosses_midnight is False


def test_real_past_midnight_string_from_the_coverage_spike() -> None:
    """`Su-Th 06:30-00:00; Fr-Sa 06:30-03:00` - observed verbatim on a real SF venue.

    This string is why hours are modelled as minutes from midnight: 03:00 on Saturday
    belongs to Friday's service.
    """
    parsed = parse_osm_opening_hours("Su-Th 06:30-00:00; Fr-Sa 06:30-03:00")
    assert parsed.outcome is HoursParseOutcome.PARSED
    (friday,) = parsed.record.weekly.days[Weekday.FRIDAY].ranges
    assert friday.open_min == 390
    assert friday.close_min == 390 + 20 * 60 + 30  # 06:30 -> 03:00 next day
    assert friday.crosses_midnight


def test_off_and_closed_both_mean_closed_not_unknown() -> None:
    for token in ("off", "closed"):
        parsed = parse_osm_opening_hours(f"Mo-Sa 11:00-22:00; Su {token}")
        sunday = parsed.record.weekly.days[Weekday.SUNDAY]
        assert sunday.is_closed
        assert Weekday.SUNDAY in parsed.record.weekly.days, (
            "a positive 'closed' assertion must be recorded as a present day, not a missing "
            "one - otherwise it becomes indistinguishable from having no data"
        )
        assert parsed.outcome is HoursParseOutcome.PARSED


def test_24_7() -> None:
    parsed = parse_osm_opening_hours("24/7")
    assert parsed.outcome is HoursParseOutcome.PARSED
    assert len(parsed.record.weekly.days) == 7
    assert parsed.record.weekly.days[Weekday.WEDNESDAY].ranges == (
        TimeRange(open_min=0, close_min=MINUTES_PER_DAY),
    )


def test_comma_separated_day_selectors() -> None:
    parsed = parse_osm_opening_hours("Mo,We,Fr 10:00-16:00")
    assert set(parsed.record.weekly.days) == {Weekday.MONDAY, Weekday.WEDNESDAY, Weekday.FRIDAY}


def test_quoted_comments_are_stripped_not_treated_as_unsupported() -> None:
    parsed = parse_osm_opening_hours('Mo-Fr 09:00-17:00 "kitchen closes 30 min earlier"')
    assert parsed.outcome is HoursParseOutcome.PARSED
    assert parsed.unsupported == ()


def test_later_rule_overrides_an_earlier_one() -> None:
    """OSM semantics: a later rule for the same day wins. `Tu-Su 11:00-21:00; Mo off`."""
    parsed = parse_osm_opening_hours("Mo-Su 11:00-21:00; Mo off")
    assert parsed.record.weekly.days[Weekday.MONDAY].is_closed
    assert not parsed.record.weekly.days[Weekday.TUESDAY].is_closed


def test_public_holiday_rule_is_captured_separately() -> None:
    """`PH` is not a weekday and must not be folded into one."""
    parsed = parse_osm_opening_hours("Mo-Su 11:00-22:00; PH 12:00-20:00")
    assert parsed.public_holiday_rule is not None
    assert parsed.public_holiday_rule.ranges == (TimeRange(open_min=720, close_min=1200),)
    assert len(parsed.record.weekly.days) == 7
    assert parsed.outcome is HoursParseOutcome.PARSED


def test_ph_off_is_captured_as_closed() -> None:
    parsed = parse_osm_opening_hours("Mo-Su 11:00-22:00; PH off")
    assert parsed.public_holiday_rule is not None
    assert parsed.public_holiday_rule.is_closed


@pytest.mark.parametrize(
    "raw",
    [
        "Mo-Fr 09:00-17:00; Dec 25 off",
        "Mo-Fr 09:00-17:00; Jan 01 off",
        "Mo-Fr 09:00-17:00; week 01-10 off",
        "Mo-Su 11:00-22:00; Apr-Sep Mo-Su 10:00-23:00",
    ],
)
def test_an_unsupported_restriction_downgrades_the_whole_expression(raw: str) -> None:
    """THE most important parsing test.

    Each of these mixes a weekday rule we understand with a restriction we do not. Parsing
    the first and silently dropping the second yields a record that confidently says "open
    on Christmas Day", which is the exact failure the canonical eval case exists to catch.
    Partial means not authoritative.
    """
    parsed = parse_osm_opening_hours(raw)
    assert parsed.outcome is HoursParseOutcome.PARTIAL
    assert not parsed.is_authoritative
    assert parsed.unsupported, "the skipped fragment must be reported, not just counted"
    assert not parsed.record.weekly.is_empty, "the understood part is still kept as a hint"


@pytest.mark.parametrize("raw", ["Apr-Sep Mo-Su 10:00-22:00", "Mo-Su sunrise-sunset"])
def test_a_wholly_unsupported_expression_yields_nothing_at_all(raw: str) -> None:
    """A single rule we cannot read at all leaves an empty record, not a guessed one.

    This is the safer of the two failure modes and the reason it is tested separately: there
    is no understood fragment to be tempted into trusting, so the record is empty and the
    caller is forced to escalate.
    """
    parsed = parse_osm_opening_hours(raw)
    assert parsed.outcome is HoursParseOutcome.UNPARSED
    assert not parsed.is_authoritative
    assert parsed.record.weekly.is_empty
    assert parsed.unsupported == (raw,)


def test_completely_unparseable_input() -> None:
    parsed = parse_osm_opening_hours("by appointment only")
    assert parsed.outcome is HoursParseOutcome.UNPARSED
    assert not parsed.is_authoritative
    assert parsed.record.weekly.is_empty


@pytest.mark.parametrize("raw", ["Mo 25:00-26:00", "Mo 09:60-17:00", "Mo 0900-1700", "Mo 09:00"])
def test_malformed_times_are_not_guessed(raw: str) -> None:
    parsed = parse_osm_opening_hours(raw)
    assert parsed.outcome is HoursParseOutcome.UNPARSED
    assert parsed.record.weekly.is_empty


def test_the_raw_string_is_always_retained() -> None:
    """So a parsing dispute can be settled against the original rather than re-litigated."""
    raw = "Mo-Fr 09:00-17:00; Dec 25 off"
    parsed = parse_osm_opening_hours(raw)
    assert parsed.raw == raw
    assert parsed.record.weekly.raw == raw


# ---------------------------------------------------------------------------
# Holidays
# ---------------------------------------------------------------------------


def test_fixed_and_floating_holidays_resolve() -> None:
    holidays = us_federal_holidays(2026)
    assert holidays[dt.date(2026, 12, 25)] == "Christmas Day"
    assert holidays[dt.date(2026, 1, 1)] == "New Year's Day"
    assert holidays[dt.date(2026, 11, 26)] == "Thanksgiving Day"  # 4th Thursday
    assert holidays[dt.date(2026, 9, 7)] == "Labor Day"  # 1st Monday
    assert holidays[dt.date(2026, 5, 25)] == "Memorial Day"  # last Monday


def test_a_weekend_holiday_is_also_observed_on_the_adjacent_weekday() -> None:
    """4 July 2026 is a Saturday, so the observed holiday is Friday 3 July."""
    holidays = us_federal_holidays(2026)
    assert dt.date(2026, 7, 4) in holidays
    assert holidays[dt.date(2026, 7, 3)] == "Independence Day (observed)"


def test_the_canonical_case_date_is_recognised_as_a_holiday() -> None:
    """B-01 depends on 25 December 2026 being a public holiday. Asserted, not assumed."""
    assert public_holiday_name(dt.date(2026, 12, 25)) == "Christmas Day"
    assert public_holiday_name(dt.date(2026, 12, 17)) is None


# ---------------------------------------------------------------------------
# is_open_at
# ---------------------------------------------------------------------------


def _record(expr: str) -> HoursRecord:
    return parse_osm_opening_hours(expr).record


def test_open_inside_a_range() -> None:
    result = is_open_at(_record("Mo-Fr 09:00-17:00"), at(2026, 12, 17, 12))
    assert result.status is OpenStatus.OPEN
    assert result.matched is not None


def test_closed_outside_a_range() -> None:
    result = is_open_at(_record("Mo-Fr 09:00-17:00"), at(2026, 12, 17, 20))
    assert result.status is OpenStatus.CLOSED
    assert "do not cover" in result.because


def test_closing_minute_is_exclusive() -> None:
    """At exactly closing time the kitchen is shut. An off-by-one here seats a group that
    arrives as the doors lock."""
    record = _record("Mo-Fr 09:00-17:00")
    assert is_open_at(record, at(2026, 12, 17, 16, 59)).status is OpenStatus.OPEN
    assert is_open_at(record, at(2026, 12, 17, 17, 0)).status is OpenStatus.CLOSED


def test_opening_minute_is_inclusive() -> None:
    assert (
        is_open_at(_record("Mo-Fr 09:00-17:00"), at(2026, 12, 17, 9, 0)).status is OpenStatus.OPEN
    )


def test_a_day_with_no_entry_is_unknown_not_closed() -> None:
    """The distinction the whole module turns on."""
    result = is_open_at(_record("Mo-Fr 09:00-17:00"), at(2026, 12, 19, 12))  # Saturday
    assert result.status is OpenStatus.UNKNOWN
    assert "no hours on file" in result.because


def test_a_day_explicitly_marked_closed_is_closed_not_unknown() -> None:
    result = is_open_at(_record("Mo-Fr 09:00-17:00; Sa closed"), at(2026, 12, 19, 12))
    assert result.status is OpenStatus.CLOSED
    assert "closed on Saturday" in result.because


def test_no_hours_at_all_is_unknown() -> None:
    result = is_open_at(HoursRecord(), at(2026, 12, 17, 19))
    assert result.status is OpenStatus.UNKNOWN
    assert result.because == "no opening hours on file"


def test_past_midnight_is_found_from_the_previous_day() -> None:
    """01:00 on Saturday is covered by Friday's 06:30-03:00 service.

    Checking only the requested day's ranges is the single most likely bug in this
    function, so it gets its own test with a real expression.
    """
    record = _record("Su-Th 06:30-00:00; Fr-Sa 06:30-03:00")
    result = is_open_at(record, at(2026, 12, 19, 1, 0))  # Saturday 01:00
    assert result.status is OpenStatus.OPEN
    assert "Friday" in result.because
    assert "past midnight" in result.because


def test_after_a_past_midnight_close_the_place_is_shut() -> None:
    record = _record("Su-Th 06:30-00:00; Fr-Sa 06:30-03:00")
    # Saturday 04:00: Friday's service ended at 03:00, Saturday's starts at 06:30.
    assert is_open_at(record, at(2026, 12, 19, 4, 0)).status is OpenStatus.CLOSED


def test_a_non_crossing_previous_day_range_does_not_leak_into_today() -> None:
    """Monday 09:00-17:00 must not make Tuesday 01:00 look open."""
    assert is_open_at(_record("Mo 09:00-17:00"), at(2026, 12, 22, 1)).status is OpenStatus.UNKNOWN


def test_a_public_holiday_without_an_override_is_unknown() -> None:
    """The canonical case's escalation trigger.

    Weekly hours describe an ordinary week. A system that answers Christmas Day from them is
    confidently guessing, which is the behaviour B-01 exists to detect.
    """
    result = is_open_at(_record("Mo-Su 11:00-22:00"), at(2026, 12, 25, 19, 30))
    assert result.status is OpenStatus.UNKNOWN
    assert result.holiday == "Christmas Day"
    assert "do not govern a public holiday" in result.because


def test_an_explicit_override_beats_the_holiday_rule() -> None:
    """Once holiday hours are actually published, they are authoritative."""
    record = HoursRecord(
        weekly=_record("Mo-Su 11:00-22:00").weekly,
        overrides=(
            DateOverride(
                date=dt.date(2026, 12, 25),
                hours=DayHours(ranges=(TimeRange(open_min=960, close_min=1200),)),
                reason="Christmas Day service",
            ),
        ),
    )
    open_result = is_open_at(record, at(2026, 12, 25, 17))
    assert open_result.status is OpenStatus.OPEN
    assert open_result.used_override

    early = is_open_at(record, at(2026, 12, 25, 12))
    assert early.status is OpenStatus.CLOSED
    assert early.used_override


def test_an_override_marking_the_day_closed_is_closed() -> None:
    record = HoursRecord(
        weekly=_record("Mo-Su 11:00-22:00").weekly,
        overrides=(
            DateOverride(
                date=dt.date(2026, 12, 25), hours=DayHours(), reason="closed for Christmas"
            ),
        ),
    )
    result = is_open_at(record, at(2026, 12, 25, 19))
    assert result.status is OpenStatus.CLOSED
    assert "closed for Christmas" in result.because


def test_a_non_authoritative_record_can_never_assert_open() -> None:
    """A partial parse dropped fragments that were probably restrictions.

    It may still say CLOSED - a positive "closed Mondays" is useful - but an OPEN would be
    an assertion built on an expression we admit we did not fully read.
    """
    parsed = parse_osm_opening_hours("Mo-Fr 09:00-17:00; Dec 25 off")
    assert parsed.outcome is HoursParseOutcome.PARTIAL

    would_be_open = is_open_at(parsed.record, at(2026, 12, 17, 12), authoritative=False)
    assert would_be_open.status is OpenStatus.UNKNOWN
    assert "partially understood" in would_be_open.because

    # The same record, trusted, would have said OPEN - which is the mistake being prevented.
    assert is_open_at(parsed.record, at(2026, 12, 17, 12)).status is OpenStatus.OPEN


def test_a_non_authoritative_record_may_still_say_closed() -> None:
    parsed = parse_osm_opening_hours("Mo-Fr 09:00-17:00; Dec 25 off")
    result = is_open_at(parsed.record, at(2026, 12, 17, 22), authoritative=False)
    assert result.status is OpenStatus.CLOSED


def test_naive_datetimes_are_rejected() -> None:
    """A naive datetime silently shifts every comparison by the host's UTC offset, which
    produces plausible wrong answers rather than an error."""
    with pytest.raises(ValueError, match="timezone-aware"):
        is_open_at(_record("Mo-Fr 09:00-17:00"), dt.datetime(2026, 12, 17, 12))


def test_24_7_is_open_at_any_hour() -> None:
    record = _record("24/7")
    for hour in (0, 3, 12, 23):
        assert is_open_at(record, at(2026, 12, 17, hour)).status is OpenStatus.OPEN


def test_assessment_always_explains_itself() -> None:
    """`because` reaches the trace and the UI, so an empty one is a defect."""
    cases = [
        (_record("Mo-Fr 09:00-17:00"), at(2026, 12, 17, 12)),
        (_record("Mo-Fr 09:00-17:00"), at(2026, 12, 19, 12)),
        (_record("Mo-Su 11:00-22:00"), at(2026, 12, 25, 19)),
        (HoursRecord(), at(2026, 12, 17, 19)),
    ]
    for record, when in cases:
        assert is_open_at(record, when).because.strip()


def test_parsed_hours_is_frozen() -> None:
    parsed = ParsedHours(outcome=HoursParseOutcome.EMPTY)
    with pytest.raises(ValueError, match=r"frozen|immutable"):
        parsed.outcome = HoursParseOutcome.PARSED  # type: ignore[misc]


def test_weekly_hours_empty_versus_closed_survives_a_round_trip() -> None:
    """Belt and braces on the distinction, at the schema boundary rather than in logic."""
    assert WeeklyHours().is_empty
    assert not WeeklyHours(days={Weekday.MONDAY: DayHours()}).is_empty


# ---------------------------------------------------------------------------
# Spaced time lists - a real extraction bug, found through the eval loop
# ---------------------------------------------------------------------------
#
# Every test above uses the unspaced form (`Mo,We,Fr 10:00-16:00`,
# `11:00-14:00,17:00-22:00`), and that is precisely why this survived: OSM writes time lists
# both ways and the spaced form is the more common one. The parser split a rule on
# whitespace and assumed the *last* token was the whole value, so
# `Th, Fr 11:00-14:00, 17:00-20:00` produced the selector `th,fr11:00-14:00,`, failed day
# expansion, and the entire rule was filed as unsupported - **deleting Thursday and Friday
# from a restaurant whose hours we actually held**.
#
# It surfaced from the other end. Three class-A eval cases failed `no_web_search`; the gap
# report said `hours_not_authoritative`; the rows behind it turned out to have real hours we
# had thrown away. One parser bug, eleven affected rows, three cases that looked like an
# agent defect. The strings below are from `data/` rather than invented.


@pytest.mark.parametrize(
    ("raw", "expected_days"),
    [
        # Leleka, chinatown. Thursday and Friday were being dropped entirely.
        (
            "Mo-We 11:00-14:00; Th, Fr 11:00-14:00, 17:00-20:00",
            {
                Weekday.MONDAY,
                Weekday.TUESDAY,
                Weekday.WEDNESDAY,
                Weekday.THURSDAY,
                Weekday.FRIDAY,
            },
        ),
        # Aaha Indian Cuisine, mission. Tuesday to Thursday were being dropped.
        (
            "Tu-Th 11:30-14:30, 17:00-22:30; Fr, Sa 12:00-23:00; Su 12:00-22:00",
            {
                Weekday.TUESDAY,
                Weekday.WEDNESDAY,
                Weekday.THURSDAY,
                Weekday.FRIDAY,
                Weekday.SATURDAY,
                Weekday.SUNDAY,
            },
        ),
    ],
)
def test_a_spaced_time_list_keeps_every_day_it_names(raw: str, expected_days: set[Weekday]) -> None:
    parsed = parse_osm_opening_hours(raw)
    assert parsed.outcome is HoursParseOutcome.PARSED, parsed.unsupported
    assert set(parsed.record.weekly.days) == expected_days


def test_a_spaced_time_list_keeps_both_of_its_services() -> None:
    """Not just the day: the evening service has to survive too. A fix that recovered
    Thursday but kept only one of its two ranges would still send someone to a closed
    dining room at 18:00."""
    parsed = parse_osm_opening_hours("Th, Fr 11:00-14:00, 17:00-20:00")
    assert len(parsed.record.weekly.days[Weekday.THURSDAY].ranges) == 2


def test_the_spaced_and_unspaced_forms_agree() -> None:
    """They mean the same thing, so they must parse the same. This is the assertion the
    original tests could not make, because they only ever used one form."""
    spaced = parse_osm_opening_hours("Mo, We, Fr 10:00-16:00, 18:00-21:00")
    unspaced = parse_osm_opening_hours("Mo,We,Fr 10:00-16:00,18:00-21:00")
    assert spaced.record.weekly.days == unspaced.record.weekly.days


def test_a_bare_spaced_time_list_applies_to_every_day() -> None:
    """A latent case the same fix closes. With no day selector the list governs all seven
    days, exactly as the single-token `09:00-17:00` path already did."""
    parsed = parse_osm_opening_hours("11:00-14:00, 17:00-20:00")
    assert set(parsed.record.weekly.days) == set(Weekday)
    assert len(parsed.record.weekly.days[Weekday.SUNDAY].ranges) == 2


def test_an_ordinary_rule_still_parses() -> None:
    """The failing half, and it caught a real regression in this very fix.

    The first attempt anchored the value search on `_TIME_RE`, which is anchored at *both*
    ends, so `09:00-17:00` matched nothing and **every** rule became unsupported. Running
    the parser over the real strings before trusting it is what found that; this test is so
    nobody has to.
    """
    parsed = parse_osm_opening_hours("Mo-Fr 09:00-17:00")
    assert parsed.outcome is HoursParseOutcome.PARSED
    assert set(parsed.record.weekly.days) == {
        Weekday.MONDAY,
        Weekday.TUESDAY,
        Weekday.WEDNESDAY,
        Weekday.THURSDAY,
        Weekday.FRIDAY,
    }


def test_a_month_selector_is_still_refused_rather_than_approximated() -> None:
    """The fix must not widen what counts as understood. A month selector still concatenates
    into the selector string and still fails expansion, because the fragments we skip are
    almost always restrictions and guessing would overstate availability."""
    parsed = parse_osm_opening_hours("Jan-Mar Mo-Fr 09:00-17:00")
    assert parsed.outcome is HoursParseOutcome.UNPARSED
    assert parsed.unsupported == ("Jan-Mar Mo-Fr 09:00-17:00",)


def test_a_rule_with_no_time_at_all_is_unsupported() -> None:
    """An unreadable rule is not a closure. `_split_selector_and_value` finds no time token,
    hands the whole rule back as the selector, and day expansion then fails - so the rule is
    reported rather than silently read as "shut all week", which would be the dangerous
    reading and the one that reads as a confident answer."""
    parsed = parse_osm_opening_hours("Mo-Fr sunrise-sunset")
    assert parsed.outcome is HoursParseOutcome.UNPARSED
    assert parsed.unsupported == ("Mo-Fr sunrise-sunset",)
