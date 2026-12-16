"""Stage 3: Reciprocal Rank Fusion, then a rule-based rerank.

**Why RRF rather than a weighted score blend.** The lexical half returns `ts_rank` values
(unbounded, corpus-dependent) and the vector half returns cosine distances (0-2, where lower is
better). Normalising those onto a common scale requires choosing a normalisation, and every
choice is a hidden tuning parameter that drifts as the corpus changes. RRF throws the scores
away and keeps only the ranks, so there is nothing to tune and nothing to drift. `k = 60` is the
value from the original paper, kept rather than fitted because fitting it on 121 rows would be
overfitting with extra steps.

**Why a rule-based rerank on top.** Fusion answers "how well does this match the words and the
meaning", which is not the same question as "should a group of eight with a coeliac diner be
sent here tonight". The rerank adjusts for evidence strength, freshness and coverage - all
things the diner stated or the data knows, none of which a similarity score can see.

**Why the rerank is measured in rank positions, not score points.** The first version of this
module added small floating-point bonuses to the fused score, with a comment asserting they
were "deliberately small relative to a top RRF score (~0.0164)". A test disproved it: with
k = 60 the *gap between adjacent ranks* at the top of the list is about 0.0005, so a bonus
budget of 0.016 could reshuffle thirty positions. The absolute size of an RRF score says
nothing about how much a bonus moves anything, because RRF scores are compressed into a narrow
band by construction.

So the adjustment is expressed in the unit a human can audit: a bounded number of places. A
candidate can be promoted past at most `MAX_RANK_ADJUSTMENT` better-matched candidates, no
matter how much evidence it carries. "Verified allergen statement moves you up two places" is
a claim a reviewer can check against the trace; "verified allergen statement adds 0.004" is
not.

The rerank only reorders. It cannot admit a candidate that the stage-1 filters rejected, and it
cannot promote a restaurant into satisfying an allergy. Those are decided elsewhere, in code.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.schemas import CoverageTier, EvidenceLevel, Severity

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.db.models import RestaurantRow
    from dinewise.schemas import DietaryNeed

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_RANK_ADJUSTMENT",
    "RRF_K",
    "FusedCandidate",
    "explain",
    "fuse_ranks",
    "rerank",
]

RRF_K = 60
"""From Cormack et al. 2009. Left at the published value: tuning it against 121 rows would be
overfitting, and a tuned constant nobody can justify is worse than a cited one."""


class FusedCandidate(BaseModel):
    """One candidate with the arithmetic that put it where it is.

    Every component is kept rather than just the total, because the trace has to be able to
    answer "why is this third?" - and "because its fused score was 0.0241" is not an answer a
    reviewer can check.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    restaurant_id: str
    lexical_rank: int | None = None
    semantic_rank: int | None = None
    rrf_score: float = 0.0
    fused_rank: int = 0
    """1-based position after fusion, before any rerank. Kept so the trace can show what the
    rerank changed - an adjustment whose starting point is not recorded cannot be audited."""

    rank_adjustment: int = 0
    """Places moved by the rerank. Positive promotes. Bounded by `MAX_RANK_ADJUSTMENT`."""

    reasons: tuple[str, ...] = Field(default_factory=tuple)

    @property
    def effective_rank(self) -> int:
        """The sort key the rerank actually used."""
        return self.fused_rank - self.rank_adjustment

    @property
    def found_by(self) -> str:
        if self.lexical_rank is not None and self.semantic_rank is not None:
            return "both"
        if self.lexical_rank is not None:
            return "lexical"
        if self.semantic_rank is not None:
            return "semantic"
        return "filter-only"


def fuse_ranks(
    lexical_ids: Sequence[str],
    semantic_ids: Sequence[str],
    *,
    filtered_ids: Sequence[str] = (),
    k: int = RRF_K,
) -> list[FusedCandidate]:
    """Combine two ranked id lists into one.

    `filtered_ids` are candidates that survived stage 1 but appeared in neither ranked list -
    they are included at zero RRF score rather than dropped. That matters for a thin
    neighborhood: with six restaurants in Bayview and a query mentioning none of them by word
    or meaning, both ranked lists can come back empty, and a retriever that then reported "no
    candidates" would trigger a web escalation to rediscover rows already sitting in the
    database.
    """
    scores: dict[str, float] = {}
    lex_rank: dict[str, int] = {}
    sem_rank: dict[str, int] = {}

    for rank, rid in enumerate(lexical_ids, start=1):
        lex_rank[rid] = rank
        scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank)
    for rank, rid in enumerate(semantic_ids, start=1):
        sem_rank[rid] = rank
        scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank)
    for rid in filtered_ids:
        scores.setdefault(rid, 0.0)

    candidates = [
        FusedCandidate(
            restaurant_id=rid,
            lexical_rank=lex_rank.get(rid),
            semantic_rank=sem_rank.get(rid),
            rrf_score=score,
        )
        for rid, score in scores.items()
    ]
    # Sorted by score, then id: a deterministic tie-break keeps the candidate set stable
    # across runs, which an eval corpus depends on.
    candidates.sort(key=lambda c: (-c.rrf_score, c.restaurant_id))
    return [c.model_copy(update={"fused_rank": i}) for i, c in enumerate(candidates, start=1)]


MAX_RANK_ADJUSTMENT = 5
"""The most places evidence may move a candidate, in either direction.

Five, so that a candidate carrying every signal can still be beaten by one that matched the
query better and carries none - the rerank refines the order, it does not replace it. The
number is a stated policy rather than a fitted parameter, and `make eval-retrieval` reports
recall with the rerank on and off so its effect is measured rather than assumed.
"""

# Points, in rank positions. A verified first-party statement for a need the diner actually
# declared is the strongest signal available here, so it is worth more than everything the
# freshness check can contribute together.
_POINTS_VERIFIED_DIET = 2
_POINTS_LIKELY_DIET = 1
_POINTS_HAS_HOURS = 1
_POINTS_FRESH_HOURS = 1
_POINTS_THIN_COVERAGE = -1


def _hours_age_days(row: RestaurantRow, now: dt.datetime) -> float | None:
    if row.hours_fetched_at is None:
        return None
    return (now - row.hours_fetched_at).total_seconds() / 86400.0


def rerank(
    candidates: Sequence[FusedCandidate],
    rows: Mapping[str, RestaurantRow],
    *,
    needs: Sequence[DietaryNeed] = (),
    now: dt.datetime | None = None,
) -> list[FusedCandidate]:
    """Adjust fused order using evidence strength, freshness and coverage.

    Each adjustment records a human-readable reason, which the trace prints verbatim. An
    unexplained reordering is indistinguishable from a bug.
    """
    at = now or dt.datetime.now(dt.UTC)
    reranked: list[FusedCandidate] = []

    for candidate in candidates:
        row = rows.get(candidate.restaurant_id)
        if row is None:
            # Admitted by the filters, so it stays; the rerank is not allowed to decide
            # membership, only order.
            reranked.append(candidate)
            continue

        points, reasons = _signals(row, needs, at)
        adjustment = max(-MAX_RANK_ADJUSTMENT, min(MAX_RANK_ADJUSTMENT, points))
        reranked.append(
            candidate.model_copy(update={"rank_adjustment": adjustment, "reasons": tuple(reasons)})
        )

    # Three keys, each earning its place:
    #   `effective_rank`   - the adjusted position, the point of the exercise.
    #   `-rank_adjustment` - when two candidates land on the same effective rank, the one that
    #                        was deliberately promoted goes first. Without this a promotion of
    #                        one place is a silent no-op: it merely ties with the candidate
    #                        above, which then wins on the stability key below. A signal worth
    #                        exactly one place - "has hours on file" - would never do anything.
    #   `fused_rank`       - stability. Candidates with equal adjustment keep the order
    #                        retrieval gave them, which is what makes the set reproducible
    #                        across runs and therefore usable as an eval corpus.
    reranked.sort(key=lambda c: (c.effective_rank, -c.rank_adjustment, c.fused_rank))
    return reranked


def _signals(
    row: RestaurantRow, needs: Sequence[DietaryNeed], at: dt.datetime
) -> tuple[int, list[str]]:
    """Points and the human-readable reason for each, before clamping."""
    points = 0
    reasons: list[str] = []

    # Evidence for a *declared* need only. A restaurant with a verified vegan menu gets no
    # credit when nobody at the table is vegan - rewarding it would quietly bias the whole
    # KB toward whichever restaurants publish the most dietary pages.
    if needs:
        by_kind = {d.kind: d for d in row.dietary}
        for need in needs:
            support = by_kind.get(need.kind.value) if by_kind else None
            level = getattr(support, "level", None)
            if level == EvidenceLevel.VERIFIED.value:
                points += _POINTS_VERIFIED_DIET
                reasons.append(f"first-party {need.kind.value} statement on file")
            elif level == EvidenceLevel.LIKELY.value and need.severity is Severity.PREFERENCE:
                # Deliberately not applied for an allergy. `likely` can never satisfy one, so
                # promoting for it would rank a restaurant higher on evidence that is about to
                # be reported as insufficient - the ranking would contradict the answer.
                points += _POINTS_LIKELY_DIET
                reasons.append(f"inferred {need.kind.value} support")

    if row.hours is not None:
        points += _POINTS_HAS_HOURS
        reasons.append("opening hours on file")
        age = _hours_age_days(row, at)
        if age is not None and age <= 7:
            points += _POINTS_FRESH_HOURS
            reasons.append(f"hours fetched {age:.0f}d ago")

    if row.coverage_tier == CoverageTier.THIN.value:
        # A nudge, not an exclusion. Thin coverage is a fact about our data, not about the
        # restaurant, and demoting it hard would hide the exact rows a diner asked for.
        points += _POINTS_THIN_COVERAGE
        reasons.append("thin-coverage neighborhood: fewer corroborating sources")

    return points, reasons


def explain(candidate: FusedCandidate) -> str:
    """One line for the trace."""
    ranks = []
    if candidate.lexical_rank is not None:
        ranks.append(f"keyword #{candidate.lexical_rank}")
    if candidate.semantic_rank is not None:
        ranks.append(f"vector #{candidate.semantic_rank}")
    where = ", ".join(ranks) or "filter only"
    moved = ""
    if candidate.rank_adjustment:
        direction = "up" if candidate.rank_adjustment > 0 else "down"
        moved = f", moved {direction} {abs(candidate.rank_adjustment)} place(s)"
    why = ("; " + "; ".join(candidate.reasons)) if candidate.reasons else ""
    return f"{candidate.restaurant_id}: {where}, fused #{candidate.fused_rank}{moved}{why}"
