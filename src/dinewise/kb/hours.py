"""Parsing and evaluating opening hours.

This module is deliberately not delegated and deliberately separate from
`dinewise.schemas.hours`. It answers "is this place open when the group wants to eat",
which is the hardest constraint in the product, and the deterministic graders must be able
to recompute that answer independently of anything the agent asserted. A rule that lives on
the data object the agent produced cannot be used to check the agent.

Three decisions drive everything here.

**1. The answer is three-valued, never boolean.** `OPEN`, `CLOSED` and `UNKNOWN` are
different facts. A restaurant with no hours on file is not closed, and a recommender that
collapses the two either hides good options or, far worse, claims a place is open on no
evidence. `OpenStatus` is an enum rather than an optional bool, so a caller cannot quietly
treat `UNKNOWN` as either answer by writing `if is_open(...)`.

**2. An unparsed fragment invalidates the whole expression.** OSM `opening_hours` is a
small language with a long tail, and the fragments we do not implement are overwhelmingly
*restrictions*: `Jan 01 off`, `PH off`, `Dec 25 off`, seasonal closures. Parsing
`Mo-Fr 09:00-17:00; Dec 25 off` and silently dropping the second rule produces a record
that confidently says "open on Christmas Day" - precisely the failure the brief's canonical
case exists to catch. So a record is only `authoritative` when every fragment was
understood; anything else is usable as a hint and must not be used to assert OPEN.

**3. Public-holiday rules are detected but not resolved against the weekly pattern.** `PH`
in OSM means "public holidays" generically, and which days those are is a calendar question,
not a restaurant question. The calendar here covers US federal holidays because the product
is San Francisco-only; a date that is a public holiday with no explicit override resolves to
`UNKNOWN`, which is what sends the agent to the live web.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from dinewise.schemas.hours import (
    MINUTES_PER_DAY,
    DayHours,
    HoursRecord,
    TimeRange,
    Weekday,
    WeeklyHours,
)

# ---------------------------------------------------------------------------
# US federal holidays
#
# Needed only to recognise that a date IS a public holiday, so that a `PH` rule or an
# unpublished holiday becomes UNKNOWN rather than being answered from the weekly pattern.
# Computed rather than listed, so the table does not quietly expire.
# ---------------------------------------------------------------------------


def _nth_weekday(year: int, month: int, weekday: Weekday, n: int) -> dt.date:
    """The nth given weekday of a month. `n=-1` means the last one."""
    if n > 0:
        first = dt.date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + dt.timedelta(days=offset + 7 * (n - 1))
    next_month = dt.date(year + (month == 12), (month % 12) + 1, 1)
    last = next_month - dt.timedelta(days=1)
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def us_federal_holidays(year: int) -> dict[dt.date, str]:
    """US federal holidays for `year`, by date.

    Observed-date shifting (a Saturday holiday observed on the preceding Friday) is applied,
    because that is what actually governs whether businesses treat a day as a holiday.
    """
    fixed: list[tuple[dt.date, str]] = [
        (dt.date(year, 1, 1), "New Year's Day"),
        (dt.date(year, 6, 19), "Juneteenth"),
        (dt.date(year, 7, 4), "Independence Day"),
        (dt.date(year, 11, 11), "Veterans Day"),
        (dt.date(year, 12, 25), "Christmas Day"),
    ]
    floating: list[tuple[dt.date, str]] = [
        (_nth_weekday(year, 1, Weekday.MONDAY, 3), "Martin Luther King Jr. Day"),
        (_nth_weekday(year, 2, Weekday.MONDAY, 3), "Washington's Birthday"),
        (_nth_weekday(year, 5, Weekday.MONDAY, -1), "Memorial Day"),
        (_nth_weekday(year, 9, Weekday.MONDAY, 1), "Labor Day"),
        (_nth_weekday(year, 10, Weekday.MONDAY, 2), "Columbus Day"),
        (_nth_weekday(year, 11, Weekday.THURSDAY, 4), "Thanksgiving Day"),
    ]

    out: dict[dt.date, str] = dict(floating)
    for date, name in fixed:
        out[date] = name
        # A holiday falling at the weekend is observed on the adjacent weekday, and that
        # observed day is the one businesses close on.
        if date.weekday() == Weekday.SATURDAY:
            out[date - dt.timedelta(days=1)] = f"{name} (observed)"
        elif date.weekday() == Weekday.SUNDAY:
            out[date + dt.timedelta(days=1)] = f"{name} (observed)"
    return out


def public_holiday_name(date: dt.date) -> str | None:
    """The holiday `date` falls on, or None. Used to decide whether to trust weekly hours."""
    return us_federal_holidays(date.year).get(date)


# ---------------------------------------------------------------------------
# Parsing OSM `opening_hours`
# ---------------------------------------------------------------------------


class HoursParseOutcome(StrEnum):
    EMPTY = "empty"
    """No input at all. Distinct from `unparsed`: nothing was claimed, so nothing failed."""

    PARSED = "parsed"
    """Every fragment understood. The only outcome that may be used to assert OPEN."""

    PARTIAL = "partial"
    """Some fragments understood, some not. Usable as a hint, never as an assertion -
    the unparsed fragments are overwhelmingly restrictions, so a partial parse skews
    towards wrongly claiming a place is open."""

    UNPARSED = "unparsed"
    """Nothing understood."""


class ParsedHours(BaseModel):
    """The result of parsing one `opening_hours` expression, with its own limitations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: HoursRecord = Field(default_factory=HoursRecord)
    outcome: HoursParseOutcome
    raw: str | None = None
    unsupported: tuple[str, ...] = Field(
        default=(),
        description="Fragments we did not implement, kept verbatim so the gap is "
        "inspectable rather than merely counted.",
    )
    public_holiday_rule: DayHours | None = Field(
        default=None,
        description="Hours the expression declares for public holidays generically (`PH`). "
        "Not expanded into date overrides: which days are holidays is a calendar question.",
    )

    @property
    def is_authoritative(self) -> bool:
        """Whether this record may be used to assert that a restaurant IS open.

        A partial parse may still be shown to a user as an unverified hint, but it must not
        satisfy the open-at-time hard filter.
        """
        return self.outcome is HoursParseOutcome.PARSED


_DAY_TOKENS: dict[str, Weekday] = {
    "mo": Weekday.MONDAY,
    "tu": Weekday.TUESDAY,
    "we": Weekday.WEDNESDAY,
    "th": Weekday.THURSDAY,
    "fr": Weekday.FRIDAY,
    "sa": Weekday.SATURDAY,
    "su": Weekday.SUNDAY,
}

_CLOSED_TOKENS = frozenset({"off", "closed"})

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
#: Where a rule's *value* starts, as opposed to a complete time. `_TIME_RE` is anchored at
#: both ends because `_parse_minute` must reject `09:00x`; this one is anchored only at the
#: start because `09:00-17:00` is where the value begins and is not itself a single time.
#: Using the anchored one here made every ordinary rule unparseable - caught by running the
#: parser over the real strings before trusting it.
_TIME_START_RE = re.compile(r"^\d{1,2}:\d{2}")
_DAY_RANGE_RE = re.compile(r"^(mo|tu|we|th|fr|sa|su)(?:-(mo|tu|we|th|fr|sa|su))?$")
_COMMENT_RE = re.compile(r'"[^"]*"')


def _parse_minute(token: str) -> int | None:
    m = _TIME_RE.match(token)
    if not m:
        return None
    hours, minutes = int(m.group(1)), int(m.group(2))
    if minutes > 59 or hours > 24:
        return None
    return hours * 60 + minutes


def _expand_day_range(token: str) -> tuple[Weekday, ...] | None:
    m = _DAY_RANGE_RE.match(token)
    if not m:
        return None
    start = _DAY_TOKENS[m.group(1)]
    if m.group(2) is None:
        return (start,)
    end = _DAY_TOKENS[m.group(2)]
    # Wrapping ranges are legal and common: `Su-Th` means Sunday through Thursday.
    span = (end - start) % 7
    return tuple(Weekday((start + i) % 7) for i in range(span + 1))


def _parse_time_spans(token: str) -> tuple[TimeRange, ...] | None:
    """Parse `11:00-14:00,17:00-22:00` into ranges, or None if any part is unsupported."""
    ranges: list[TimeRange] = []
    for span in token.split(","):
        if "-" not in span:
            return None
        open_token, _, close_token = span.partition("-")
        open_min = _parse_minute(open_token)
        close_min = _parse_minute(close_token)
        if open_min is None or close_min is None:
            return None
        if open_min >= MINUTES_PER_DAY:
            return None
        if close_min <= open_min:
            # `06:30-03:00` and `18:00-00:00` both mean "closes the next day". Adding a day
            # is what makes a past-midnight close a single comparison later on.
            close_min += MINUTES_PER_DAY
        if close_min > MINUTES_PER_DAY * 2:
            return None
        try:
            ranges.append(TimeRange(open_min=open_min, close_min=close_min))
        except ValueError:
            return None
    ranges.sort(key=lambda r: r.open_min)
    return tuple(ranges)


def _split_selector_and_value(parts: Sequence[str]) -> tuple[str, str]:
    """Split one rule's whitespace tokens into a day selector and a time value.

    The split has to be found, not assumed, and assuming it was a real bug. This used to be
    `selector = "".join(parts[:-1])`, `value = parts[-1]` - which is correct only when the
    time value contains no spaces. OSM writes time lists both ways, and the spaced form is
    the more common one:

        Th, Fr 11:00-14:00,17:00-20:00    parsed
        Th, Fr 11:00-14:00, 17:00-20:00   selector became `th,fr11:00-14:00,`

    In the second form the day-range expansion then failed on `fr11:00-14:00`, the whole
    rule was filed as unsupported, and **Thursday and Friday vanished from the row's
    schedule** - leaving hours that can never say OPEN on those days. Three class-A eval
    cases failed `no_web_search` on restaurants whose real hours we held and had thrown
    away, including the Thursday A-04 asks about.

    Anchoring on the first token that is a time or a closed marker fixes both forms, and
    fixes a latent case besides: a rule that is a bare spaced time list with no selector
    (`11:00-14:00, 17:00-20:00`) returns an empty selector here, which the caller reads as
    "every day" - previously it fell through to the single-token path and was missed.

    A month or week selector still ends up concatenated into the selector string and still
    fails expansion, which is the behaviour the docstring promises: fragments we do not
    understand are reported, never approximated.
    """
    for index, part in enumerate(parts):
        token = part.lower().rstrip(",")
        if token in _CLOSED_TOKENS or _TIME_START_RE.match(token):
            return "".join(parts[:index]).lower(), "".join(parts[index:]).lower()
    # No time-looking token at all (`Mo-Fr sunrise-sunset`). Hand the whole rule back as the
    # selector with an empty value. The caller needs no special case for it: an empty value
    # is not a closed marker, and `_parse_time_spans("")` returns None, so the rule is filed
    # as unsupported - which is what an unreadable rule deserves. A guard here looked
    # prudent and was dead weight; a mutation check showed it could not change any outcome,
    # because a rule with no readable value also has no readable selector.
    return "".join(parts).lower(), ""


def parse_osm_opening_hours(raw: str | None) -> ParsedHours:
    """Parse the subset of OSM `opening_hours` that SF restaurants actually use.

    Supported: weekday ranges including wrapping ones (`Su-Th`), multiple time spans
    (`11:00-14:00,17:00-22:00`), past-midnight closes (`06:30-03:00`, `18:00-00:00`),
    `24/7`, and `off`/`closed`. Public-holiday rules are captured separately.

    Everything else - month and week selectors, `sunrise`/`sunset`, `open`, variable dates -
    is reported as unsupported rather than approximated. The fragments we skip are almost
    always restrictions, so guessing would systematically overstate availability.
    """
    if raw is None or not raw.strip():
        return ParsedHours(outcome=HoursParseOutcome.EMPTY, raw=raw)

    # Quoted comments carry no schedule information and would otherwise look unsupported.
    cleaned = _COMMENT_RE.sub("", raw).strip()

    if cleaned.replace(" ", "") == "24/7":
        all_day = DayHours(ranges=(TimeRange(open_min=0, close_min=MINUTES_PER_DAY),))
        return ParsedHours(
            record=HoursRecord(weekly=WeeklyHours(days=dict.fromkeys(Weekday, all_day), raw=raw)),
            outcome=HoursParseOutcome.PARSED,
            raw=raw,
        )

    days: dict[Weekday, DayHours] = {}
    unsupported: list[str] = []
    public_holiday: DayHours | None = None
    understood_any = False

    for rule in (r.strip() for r in cleaned.split(";")):
        if not rule:
            continue

        parts = rule.split()
        if not parts:
            continue

        # `Mo-Fr 09:00-17:00` -> selector `Mo-Fr`, value `09:00-17:00`
        # `Mo off`            -> selector `Mo`,    value `off`
        # `09:00-17:00`       -> no selector; applies to every day
        if len(parts) == 1:
            spans = _parse_time_spans(parts[0].lower())
            if spans is None:
                unsupported.append(rule)
                continue
            for weekday in Weekday:
                days[weekday] = DayHours(ranges=spans)
            understood_any = True
            continue

        selector, value_token = _split_selector_and_value(parts)
        if value_token in _CLOSED_TOKENS:
            day_hours = DayHours(ranges=())
        else:
            spans = _parse_time_spans(value_token)
            if spans is None:
                unsupported.append(rule)
                continue
            day_hours = DayHours(ranges=spans)

        if selector == "ph":
            public_holiday = day_hours
            understood_any = True
            continue

        if not selector:
            # A bare time list with no day selector applies to every day, the same reading
            # the single-token path gives `09:00-17:00`.
            for weekday in Weekday:
                days[weekday] = day_hours
            understood_any = True
            continue

        targets: list[Weekday] = []
        selector_ok = True
        for chunk in selector.split(","):
            expanded = _expand_day_range(chunk)
            if expanded is None:
                selector_ok = False
                break
            targets.extend(expanded)

        if not selector_ok:
            unsupported.append(rule)
            continue

        for weekday in targets:
            days[weekday] = day_hours
        understood_any = True

    if not understood_any:
        outcome = HoursParseOutcome.UNPARSED
    elif unsupported:
        outcome = HoursParseOutcome.PARTIAL
    else:
        outcome = HoursParseOutcome.PARSED

    return ParsedHours(
        record=HoursRecord(weekly=WeeklyHours(days=days, raw=raw)),
        outcome=outcome,
        raw=raw,
        unsupported=tuple(unsupported),
        public_holiday_rule=public_holiday,
    )


# ---------------------------------------------------------------------------
# Evaluating "is it open?"
# ---------------------------------------------------------------------------


class OpenStatus(StrEnum):
    """Deliberately three-valued and deliberately not a bool.

    `UNKNOWN` is the answer for a restaurant whose hours we do not have, whose expression we
    could not fully parse, or for a public holiday with no explicit override. Treating it as
    either OPEN or CLOSED is how a recommender ends up asserting something it cannot show.
    """

    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class OpenAssessment(BaseModel):
    """Why, not just what. The `because` text goes into the trace and the UI."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: OpenStatus
    because: str
    matched: TimeRange | None = None
    holiday: str | None = None
    used_override: bool = False


def _minute_of_day(when: dt.datetime) -> int:
    return when.hour * 60 + when.minute


def is_open_at(
    hours: HoursRecord,
    when: dt.datetime,
    *,
    authoritative: bool = True,
) -> OpenAssessment:
    """Whether `hours` says the restaurant is open at `when`.

    `when` must be timezone-aware and already in the restaurant's local time; the caller
    owns the conversion, because silently assuming a timezone here is the kind of error that
    produces plausible wrong answers.

    Pass `authoritative=False` for a record from a partial parse. The record is still
    consulted - a partial parse that positively says "closed Mondays" is useful - but it can
    never return OPEN, because the fragments a partial parse dropped are usually the ones
    that would have closed the place.
    """
    if when.tzinfo is None:
        raise ValueError("`when` must be timezone-aware")

    date = when.date()
    minute = _minute_of_day(when)
    holiday = public_holiday_name(date)

    override = hours.override_for(date)
    if override is not None:
        if override.hours.is_closed:
            return OpenAssessment(
                status=OpenStatus.CLOSED,
                because=f"explicit override for {date.isoformat()}"
                + (f": {override.reason}" if override.reason else ""),
                holiday=holiday,
                used_override=True,
            )
        for r in override.hours.ranges:
            if r.contains(minute):
                return OpenAssessment(
                    status=OpenStatus.OPEN,
                    because=f"explicit override for {date.isoformat()} covers {r}",
                    matched=r,
                    holiday=holiday,
                    used_override=True,
                )
        return OpenAssessment(
            status=OpenStatus.CLOSED,
            because=f"explicit override for {date.isoformat()} does not cover this time",
            holiday=holiday,
            used_override=True,
        )

    if hours.weekly.is_empty:
        return OpenAssessment(
            status=OpenStatus.UNKNOWN,
            because="no opening hours on file",
            holiday=holiday,
        )

    # A public holiday with no override is the canonical escalation trigger. Weekly hours
    # describe an ordinary week and say nothing about whether a place opens on Christmas Day.
    if holiday is not None:
        return OpenAssessment(
            status=OpenStatus.UNKNOWN,
            because=(
                f"{date.isoformat()} is {holiday} and no holiday hours are on file; "
                "weekly hours do not govern a public holiday"
            ),
            holiday=holiday,
        )

    today = Weekday(date.weekday())
    today_hours = hours.weekly.for_weekday(today)

    # A range that crossed midnight belongs to the PREVIOUS day's entry: a Friday
    # 18:00-02:00 service covers 01:00 on Saturday. Checking only today's ranges is the
    # single most likely bug in this function, so yesterday is checked explicitly.
    yesterday = Weekday((date.weekday() - 1) % 7)
    yesterday_hours = hours.weekly.for_weekday(yesterday)

    if today_hours is None and yesterday_hours is None:
        return OpenAssessment(
            status=OpenStatus.UNKNOWN,
            because=f"no hours on file for {today.name.title()}",
            holiday=holiday,
        )

    if yesterday_hours is not None:
        for r in yesterday_hours.ranges:
            if r.crosses_midnight and r.contains(minute + MINUTES_PER_DAY):
                if not authoritative:
                    return OpenAssessment(
                        status=OpenStatus.UNKNOWN,
                        because=(
                            f"{yesterday.name.title()} {r} would cover this time, but the "
                            "hours expression was only partially understood"
                        ),
                        matched=r,
                        holiday=holiday,
                    )
                return OpenAssessment(
                    status=OpenStatus.OPEN,
                    because=f"{yesterday.name.title()} {r} runs past midnight into this time",
                    matched=r,
                    holiday=holiday,
                )

    if today_hours is not None:
        for r in today_hours.ranges:
            if r.contains(minute):
                if not authoritative:
                    return OpenAssessment(
                        status=OpenStatus.UNKNOWN,
                        because=(
                            f"{today.name.title()} {r} would cover this time, but the hours "
                            "expression was only partially understood"
                        ),
                        matched=r,
                        holiday=holiday,
                    )
                return OpenAssessment(
                    status=OpenStatus.OPEN,
                    because=f"{today.name.title()} {r} covers this time",
                    matched=r,
                    holiday=holiday,
                )

        if today_hours.is_closed:
            return OpenAssessment(
                status=OpenStatus.CLOSED,
                because=f"hours on file say closed on {today.name.title()}",
                holiday=holiday,
            )
        return OpenAssessment(
            status=OpenStatus.CLOSED,
            because=f"{today.name.title()} hours ({today_hours}) do not cover this time",
            holiday=holiday,
        )

    return OpenAssessment(
        status=OpenStatus.UNKNOWN,
        because=f"no hours on file for {today.name.title()}",
        holiday=holiday,
    )
