"""Fusion and rerank: pure arithmetic, so it can be pinned exactly.

The tests that matter here are not "does RRF compute 1/(k+r)" - they are the invariants the
rest of the system assumes: that fusion is deterministic, that a filter-only candidate is not
lost, that the rerank's authority is bounded to a stated number of places, and that an allergy
earns no promotion from inferred evidence. The last one is a safety property wearing a ranking
costume: if a restaurant were promoted for `likely` gluten-free evidence, the top-ranked answer
would be the one the verifier is about to refuse to vouch for.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest

from dinewise.retrieval.fuse import (
    MAX_RANK_ADJUSTMENT,
    RRF_K,
    FusedCandidate,
    explain,
    fuse_ranks,
    rerank,
)
from dinewise.schemas import DietaryNeed, DietKind, EvidenceLevel, Severity

NOW = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)


def _row(
    rid: str,
    *,
    dietary: list[tuple[str, str]] | None = None,
    hours: dict[str, Any] | None = None,
    hours_age_days: float | None = None,
    coverage_tier: str = "deep",
) -> Any:
    """A stand-in for `RestaurantRow`.

    A SimpleNamespace rather than a real ORM object because `rerank` reads five attributes and
    needs no database. Using the real model here would make the test depend on a live
    PostgreSQL connection to assert arithmetic, which is exactly the inversion that lets
    schema bugs hide behind green unit tests - so the real row is exercised in
    `tests/contract/test_retrieval_live.py` instead, where it can actually fail.
    """
    return SimpleNamespace(
        id=rid,
        dietary=[SimpleNamespace(kind=k, level=lvl) for k, lvl in (dietary or [])],
        hours=hours,
        hours_fetched_at=(
            None if hours_age_days is None else NOW - dt.timedelta(days=hours_age_days)
        ),
        coverage_tier=coverage_tier,
    )


class TestReciprocalRankFusion:
    def test_the_score_is_the_published_formula(self) -> None:
        fused = fuse_ranks(["a"], [])
        assert fused[0].rrf_score == pytest.approx(1.0 / (RRF_K + 1))

    def test_a_candidate_in_both_lists_outranks_one_in_either(self) -> None:
        fused = fuse_ranks(["a", "b"], ["b", "c"])
        by_id = {c.restaurant_id: c for c in fused}
        assert by_id["b"].rrf_score > by_id["a"].rrf_score
        assert by_id["b"].found_by == "both"
        assert by_id["a"].found_by == "lexical"
        assert by_id["c"].found_by == "semantic"

    def test_rank_one_in_one_list_can_lose_to_rank_two_in_both(self) -> None:
        """The whole point of fusion: agreement beats a single confident vote."""
        fused = fuse_ranks(["solo", "agreed"], ["other", "agreed"])
        assert fused[0].restaurant_id == "agreed"

    def test_order_is_deterministic_when_scores_tie(self) -> None:
        first = fuse_ranks(["b", "a"], ["a", "b"])
        second = fuse_ranks(["a", "b"], ["b", "a"])
        assert [c.restaurant_id for c in first] == [c.restaurant_id for c in second]

    def test_ranks_are_one_based_so_the_trace_reads_naturally(self) -> None:
        fused = fuse_ranks(["a", "b"], [])
        assert {c.restaurant_id: c.lexical_rank for c in fused} == {"a": 1, "b": 2}

    def test_a_filter_only_candidate_is_kept_at_zero_rather_than_dropped(self) -> None:
        """A thin neighborhood whose rows match neither words nor meaning must not be reported
        as 'no candidates' - that would send the agent to the web to rediscover rows already
        in the database."""
        fused = fuse_ranks([], [], filtered_ids=["x", "y"])
        assert [c.restaurant_id for c in fused] == ["x", "y"]
        assert all(c.rrf_score == 0.0 for c in fused)
        assert all(c.found_by == "filter-only" for c in fused)

    def test_a_filter_only_id_already_ranked_keeps_its_score(self) -> None:
        fused = fuse_ranks(["a"], [], filtered_ids=["a", "b"])
        by_id = {c.restaurant_id: c for c in fused}
        assert by_id["a"].rrf_score > 0.0
        assert by_id["b"].rrf_score == 0.0

    def test_empty_everything_yields_nothing_rather_than_raising(self) -> None:
        assert fuse_ranks([], []) == []


class TestRerankRespectsTheSafetyLadder:
    def test_a_verified_statement_for_a_declared_need_earns_a_bonus(self) -> None:
        need = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
        rows = {
            "with": _row("with", dietary=[("gluten_free", EvidenceLevel.VERIFIED.value)]),
            "without": _row("without"),
        }
        out = rerank(fuse_ranks(["without", "with"], []), rows, needs=[need], now=NOW)
        by_id = {c.restaurant_id: c for c in out}
        assert by_id["with"].rank_adjustment > by_id["without"].rank_adjustment
        assert any("first-party gluten_free statement" in r for r in by_id["with"].reasons)

    def test_an_allergy_earns_nothing_from_inferred_evidence(self) -> None:
        """The ranking must not contradict the answer. `likely` cannot satisfy an allergy, so
        promoting a restaurant for it would put the one the verifier is about to decline to
        vouch for at the top of the list."""
        need = DietaryNeed(kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY)
        rows = {"r": _row("r", dietary=[("peanut_free", EvidenceLevel.LIKELY.value)])}
        out = rerank(fuse_ranks(["r"], []), rows, needs=[need], now=NOW)
        assert out[0].rank_adjustment == 0
        assert out[0].reasons == ()

    def test_the_same_inferred_evidence_does_count_for_a_preference(self) -> None:
        need = DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE)
        rows = {"r": _row("r", dietary=[("vegan", EvidenceLevel.LIKELY.value)])}
        out = rerank(fuse_ranks(["r"], []), rows, needs=[need], now=NOW)
        assert out[0].rank_adjustment > 0
        assert any("inferred vegan support" in r for r in out[0].reasons)

    def test_evidence_for_an_undeclared_need_earns_nothing(self) -> None:
        """Otherwise every ranking quietly tilts toward whichever restaurants publish the most
        dietary pages, whatever the diner actually asked for."""
        rows = {"r": _row("r", dietary=[("vegan", EvidenceLevel.VERIFIED.value)])}
        out = rerank(fuse_ranks(["r"], []), rows, needs=[], now=NOW)
        assert out[0].rank_adjustment == 0

    def test_a_verified_statement_for_a_different_kind_earns_nothing(self) -> None:
        need = DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE)
        rows = {"r": _row("r", dietary=[("vegan", EvidenceLevel.VERIFIED.value)])}
        out = rerank(fuse_ranks(["r"], []), rows, needs=[need], now=NOW)
        assert out[0].rank_adjustment == 0


class TestRerankAuthorityIsBounded:
    @staticmethod
    def _maximally_evidenced(rid: str) -> tuple[Any, list[DietaryNeed]]:
        """A candidate carrying every signal the rerank rewards, and the needs that unlock
        them. Used to probe the upper bound, which is the only number worth testing: a bound
        that holds for a typical case and not the worst one is not a bound."""
        needs = [
            DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE),
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
            DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
        ]
        row = _row(
            rid,
            dietary=[
                ("vegan", EvidenceLevel.VERIFIED.value),
                ("halal", EvidenceLevel.VERIFIED.value),
                ("gluten_free", EvidenceLevel.VERIFIED.value),
            ],
            hours={"weekly": {}},
            hours_age_days=0,
        )
        return row, needs

    def test_no_amount_of_evidence_exceeds_the_declared_ceiling(self) -> None:
        row, needs = self._maximally_evidenced("loaded")
        out = rerank(fuse_ranks(["loaded"], []), {"loaded": row}, needs=needs, now=NOW)
        assert out[0].rank_adjustment == MAX_RANK_ADJUSTMENT, (
            "the raw points for three verified statements plus fresh hours exceed the "
            "ceiling; the ceiling is what makes the rerank's authority a stated policy"
        )

    def test_a_candidate_cannot_be_promoted_past_more_than_the_ceiling(self) -> None:
        """The property the whole design rests on. A fully-evidenced candidate sitting below
        the ceiling's worth of better matches must stay below the top one."""
        loaded, needs = self._maximally_evidenced("loaded")
        ids = [f"better{i}" for i in range(MAX_RANK_ADJUSTMENT + 1)] + ["loaded"]
        rows: dict[str, Any] = {i: _row(i) for i in ids[:-1]}
        rows["loaded"] = loaded
        out = rerank(fuse_ranks(ids, ids), rows, needs=needs, now=NOW)
        assert out[0].restaurant_id == "better0"
        assert [c.restaurant_id for c in out].index("loaded") >= 1

    def test_the_ceiling_is_reachable_so_evidence_is_not_decorative(self) -> None:
        """The mirror of the test above: a bound that nothing ever reaches is a bound on
        nothing. With fewer better matches than the ceiling, evidence does take the top."""
        loaded, needs = self._maximally_evidenced("loaded")
        ids = ["better0", "better1", "loaded"]
        rows: dict[str, Any] = {"better0": _row("better0"), "better1": _row("better1")}
        rows["loaded"] = loaded
        out = rerank(fuse_ranks(ids, ids), rows, needs=needs, now=NOW)
        assert out[0].restaurant_id == "loaded"

    def test_fresh_hours_beat_stale_hours_beat_no_hours(self) -> None:
        rows = {
            "fresh": _row("fresh", hours={"weekly": {}}, hours_age_days=1),
            "stale": _row("stale", hours={"weekly": {}}, hours_age_days=60),
            "none": _row("none"),
        }
        out = rerank(fuse_ranks([], [], filtered_ids=list(rows)), rows, now=NOW)
        assert [c.restaurant_id for c in out] == ["fresh", "stale", "none"]

    def test_hours_with_no_fetch_timestamp_count_as_present_but_not_fresh(self) -> None:
        rows = {
            "dated": _row("dated", hours={"weekly": {}}, hours_age_days=0),
            "undated": _row("undated", hours={"weekly": {}}),
        }
        out = rerank(fuse_ranks([], [], filtered_ids=list(rows)), rows, now=NOW)
        assert out[0].restaurant_id == "dated"
        assert any("opening hours on file" in r for r in out[1].reasons)

    def test_thin_coverage_costs_exactly_one_place(self) -> None:
        rows = {
            "thin": _row("thin", coverage_tier="thin"),
            "deep": _row("deep", coverage_tier="deep"),
        }
        out = rerank(fuse_ranks(["thin"], ["thin"], filtered_ids=list(rows)), rows, now=NOW)
        assert [c.restaurant_id for c in out] == ["deep", "thin"]
        assert next(c for c in out if c.restaurant_id == "thin").rank_adjustment == -1

    def test_thin_coverage_cannot_push_a_match_below_a_clearly_worse_one(self) -> None:
        """A nudge, not an exclusion. Thin coverage is a fact about our data, not about the
        restaurant: a diner who asks for Bayview must still be shown Bayview."""
        rows = {
            "thin": _row("thin", coverage_tier="thin"),
            **{f"worse{i}": _row(f"worse{i}") for i in range(3)},
        }
        ranked = ["thin", "worse0", "worse1", "worse2"]
        out = rerank(fuse_ranks(ranked, ranked, filtered_ids=list(rows)), rows, now=NOW)
        assert [c.restaurant_id for c in out].index("thin") <= 1

    def test_thin_coverage_is_never_removed_from_the_candidate_set(self) -> None:
        rows = {"thin": _row("thin", coverage_tier="thin")}
        out = rerank(fuse_ranks([], [], filtered_ids=["thin"]), rows, now=NOW)
        assert [c.restaurant_id for c in out] == ["thin"]


class TestRerankStructuralGuarantees:
    def test_rerank_never_adds_or_removes_a_candidate(self) -> None:
        fused = fuse_ranks(["a", "b"], ["c"])
        out = rerank(fused, {"a": _row("a")}, now=NOW)
        assert {c.restaurant_id for c in out} == {"a", "b", "c"}, (
            "a candidate with no row must survive: it was admitted by the filters, and the "
            "rerank is not allowed to decide membership"
        )

    def test_a_candidate_with_no_row_is_passed_through_untouched(self) -> None:
        fused = fuse_ranks(["ghost"], [])
        out = rerank(fused, {}, now=NOW)
        assert out[0].rank_adjustment == 0
        assert out[0].rrf_score == fused[0].rrf_score

    def test_rerank_does_not_mutate_its_input(self) -> None:
        fused = fuse_ranks(["a"], [])
        before = fused[0].model_dump()
        rerank(fused, {"a": _row("a", hours={"weekly": {}})}, now=NOW)
        assert fused[0].model_dump() == before

    def test_effective_rank_is_the_fused_rank_less_the_adjustment(self) -> None:
        candidate = FusedCandidate(restaurant_id="a", fused_rank=7, rank_adjustment=2)
        assert candidate.effective_rank == 5

    def test_fusion_records_the_pre_rerank_position(self) -> None:
        """Without it the trace shows where a candidate ended up but not where it started,
        and an adjustment whose starting point is unrecorded cannot be audited."""
        fused = fuse_ranks(["a", "b", "c"], [])
        assert [c.fused_rank for c in fused] == [1, 2, 3]

    def test_rerank_is_deterministic_for_the_same_inputs(self) -> None:
        rows = {k: _row(k, hours={"weekly": {}}) for k in ("a", "b", "c")}
        fused = fuse_ranks([], [], filtered_ids=list(rows))
        first = [c.restaurant_id for c in rerank(fused, rows, now=NOW)]
        second = [c.restaurant_id for c in rerank(fused, rows, now=NOW)]
        assert first == second


class TestExplainIsCheckableByAHuman:
    def test_it_names_both_ranks_and_the_reasons(self) -> None:
        need = DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE)
        rows = {"r": _row("r", dietary=[("vegan", EvidenceLevel.VERIFIED.value)])}
        out = rerank(fuse_ranks(["r"], ["r"]), rows, needs=[need], now=NOW)
        line = explain(out[0])
        assert "keyword #1" in line
        assert "vector #1" in line
        assert "fused #1" in line
        assert "first-party vegan statement on file" in line

    def test_it_states_the_movement_in_places_not_in_score_points(self) -> None:
        """A reviewer can check 'moved up 2 places' against the trace. Nobody can check
        'added 0.004'."""
        need = DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE)
        rows = {
            "a": _row("a"),
            "b": _row("b"),
            "c": _row("c", dietary=[("halal", EvidenceLevel.VERIFIED.value)]),
        }
        out = rerank(fuse_ranks(["a", "b", "c"], []), rows, needs=[need], now=NOW)
        promoted = next(c for c in out if c.restaurant_id == "c")
        assert "moved up 2 place(s)" in explain(promoted)

    def test_a_filter_only_candidate_says_so(self) -> None:
        out = fuse_ranks([], [], filtered_ids=["r"])
        assert "filter only" in explain(out[0])
