"""Stage 1: deterministic hard filters, in SQL.

The guiding rule of the whole system lives here: **an LLM may narrow or describe a candidate
set; it may never admit a candidate that code rejected.** Everything a diner states as a
requirement - neighborhood, price, party size, an allergy - is enforced by a WHERE clause
that no prompt can talk its way past.

Two filters are deliberately *not* here, and the reasons matter:

**Opening hours.** Expressible in SQL only by reimplementing the OSM hours grammar in
PostgreSQL. It is evaluated in Python (`dinewise.kb.hours`) instead, which keeps one
implementation, keeps it unit-tested against real expressions, and - the real reason - lets
the deterministic graders recompute "was this open at T" *independently of the query that
produced the answer*. A grader sharing the retrieval layer's SQL could not catch a bug in it.

**Allergies.** Filtering `dietary.level = 'verified'` in SQL looks right and is subtly wrong:
it silently drops every restaurant that simply has not published an allergen statement, so a
diner with coeliac disease would receive a confident short list and never learn that forty
other places exist which nobody has asked yet. The brief asks the product to say "I cannot
confirm, here is the number and the question" - it cannot say that about rows the query
already deleted. Allergy resolution is therefore a *ranking and reporting* concern, handled by
`safety/dietary.py` on candidates this stage returns.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy import Select, and_, false, func, or_, select, true

from dinewise.db.models import RestaurantRow
from dinewise.schemas import Severity

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.sql.elements import ColumnElement

    from dinewise.schemas import DietaryNeed

logger = logging.getLogger(__name__)

__all__ = [
    "FilterSpec",
    "build_filter_query",
    "describe_filters",
]


class FilterSpec:
    """The hard constraints, separated from how they are applied.

    A plain class rather than a Pydantic model because it is constructed from an already
    validated `PlanRequest` and exists only to be turned into SQL - validating twice would
    just mean two places to keep in step.
    """

    __slots__ = (
        "cuisines",
        "exclude_ids",
        "max_price_band",
        "min_price_band",
        "neighborhoods",
        "party_size",
        "style_tags",
    )

    def __init__(
        self,
        *,
        neighborhoods: Sequence[str] = (),
        cuisines: Sequence[str] = (),
        style_tags: Sequence[str] = (),
        min_price_band: int | None = None,
        max_price_band: int | None = None,
        party_size: int | None = None,
        exclude_ids: Sequence[str] = (),
    ) -> None:
        self.neighborhoods = tuple(neighborhoods)
        self.cuisines = tuple(cuisines)
        self.style_tags = tuple(style_tags)
        self.min_price_band = min_price_band
        self.max_price_band = max_price_band
        self.party_size = party_size
        self.exclude_ids = tuple(exclude_ids)


def _price_conditions(spec: FilterSpec) -> list[ColumnElement[bool]]:
    """Price band, treating 'unknown' as eligible rather than excluded.

    `price_band IS NULL` passes the filter on purpose. OSM states a price band for almost
    nothing, so excluding unpriced rows would empty the result set and then report that San
    Francisco has no affordable restaurants. The unknown-ness travels with the candidate and
    is surfaced in the constraint matrix as unverified, which is a true statement; dropping
    the row would turn a gap in the data into a false claim about the city.
    """
    conditions: list[ColumnElement[bool]] = []
    if spec.min_price_band is not None:
        conditions.append(
            or_(RestaurantRow.price_band.is_(None), RestaurantRow.price_band >= spec.min_price_band)
        )
    if spec.max_price_band is not None:
        conditions.append(
            or_(RestaurantRow.price_band.is_(None), RestaurantRow.price_band <= spec.max_price_band)
        )
    return conditions


def _party_conditions(spec: FilterSpec) -> list[ColumnElement[bool]]:
    """Party size, excluding only a *stated* inability to seat the group.

    Same asymmetry as price, for the same reason: `max_party_size IS NULL` means nobody has
    told us, not "cannot seat eight". Only a row that explicitly states a smaller maximum, or
    explicitly says it does not take large parties, is removed - a positive contradiction,
    never an absence.
    """
    if spec.party_size is None:
        return []
    return [
        or_(
            RestaurantRow.max_party_size.is_(None),
            RestaurantRow.max_party_size >= spec.party_size,
        ),
        or_(
            RestaurantRow.accepts_large_parties.is_(None),
            RestaurantRow.accepts_large_parties.is_(True),
            # A hard "no large parties" only disqualifies when the group actually is large.
            # Six is the threshold most restaurants themselves use. `true()` rather than the
            # bare Python bool so the expression stays a SQL element mypy can type.
            true() if spec.party_size <= 6 else false(),
        ),
    ]


def _dietary_exclusions(needs: Sequence[DietaryNeed]) -> list[ColumnElement[bool]]:
    """No dietary filtering happens in SQL. Returns nothing, on purpose.

    This is the same argument as the allergy case in the module docstring, extended to
    preferences once the data was looked at properly.

    A contradiction - "our kitchen is not suitable for severe allergies" - is the only thing
    that could justify removing a row, and it is resolved per candidate by
    `safety.dietary.resolve_need`, which takes `contradicted` as an argument rather than
    reading it from a column. There is deliberately no such column: a boolean in the database
    would be a conclusion stored without the sentence that produced it, and every other
    safety-relevant value in this schema travels with its quoted evidence.

    `needs` is still accepted and still reaches `describe_filters`, so the trace records that
    a declared need was *seen* and deliberately not filtered. A reviewer who spots an allergy
    in the request and no matching WHERE clause should find the reason stated, not infer that
    it was forgotten.
    """
    _ = needs
    return []


def build_filter_query(
    spec: FilterSpec,
    needs: Sequence[DietaryNeed] = (),
    *,
    limit: int | None = None,
) -> Select[RestaurantRow]:
    """Compose stage 1 into a single SELECT."""
    conditions: list[ColumnElement[bool]] = []

    if spec.neighborhoods:
        conditions.append(RestaurantRow.neighborhood.in_(spec.neighborhoods))
    if spec.cuisines:
        # Array overlap: a restaurant matching any requested cuisine qualifies. Uses the GIN
        # index on `cuisines`.
        conditions.append(RestaurantRow.cuisines.overlap(list(spec.cuisines)))
    # `style_tags` is deliberately NOT a condition. Three reasons, in order of weight:
    #
    # 1. **It is not a hard constraint.** Area, party size, budget, opening time and dietary
    #    needs are things an answer can be *wrong* about. "Lively" is a preference: a quiet
    #    room that fits eight people at 7.30pm on their budget is a worse match, not an
    #    incorrect one. Hard filters are for correctness; ranking is for fit.
    # 2. **It violates this module's own rule that silence is kept.** `_price_conditions` and
    #    `_party_conditions` both keep rows whose value is unknown, because an absent value is
    #    not a negative one. An array overlap does the opposite: it drops every restaurant with
    #    no style tags at all, and 52 of the 121 rows have none. A venue nobody has described
    #    as lively is not thereby known to be dull.
    # 3. **The ranking halves already carry it.** `semantic.compose_profile` and
    #    `lexical.build_query` are both given `style_tags`, and `lexical` documents this exact
    #    lesson in its own docstring: "ANDing five style adjectives would eliminate everything,
    #    and style is better served by the vector half". Filtering on it here contradicted that.
    #
    # Found by eval case A-01, which asks for a lively Mexican place in the Mission. Five such
    # restaurants exist; none carries the `lively` tag, and only 2 of 121 rows do. So the hard
    # filter emptied the candidate set, the verifier had nothing to verify, and the product
    # answered "no restaurants match" about a request five rows satisfy - telling the user
    # something false about the Mission rather than something true about our tagging.
    if spec.exclude_ids:
        conditions.append(RestaurantRow.id.not_in(spec.exclude_ids))

    conditions.extend(_price_conditions(spec))
    conditions.extend(_party_conditions(spec))
    conditions.extend(_dietary_exclusions(needs))

    query = select(RestaurantRow)
    if conditions:
        query = query.where(and_(*conditions))
    # A stable secondary sort so repeated identical queries return rows in the same order;
    # fusion below is rank-based, and an unstable input order would make scores jitter.
    query = query.order_by(RestaurantRow.id)
    if limit is not None:
        query = query.limit(limit)
    return query


def describe_filters(spec: FilterSpec, needs: Sequence[DietaryNeed] = ()) -> list[str]:
    """Human-readable filter list for the trace.

    The trace has to show *why* a candidate set is what it is, and "applied 4 filters" is not
    an explanation anyone can check. Allergies are described as not-filtered, explicitly,
    because a reviewer who sees an allergy in the request and no corresponding filter should
    find the reason here rather than assume it was forgotten.
    """
    parts: list[str] = []
    if spec.neighborhoods:
        parts.append(f"neighborhood in {list(spec.neighborhoods)}")
    if spec.cuisines:
        parts.append(f"cuisine overlaps {list(spec.cuisines)}")
    if spec.style_tags:
        # Named as *not* filtered, for the same reason allergies are below: a reviewer who
        # sees "lively" in the request and no matching WHERE clause should find the reason
        # stated here rather than conclude it was forgotten.
        parts.append(
            f"style {list(spec.style_tags)} is NOT filtered - a preference, not a hard "
            "constraint; it ranks candidates instead"
        )
    if spec.min_price_band is not None or spec.max_price_band is not None:
        parts.append(
            f"price_band in [{spec.min_price_band or 1}, {spec.max_price_band or 4}] "
            "or unknown (unknown is kept, not excluded)"
        )
    if spec.party_size is not None:
        parts.append(
            f"seats {spec.party_size} unless the venue states a smaller maximum (silence is kept)"
        )
    for need in needs:
        if need.severity is Severity.ALLERGY:
            parts.append(
                f"allergy {need.kind.value}: NOT filtered in SQL - resolved per candidate by "
                "the evidence ladder, so 'nobody has published a statement' can be reported "
                "rather than silently excluded"
            )
        else:
            parts.append(f"preference {need.kind.value}: only contradicting venues excluded")
    if spec.exclude_ids:
        parts.append(f"{len(spec.exclude_ids)} id(s) explicitly excluded")
    return parts or ["no hard filters applied"]


def count_query(spec: FilterSpec, needs: Sequence[DietaryNeed] = ()) -> Select[int]:
    """How many rows survive stage 1, for the gap report."""
    inner = build_filter_query(spec, needs).subquery()
    return select(func.count()).select_from(inner)
