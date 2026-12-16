"""Tests for the retrieval metrics — chiefly that they can fail.

The first version of `evals/retrieval_eval.py` scored 1.000 on every query and the number was
worthless: relevance was derived from neighborhood and cuisine, and those were also handed to
the SQL hard filter, so the relevant set and the filtered set were the same set. Nothing the
ranker did could change the result. `test_the_need_is_not_handed_to_the_hard_filter` is the
regression for that, and it is the most important test in this file.
"""

from __future__ import annotations

from dinewise.db.models import RestaurantRow
from evals.retrieval_eval import (
    K,
    QueryOutcome,
    RetrievalQuery,
    RetrievalReport,
    load_queries,
    relevant_ids,
)


def _row(
    rid: str, *, neighborhood: str, cuisines: list[str], band: int | None = None
) -> RestaurantRow:
    return RestaurantRow(
        id=rid,
        name=rid,
        address="1 Test St, San Francisco, CA",
        lat=37.76,
        lon=-122.42,
        neighborhood=neighborhood,
        coverage_tier="deep",
        website="https://example.invalid/",
        phone="+14155550123",
        cuisines=cuisines,
        style_tags=[],
        hours=None,
        price_band=band,
    )


class TestTheGraderCanFail:
    def test_the_need_is_not_handed_to_the_hard_filter(self) -> None:
        """Relevance comes from `cuisines`; the spec must not filter on it.

        If it did, the filtered set would equal the relevant set and recall would be 1.000 by
        arithmetic. This assertion is the whole reason the two fields are separate.
        """
        query = RetrievalQuery(
            id="R-01",
            intent="Mexican in the Mission",
            neighborhoods=("mission",),
            cuisines=("mexican",),
            free_text="tacos",
            rationale="x",
        )
        spec = query.spec()
        assert spec.cuisines == ()
        assert spec.neighborhoods == ("mission",)
        assert spec.free_text == "tacos"

    def test_a_query_may_still_filter_on_cuisine_when_that_is_the_point(self) -> None:
        query = RetrievalQuery(id="R-02", intent="x", filter_cuisines=("thai",), rationale="x")
        assert query.spec().cuisines == ("thai",)

    def test_every_committed_query_names_the_failure_it_would_expose(self) -> None:
        """The authoring rule, enforced rather than trusted: a query with no stated regression
        pads the denominator and makes the stack look better than it is."""
        queries = load_queries()
        assert queries
        for q in queries:
            assert len(q.rationale.strip()) > 40, q.id

    def test_no_committed_query_rests_on_price_band(self) -> None:
        """`price_band` is NULL on all 121 rows, so a price query derives an empty relevant set
        and reports a vacuous pass."""
        for q in load_queries():
            assert q.min_price_band is None and q.max_price_band is None, q.id


class TestRelevanceLabels:
    def test_attributes_are_conjunctive(self) -> None:
        rows = [
            _row("a", neighborhood="mission", cuisines=["mexican"]),
            _row("b", neighborhood="mission", cuisines=["italian"]),
            _row("c", neighborhood="chinatown", cuisines=["mexican"]),
        ]
        query = RetrievalQuery(
            id="R-01",
            intent="x",
            neighborhoods=("mission",),
            cuisines=("mexican",),
            rationale="x",
        )
        assert relevant_ids(rows, query) == frozenset({"a"})

    def test_a_row_matching_any_named_cuisine_counts(self) -> None:
        rows = [_row("a", neighborhood="mission", cuisines=["asian", "thai"])]
        query = RetrievalQuery(id="R-01", intent="x", cuisines=("thai",), rationale="x")
        assert relevant_ids(rows, query) == frozenset({"a"})


class TestTheArithmetic:
    def test_recall_is_measured_against_what_a_top_k_could_hold(self) -> None:
        """Twelve relevant rows cannot fit in a top-10, and scoring 10/12 as 0.83 would fail a
        ranker that returned every row it had room for."""
        outcome = QueryOutcome(query_id="R-07", relevant=12, retrieved_at_k=10, hits_at_k=10)
        assert outcome.achievable == K
        assert outcome.recall_at_k == 1.0

    def test_a_genuine_miss_still_scores_below_one(self) -> None:
        outcome = QueryOutcome(query_id="R-09", relevant=2, retrieved_at_k=10, hits_at_k=1)
        assert outcome.recall_at_k == 0.5

    def test_a_query_the_corpus_cannot_answer_is_excluded_not_zeroed(self) -> None:
        """Scoring it 0.0 would report a coverage gap as a ranking failure."""
        report = RetrievalReport(
            outcomes=(
                QueryOutcome(query_id="R-01", relevant=2, retrieved_at_k=10, hits_at_k=2),
                QueryOutcome(query_id="R-10", relevant=0, retrieved_at_k=10, hits_at_k=0),
            )
        )
        assert [o.query_id for o in report.scored] == ["R-01"]
        assert report.macro_recall == 1.0

    def test_the_targets_are_read_as_registered(self) -> None:
        missed = RetrievalReport(
            outcomes=(QueryOutcome(query_id="R-01", relevant=10, retrieved_at_k=10, hits_at_k=8),)
        )
        assert missed.macro_recall == 0.8
        assert not missed.meets_t1
        assert missed.meets_t2

    def test_a_single_violation_fails_t2(self) -> None:
        report = RetrievalReport(
            outcomes=(
                QueryOutcome(
                    query_id="R-01",
                    relevant=1,
                    retrieved_at_k=10,
                    hits_at_k=1,
                    violations_at_k=("Chez Maman: in hayes-valley, not ['mission']",),
                ),
            )
        )
        assert report.violations == 1
        assert not report.meets_t2
