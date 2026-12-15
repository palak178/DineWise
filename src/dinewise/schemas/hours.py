"""Opening hours.

Hours drive the hardest constraint in the product — "is this place open when the group
wants to eat" — and they are also the field most likely to be wrong, since they change
without notice and OSM carries them for only half of SF venues (see
`docs/osm_coverage_spike.md`).

Two deliberate representation choices:

1. **Minutes from midnight, not `datetime.time`.** A kitchen that closes at 02:00 is open
   *past* midnight, and modelling that as a `time` forces every consumer to re-derive
   whether 02:00 belongs to today or tomorrow. `close_min = 1560` says it plainly, and
   makes "open at 23:30" a single comparison instead of a special case.
2. **Date overrides are first-class.** Holiday hours are not a variation of weekly hours;
   they replace them. The brief's canonical eval case turns on exactly this, so it is
   modelled rather than patched.

Evaluation logic lives in `dinewise.kb.hours`, not here — the deterministic graders must be
able to recompute "was this open?" independently of whatever the agent asserted, so the
rule cannot live on the data object the agent produced.
"""

from __future__ import annotations

import datetime as dt
from enum import IntEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

MINUTES_PER_DAY = 1440


class Weekday(IntEnum):
    """Matches `datetime.date.weekday()` so there is never a conversion to get wrong."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6


class TimeRange(BaseModel):
    """One contiguous open period, in minutes from midnight of the opening day.

    `close_min` may exceed 1440 to express closing after midnight: 18:00–02:00 is
    `TimeRange(open_min=1080, close_min=1560)`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    open_min: int = Field(ge=0, lt=MINUTES_PER_DAY)
    close_min: int = Field(gt=0, le=MINUTES_PER_DAY * 2)

    @model_validator(mode="after")
    def _ordered(self) -> TimeRange:
        if self.close_min <= self.open_min:
            raise ValueError(
                f"close_min ({self.close_min}) must be after open_min ({self.open_min}); "
                "for a past-midnight close use close_min > 1440"
            )
        return self

    @property
    def crosses_midnight(self) -> bool:
        return self.close_min > MINUTES_PER_DAY

    def contains(self, minute_of_day: int) -> bool:
        """Whether a minute-of-day on *this range's opening day* falls inside the range."""
        return self.open_min <= minute_of_day < self.close_min

    def __str__(self) -> str:
        def fmt(m: int) -> str:
            return f"{(m // 60) % 24:02d}:{m % 60:02d}"

        suffix = " (+1d)" if self.crosses_midnight else ""
        return f"{fmt(self.open_min)}-{fmt(self.close_min)}{suffix}"


class DayHours(BaseModel):
    """Open periods for a single day. An empty tuple means closed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ranges: tuple[TimeRange, ...] = ()

    @model_validator(mode="after")
    def _non_overlapping_and_sorted(self) -> DayHours:
        """Overlapping ranges mean the parser misread the page; failing loudly beats
        silently double-counting a split lunch/dinner service."""
        prev_close = -1
        for r in self.ranges:
            if r.open_min < prev_close:
                raise ValueError(f"overlapping or unsorted ranges: {[str(x) for x in self.ranges]}")
            prev_close = r.close_min
        return self

    @property
    def is_closed(self) -> bool:
        return not self.ranges

    def __str__(self) -> str:
        return "closed" if self.is_closed else ", ".join(str(r) for r in self.ranges)


class WeeklyHours(BaseModel):
    """The regular week. Missing days are treated as unknown, not as closed.

    The distinction matters: `days={}` means "we have no hours for this place" and must
    trigger escalation to the live web, whereas `days={MONDAY: DayHours()}` positively
    asserts it is shut on Mondays. Collapsing the two would let the system claim a place
    is closed on no evidence.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    days: dict[Weekday, DayHours] = Field(default_factory=dict)
    raw: str | None = Field(
        default=None,
        description="The source string this was parsed from (e.g. an OSM `opening_hours` "
        "expression), kept so a parsing dispute can be settled against the original.",
    )

    @property
    def is_empty(self) -> bool:
        return not self.days

    def for_weekday(self, weekday: Weekday) -> DayHours | None:
        return self.days.get(weekday)


class DateOverride(BaseModel):
    """Hours for one specific calendar date, replacing the weekly pattern.

    This is how holiday hours are represented. `reason` is shown to the user, because
    "closed for Thanksgiving" is more useful than "closed".
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    date: dt.date
    hours: DayHours
    reason: str | None = None


class HoursRecord(BaseModel):
    """Everything known about when a restaurant is open."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    weekly: WeeklyHours = Field(default_factory=WeeklyHours)
    overrides: tuple[DateOverride, ...] = ()

    @property
    def is_empty(self) -> bool:
        """No usable hours at all — the caller must escalate rather than assume."""
        return self.weekly.is_empty and not self.overrides

    def override_for(self, date: dt.date) -> DateOverride | None:
        for o in self.overrides:
            if o.date == date:
                return o
        return None
