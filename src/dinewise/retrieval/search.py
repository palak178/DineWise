"""Stage 4: run the three stages and compute the gap report.

This module is also the **escalation decision**, which is the hinge of the whole agent design.

The planner (an LLM) may *propose* that a gap exists. The retriever (this code) *decides*,
and escalation fires on the union of the two. That split is deliberate and defensible in both
directions:

- Code decides, so the eval criteria "class C always escalates" and "class A never
  over-escalates" are properties of a function rather than of a model's mood on the day. A
  measurable agent needs at least one load-bearing decision that is reproducible.
- The model can still add gaps, so the system is not merely an if-statement wearing an LLM.
  A planner that spots "this is a public holiday and the hours on file are weekly" can escalate
  for a reason the rules never anticipated, and that reason is recorded in the trace.

Every gap carries the specific thing that is missing, not a severity score. "Hours unknown for
3 of 6 candidates on a public holiday" tells the researcher node what to search for; "gap
score 0.7" tells it nothing.
"""

from __future__ import annotations

import datetime as dt
import logging
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from dinewise.db.models import RestaurantRow
from dinewise.kb.hours import OpenStatus, is_open_at
from dinewise.prose import agree, plural
from dinewise.retrieval.filters import FilterSpec, build_filter_query, describe_filters
from dinewise.retrieval.fuse import FusedCandidate, fuse_ranks, rerank
from dinewise.retrieval.lexical import build_lexical_query, compose_query_text
from dinewise.retrieval.semantic import (
    build_semantic_query,
    compose_semantic_profile,
    embed_query,
)
from dinewise.schemas import (
    CoverageTier,
    # Runtime import, not TYPE_CHECKING: `SearchSpec.needs` is a Pydantic field, and Pydantic
    # resolves field annotations at class-construction time. Under TYPE_CHECKING the name does
    # not exist then, and the model raises "is not fully defined" at the first instantiation -
    # which is a live request, long after lint and mypy have both passed. Fifth time this trap
    # has been hit in this codebase; see also neighborhoods.py, llm/router.py, kb/normalize.py
    # and kb/extract.py.
    DietaryNeed,
    EvidenceLevel,
    HoursRecord,
    Severity,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "GapKind",
    "GapReport",
    "RetrievalResult",
    "SearchSpec",
    "filter_spec_from",
    "search",
]

#: Hours older than this are treated as stale for an opening-time question. Seven days
#: because that is the cadence at which restaurants actually change hours, and because the
#: field TTL table in the freshness design uses the same number - two different staleness
#: definitions would be a bug waiting to happen.
HOURS_TTL_DAYS = 7

#: Below this many surviving candidates, the result is too thin to pick three from with any
#: confidence. Four, not three, so there is at least one alternative beyond the picks.
MIN_CANDIDATES = 4


class GapKind(StrEnum):
    THIN_COVERAGE = "thin_coverage"
    TOO_FEW_CANDIDATES = "too_few_candidates"
    NO_CANDIDATES = "no_candidates"
    HOURS_UNKNOWN = "hours_unknown"
    HOURS_STALE = "hours_stale"
    HOURS_NOT_AUTHORITATIVE = "hours_not_authoritative"
    PUBLIC_HOLIDAY = "public_holiday"
    ALLERGY_UNVERIFIED = "allergy_unverified"
    CUISINE_NOT_IN_KB = "cuisine_not_in_kb"
    OTHER = "other"
    """A gap outside every kind the rules check for.

    Only the planner ever produces this one; `search` never does. It is the deliberate escape
    hatch that keeps the escalation decision from collapsing into an `if` statement - the
    model can send the system to the live web for a reason nobody anticipated when these kinds
    were enumerated (a street closure, a request about a private room, a dish the tags do not
    describe). Every other kind names something the code assesses itself, so a planner
    proposal carrying one of those is checked against the code's own finding rather than
    believed."""


class Gap(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: GapKind
    detail: str = Field(description="What specifically is missing, in words a searcher can use.")
    restaurant_ids: tuple[str, ...] = ()


class GapReport(BaseModel):
    """The code-computed half of the escalation decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gaps: tuple[Gap, ...] = ()
    candidates_considered: int = 0
    evaluated: tuple[GapKind, ...] = Field(
        default=(),
        description="The kinds this run actually assessed, whether or not it found anything. "
        "Recorded because 'checked and found nothing' and 'never checked' are different "
        "claims, and only the first of them can overrule someone else's suspicion.",
    )

    @property
    def should_escalate(self) -> bool:
        return bool(self.gaps)

    @property
    def kinds(self) -> tuple[GapKind, ...]:
        return tuple(dict.fromkeys(g.kind for g in self.gaps))

    @property
    def resolved(self) -> frozenset[GapKind]:
        """Kinds the code assessed and found no gap for - its positive findings.

        This is what the retriever uses to decide whether a planner's suspicion adds anything.
        Deliberately derived from `evaluated` rather than from the full enum: a check that did
        not run this time resolves nothing, and treating "not applicable" as "verified fine"
        is how a planner's one genuinely useful warning would get silently dropped.
        """
        return frozenset(self.evaluated) - frozenset(self.kinds)

    def because(self) -> str:
        """One sentence for the trace's `decision` event."""
        if not self.gaps:
            return (
                f"knowledge base alone is sufficient: {self.candidates_considered} candidates, "
                "every hard constraint resolvable from stored evidence"
            )
        return "; ".join(f"{g.kind.value}: {g.detail}" for g in self.gaps)


class SearchSpec(BaseModel):
    """Everything one retrieval needs. Built from a validated `PlanRequest`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    neighborhoods: tuple[str, ...] = ()
    cuisines: tuple[str, ...] = ()
    style_tags: tuple[str, ...] = ()
    min_price_band: int | None = None
    max_price_band: int | None = None
    party_size: int | None = None
    needs: tuple[DietaryNeed, ...] = ()
    when: dt.datetime | None = None
    free_text: str | None = None
    occasion: str | None = None
    limit: int = 20
    candidate_pool: int = 50
    recommendable: int = Field(
        default=4,
        ge=1,
        description="How many of the ranked candidates could actually be put in front of the "
        "diner - `max_picks` plus the one fallback. The per-restaurant gap checks are scoped "
        "to this prefix rather than to the whole pool; see `_recommendable`.",
    )


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidates: tuple[FusedCandidate, ...] = ()
    gap_report: GapReport = GapReport()
    filters_applied: tuple[str, ...] = ()
    lexical_query: str = ""
    semantic_profile: str = ""
    filtered_count: int = 0

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(c.restaurant_id for c in self.candidates)


def _recommendable(rows: Sequence[RestaurantRow], spec: SearchSpec) -> Sequence[RestaurantRow]:
    """The ranked prefix that could actually be recommended.

    The per-restaurant gap checks run over this, not over the whole candidate pool, and that
    is a correctness fix rather than a tuning knob. `spec.limit` is 20 while a request asks
    for three picks and a fallback, so before this existed a single row at **rank 18** with
    no stored hours sent the entire run to the live web - over a restaurant that could never
    have been recommended, for a question nobody would ask about it. A-05 failed
    `over_escalates` in the first full run for exactly that, and A-02 and A-04 came within
    one rank of the same thing.

    That is the brief's fallback rule stated wrongly. "The knowledge base cannot answer this"
    has to mean the restaurants we would put in front of the diner, not the deepest tail of a
    pool that exists only to give the reranker something to sort.

    **The limitation, stated rather than hidden.** `agents/verifier.py` takes
    `kept[: max_picks + 1]` *after* dropping hard-rule failures, so attrition can promote a
    row from just outside this window into the picks, and its hours will not have been
    checked here. Headroom is deliberately zero anyway: the hard rules the verifier
    re-applies were already applied in `filters.py`, so attrition is normally nil, and when
    it is not, `_resolve_pick` emits an honest `could_not_verify` entry for the promoted row.
    The product degrades into saying so; it never asserts hours it does not have.

    Allergies are deliberately **not** scoped this way - see `_dietary_gaps`.
    """
    return rows[: spec.recommendable]


def _hours_gaps(rows: Sequence[RestaurantRow], when: dt.datetime, now: dt.datetime) -> list[Gap]:
    """Which candidates cannot answer "are you open then?" from stored data.

    Four distinct findings, kept distinct because they call for different searches:

    - **unknown**: no hours at all. Search for the restaurant's hours.
    - **stale**: hours older than the TTL. Re-check them.
    - **not authoritative**: the stored expression was only partly understood, so it can never
      return OPEN. Needs a human-readable source.
    - **public holiday**: the requested date is a US federal holiday and no override covers it.
      Weekly hours do not govern 25 December, and treating them as if they did is the single
      most likely way this product would confidently send eight people to a closed restaurant.
    """
    gaps: list[Gap] = []
    unknown: list[str] = []
    stale: list[str] = []
    not_authoritative: list[str] = []
    holiday: list[str] = []

    for row in rows:
        if row.hours is None:
            unknown.append(row.id)
            continue
        if row.hours_fetched_at is not None:
            age = (now - row.hours_fetched_at).total_seconds() / 86400.0
            if age > HOURS_TTL_DAYS:
                stale.append(row.id)

        record = HoursRecord.model_validate(row.hours)
        assessment = is_open_at(record, when)
        if assessment.holiday is not None and not assessment.used_override:
            holiday.append(row.id)
        elif assessment.status is OpenStatus.UNKNOWN:
            not_authoritative.append(row.id)

    if unknown:
        gaps.append(
            Gap(
                kind=GapKind.HOURS_UNKNOWN,
                detail=f"no opening hours on file for {plural(len(unknown), 'candidate')}",
                restaurant_ids=tuple(unknown),
            )
        )
    if stale:
        gaps.append(
            Gap(
                kind=GapKind.HOURS_STALE,
                detail=(
                    f"hours older than {HOURS_TTL_DAYS} days for "
                    f"{plural(len(stale), 'candidate')}; "
                    "menus and hours change faster than our snapshot"
                ),
                restaurant_ids=tuple(stale),
            )
        )
    if not_authoritative:
        gaps.append(
            Gap(
                kind=GapKind.HOURS_NOT_AUTHORITATIVE,
                detail=(
                    f"stored hours only partly parsed for "
                    f"{plural(len(not_authoritative), 'candidate')}, "
                    "so they cannot establish open/closed"
                ),
                restaurant_ids=tuple(not_authoritative),
            )
        )
    if holiday:
        gaps.append(
            Gap(
                kind=GapKind.PUBLIC_HOLIDAY,
                detail=(
                    f"{when.date().isoformat()} is a public holiday and "
                    f"{plural(len(holiday), 'candidate')} publish no holiday override; weekly hours "
                    "do not govern it"
                ),
                restaurant_ids=tuple(holiday),
            )
        )
    return gaps


def _dietary_gaps(rows: Sequence[RestaurantRow], needs: Sequence[DietaryNeed]) -> list[Gap]:
    """Allergies with no first-party verified statement.

    Always a gap when it occurs, even if the KB looks otherwise complete: an allergy is the one
    constraint this system refuses to satisfy by inference, so if nobody has published a
    statement the only honest moves are to go and look, or to say plainly that it could not be
    confirmed. Both require noticing first.

    Unlike the hours checks, this runs over the **whole** candidate pool rather than the
    recommendable prefix, and the asymmetry is deliberate. Scoping it would be defensible on
    the same logic - we only recommend four - but the two errors are not comparable. A missed
    hours gap costs a diner a wasted trip they can pre-empt with the phone number we hand
    them. A missed allergy gap is the one failure this product exists to prevent, and the
    cost of over-searching is a few cents and a second. When the two sides of a trade are that
    unequal, the cheap side wins; `safety/dietary.py` makes the same argument about inference.
    """
    gaps: list[Gap] = []
    for need in needs:
        if need.severity is not Severity.ALLERGY:
            continue
        missing = [
            row.id
            for row in rows
            if not any(
                d.kind == need.kind.value and d.level == EvidenceLevel.VERIFIED.value
                for d in row.dietary
            )
        ]
        if missing:
            gaps.append(
                Gap(
                    kind=GapKind.ALLERGY_UNVERIFIED,
                    detail=(
                        f"{need.kind.value} is declared as an allergy and "
                        f"{len(missing)} of {plural(len(rows), 'candidate')} "
                        f"{agree(len(missing), 'has', 'have')} no verified first-party "
                        "statement; inference is not acceptable for an allergy"
                    ),
                    restaurant_ids=tuple(missing),
                )
            )
    return gaps


def filter_spec_from(spec: SearchSpec) -> FilterSpec:
    """The stage-1 filter this search spec implies.

    Extracted from `search` because a second caller needs the *same* filter rather than a
    second opinion about it. `agents.retriever` re-counts against this spec when the candidate
    set comes back empty, to tell "your request excludes everything we hold" from "our search
    returned nothing it should have" - and a near-copy of this mapping there would be a
    hard-rule-free way for the two answers to drift apart and for the cross-check to start
    comparing two different questions.
    """
    return FilterSpec(
        neighborhoods=spec.neighborhoods,
        cuisines=spec.cuisines,
        style_tags=spec.style_tags,
        min_price_band=spec.min_price_band,
        max_price_band=spec.max_price_band,
        party_size=spec.party_size,
    )


async def search(
    session: AsyncSession,
    spec: SearchSpec,
    *,
    now: dt.datetime | None = None,
) -> RetrievalResult:
    """Filter, rank both ways, fuse, rerank, and report the gaps."""
    at = now or dt.datetime.now(dt.UTC)

    filter_spec = filter_spec_from(spec)
    filtered_rows = list(
        (await session.execute(build_filter_query(filter_spec, spec.needs))).scalars().all()
    )
    filtered_ids = [row.id for row in filtered_rows]
    rows_by_id = {row.id: row for row in filtered_rows}

    gaps: list[Gap] = []
    # Built alongside the checks rather than listed once at the top, so a check that is added
    # or skipped cannot drift from the claim about what was assessed.
    evaluated: list[GapKind] = [GapKind.NO_CANDIDATES]

    if not filtered_ids:
        # No candidates at all. Reported as its own gap kind rather than as "too few", because
        # the right response differs: zero means widen or go to the web, while three means
        # answer with what exists and say the set was thin.
        gaps.append(
            Gap(
                kind=GapKind.NO_CANDIDATES,
                detail=(
                    "no stored restaurant satisfies the hard filters: "
                    + "; ".join(describe_filters(filter_spec, spec.needs))
                ),
            )
        )
        return RetrievalResult(
            gap_report=GapReport(
                gaps=tuple(gaps), candidates_considered=0, evaluated=tuple(evaluated)
            ),
            filters_applied=tuple(describe_filters(filter_spec, spec.needs)),
        )

    dietary_terms = [n.kind.value for n in spec.needs]
    lexical_text = compose_query_text(
        cuisines=spec.cuisines,
        style_tags=spec.style_tags,
        free_text=spec.free_text,
        dietary_terms=dietary_terms,
    )
    semantic_text = compose_semantic_profile(
        cuisines=spec.cuisines,
        style_tags=spec.style_tags,
        neighborhoods=spec.neighborhoods,
        occasion=spec.occasion,
        free_text=spec.free_text,
    )

    lexical_ids: list[str] = []
    if lexical_text:
        lexical_rows = (
            await session.execute(
                build_lexical_query(
                    lexical_text, limit=spec.candidate_pool, restrict_to=filtered_ids
                )
            )
        ).all()
        lexical_ids = [rid for rid, _score in lexical_rows]

    semantic_ids: list[str] = []
    if semantic_text:
        vector = embed_query(semantic_text)
        semantic_rows = (
            await session.execute(
                build_semantic_query(vector, limit=spec.candidate_pool, restrict_to=filtered_ids)
            )
        ).all()
        semantic_ids = [rid for rid, _distance in semantic_rows]

    fused = fuse_ranks(lexical_ids, semantic_ids, filtered_ids=filtered_ids)
    ranked = rerank(fused, rows_by_id, needs=spec.needs, now=at)[: spec.limit]

    considered = [rows_by_id[c.restaurant_id] for c in ranked if c.restaurant_id in rows_by_id]

    evaluated.append(GapKind.TOO_FEW_CANDIDATES)
    if len(filtered_ids) < MIN_CANDIDATES:
        gaps.append(
            Gap(
                kind=GapKind.TOO_FEW_CANDIDATES,
                detail=(
                    f"only {plural(len(filtered_ids), 'stored candidate')} "
                    f"{agree(len(filtered_ids), 'survives', 'survive')} the hard filters, "
                    f"below the minimum of {MIN_CANDIDATES} needed to pick three and a "
                    "fallback"
                ),
                restaurant_ids=tuple(filtered_ids),
            )
        )

    evaluated.append(GapKind.THIN_COVERAGE)
    thin = [row.id for row in considered if row.coverage_tier == CoverageTier.THIN.value]
    if thin:
        gaps.append(
            Gap(
                kind=GapKind.THIN_COVERAGE,
                detail=(
                    f"{plural(len(thin), 'candidate')} "
                    f"{agree(len(thin), 'is', 'are')} in a neighborhood the knowledge "
                    "base covers thinly, so the stored set is unlikely to be the whole "
                    "picture"
                ),
                restaurant_ids=tuple(thin),
            )
        )

    requested = {c.lower() for c in spec.cuisines}
    if requested:
        evaluated.append(GapKind.CUISINE_NOT_IN_KB)
        present = {c.lower() for row in filtered_rows for c in row.cuisines}
        absent = sorted(requested - present)
        if absent:
            gaps.append(
                Gap(
                    kind=GapKind.CUISINE_NOT_IN_KB,
                    detail=f"no stored restaurant is tagged with {absent}",
                )
            )

    if spec.when is not None:
        evaluated.extend(
            (
                GapKind.HOURS_UNKNOWN,
                GapKind.HOURS_STALE,
                GapKind.HOURS_NOT_AUTHORITATIVE,
                GapKind.PUBLIC_HOLIDAY,
            )
        )
        gaps.extend(_hours_gaps(_recommendable(considered, spec), spec.when, at))
    evaluated.append(GapKind.ALLERGY_UNVERIFIED)
    gaps.extend(_dietary_gaps(considered, spec.needs))

    result = RetrievalResult(
        candidates=tuple(ranked),
        gap_report=GapReport(
            gaps=tuple(gaps),
            candidates_considered=len(considered),
            evaluated=tuple(evaluated),
        ),
        filters_applied=tuple(describe_filters(filter_spec, spec.needs)),
        lexical_query=lexical_text,
        semantic_profile=semantic_text,
        filtered_count=len(filtered_ids),
    )
    logger.info(
        "retrieval: %d filtered -> %d ranked; escalate=%s (%s)",
        len(filtered_ids),
        len(ranked),
        result.gap_report.should_escalate,
        [g.kind.value for g in gaps],
    )
    return result


async def load_rows(session: AsyncSession, ids: Sequence[str]) -> dict[str, RestaurantRow]:
    """Fetch full rows for a set of ids, preserving nothing about order.

    Used by the verifier and the writer, which need the whole record rather than the ranking.
    """
    if not ids:
        return {}
    rows = (
        (await session.execute(select(RestaurantRow).where(RestaurantRow.id.in_(list(ids)))))
        .scalars()
        .all()
    )
    return {row.id: row for row in rows}
