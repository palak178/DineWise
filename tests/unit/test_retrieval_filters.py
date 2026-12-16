"""Stage 1 filters, compiled against the PostgreSQL dialect.

A warning about what these tests are worth, since this project has been bitten by exactly
this: compiling SQL is not executing it. Thirty-six unit tests compiled the schema's DDL
happily while `alembic upgrade head` could not run at all. So these assert the *shape* of the
WHERE clause - which conditions appear, which deliberately do not - and the behavioural claims
are tested against a real server in `tests/contract/test_retrieval_live.py`.

The shape still matters: the asymmetries here are the ones that decide whether a diner with
coeliac disease is told "here are four places" or "here are four places and forty nobody has
asked yet", and a missing `IS NULL` is invisible in a passing end-to-end test.
"""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import postgresql

from dinewise.retrieval.filters import (
    FilterSpec,
    build_filter_query,
    count_query,
    describe_filters,
)
from dinewise.schemas import DietaryNeed, DietKind, Severity

ALLERGY = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
PREFERENCE = DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE)


def sql(spec: FilterSpec, needs: tuple[DietaryNeed, ...] = ()) -> str:
    """Compiled SQL with literals inlined, so assertions can read like the query does."""
    return str(
        build_filter_query(spec, needs).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def where(spec: FilterSpec, needs: tuple[DietaryNeed, ...] = ()) -> str:
    """Just the WHERE clause.

    Needed because `select(RestaurantRow)` names every column in the SELECT list, so a naive
    substring search for `hours` or `max_party_size` finds the projection and reports a filter
    that is not there. An absence assertion against the whole statement would have passed for
    the wrong reason - or, as happened here, failed for the wrong reason.
    """
    compiled = sql(spec, needs)
    _, _, clause = compiled.partition("WHERE")
    return clause


class TestWhatIsFiltered:
    def test_an_empty_spec_filters_nothing_but_still_orders_deterministically(self) -> None:
        compiled = sql(FilterSpec())
        assert "WHERE" not in compiled
        assert "ORDER BY restaurants.id" in compiled

    def test_neighborhoods_become_an_in_clause(self) -> None:
        compiled = sql(FilterSpec(neighborhoods=["mission", "bayview"]))
        assert "restaurants.neighborhood IN ('mission', 'bayview')" in compiled

    def test_cuisines_use_array_overlap_so_any_match_qualifies(self) -> None:
        compiled = sql(FilterSpec(cuisines=["thai", "vietnamese"]))
        assert "&&" in compiled, "overlap, not containment: one matching cuisine is enough"

    def test_style_tags_are_not_filtered_at_all(self) -> None:
        """A preference must never empty the candidate set.

        This test asserted the opposite until eval case A-01 showed what that costs: five
        Mexican restaurants exist in the Mission, none carries the `lively` tag (only 2 of 121
        rows do), so the overlap filter returned nothing and the product said "no restaurants
        match" about a request five rows satisfy. That is a false statement about the Mission
        dressed as a true one about our tagging.

        It also broke this module's own rule that silence is kept: `_price_conditions` and
        `_party_conditions` both retain rows whose value is unknown, while an array overlap
        drops every row with no style tags — 52 of 121. Style now ranks candidates through the
        lexical and semantic halves, which were already given it.
        """
        compiled = sql(FilterSpec(style_tags=["lively"]))
        assert "WHERE" not in compiled, "style is a preference and must not constrain the set"
        # `style_tags` appears in the SELECT list because it is a column of the table; what
        # must not appear is an overlap operator constraining it.
        assert "&&" not in compiled

    def test_style_still_reaches_the_ranking_halves(self) -> None:
        """Not filtered is not the same as ignored.

        The guard against over-correcting: dropping the filter would be wrong if style then
        stopped influencing the answer at all, since a diner who asked for lively would get a
        set ranked as though they had not.
        """
        from dinewise.retrieval.lexical import compose_query_text
        from dinewise.retrieval.semantic import compose_semantic_profile

        assert "lively" in compose_semantic_profile(style_tags=["lively"])
        assert "lively" in compose_query_text(style_tags=["lively"])

    def test_the_trace_says_style_was_seen_and_deliberately_not_filtered(self) -> None:
        """Otherwise a reviewer cannot tell a decision from an omission.

        Same contract the allergy note has: a request field with no WHERE clause behind it
        must appear in the filter description with its reason, or the only honest reading is
        that somebody forgot it.
        """
        described = " ".join(describe_filters(FilterSpec(style_tags=["lively"])))
        assert "lively" in described
        assert "NOT filtered" in described

    def test_excluded_ids_become_a_not_in_clause(self) -> None:
        compiled = sql(FilterSpec(exclude_ids=["osm:node:1"]))
        assert "NOT IN" in compiled

    def test_a_limit_is_applied_only_when_asked_for(self) -> None:
        assert "LIMIT" not in sql(FilterSpec())
        limited = str(
            build_filter_query(FilterSpec(), limit=5).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "LIMIT 5" in limited


class TestUnknownIsEligibleNotExcluded:
    """The asymmetry the whole candidate set depends on.

    OSM states a price band for almost nothing and a party-size maximum for nothing at all.
    Excluding rows that are merely silent would empty the result and then report that San
    Francisco has no affordable restaurants - turning a gap in our data into a false claim
    about the city.
    """

    @pytest.mark.parametrize(
        ("spec", "column"),
        [
            (FilterSpec(min_price_band=2), "price_band"),
            (FilterSpec(max_price_band=3), "price_band"),
            (FilterSpec(party_size=8), "max_party_size"),
        ],
    )
    def test_a_null_value_passes_the_filter(self, spec: FilterSpec, column: str) -> None:
        compiled = sql(spec)
        assert f"restaurants.{column} IS NULL" in compiled
        assert " OR " in compiled

    def test_both_price_bounds_are_applied_independently(self) -> None:
        compiled = sql(FilterSpec(min_price_band=2, max_price_band=3))
        assert "restaurants.price_band >= 2" in compiled
        assert "restaurants.price_band <= 3" in compiled
        assert compiled.count("restaurants.price_band IS NULL") == 2

    def test_no_party_condition_at_all_when_no_party_size_was_given(self) -> None:
        assert "max_party_size" not in where(FilterSpec(neighborhoods=["mission"]))

    def test_a_declared_refusal_of_large_parties_only_bites_for_a_large_party(self) -> None:
        """Six is the threshold restaurants themselves use, so a table of four is not excluded
        by a venue that merely says it does not take large bookings."""
        large = where(FilterSpec(party_size=8))
        small = where(FilterSpec(party_size=4))
        assert "accepts_large_parties" in large, (
            "a party of eight is excluded by a venue that states it does not take large parties"
        )
        assert "accepts_large_parties" not in small, (
            "a party of four is not: 'no large parties' is not a statement about four people. "
            "SQLAlchemy folds the `true()` branch away and drops the condition entirely, "
            "which is the intended semantics rather than an accident - asserting on the "
            "literal `true` would be asserting on the optimiser"
        )
        # Both still respect an explicit numeric maximum.
        assert "max_party_size >= 8" in large
        assert "max_party_size >= 4" in small

    def test_accepts_large_parties_null_passes(self) -> None:
        assert "restaurants.accepts_large_parties IS NULL" in sql(FilterSpec(party_size=8))


class TestDietIsDeliberatelyNotFilteredInSql:
    """The single most consequential decision in this module.

    Filtering `dietary.level = 'verified'` looks right and is subtly wrong: it silently
    deletes every restaurant that has simply not published an allergen statement. The product
    is then structurally incapable of saying "I cannot confirm this - here is the number and
    the question to ask", because the rows it would say that about are gone from the query.
    """

    @pytest.mark.parametrize("needs", [(ALLERGY,), (PREFERENCE,), (ALLERGY, PREFERENCE)])
    def test_no_join_or_subquery_against_the_dietary_table(
        self, needs: tuple[DietaryNeed, ...]
    ) -> None:
        compiled = sql(FilterSpec(), needs)
        assert "restaurant_dietary" not in compiled
        assert "JOIN" not in compiled

    def test_declaring_an_allergy_does_not_change_the_sql_at_all(self) -> None:
        assert sql(FilterSpec(neighborhoods=["mission"]), (ALLERGY,)) == sql(
            FilterSpec(neighborhoods=["mission"])
        )


class TestHoursAreDeliberatelyNotFilteredInSql:
    def test_no_hours_condition_is_emitted(self) -> None:
        """Hours are evaluated in Python so the deterministic graders can recompute "was this
        open at T" independently of the query that produced the answer. A grader sharing the
        retrieval layer's SQL could not catch a bug in it."""
        assert "hours" not in where(FilterSpec(neighborhoods=["mission"]))


class TestDescribeFiltersIsAnExplanationNotACount:
    def test_an_empty_spec_says_so_rather_than_returning_nothing(self) -> None:
        assert describe_filters(FilterSpec()) == ["no hard filters applied"]

    def test_every_applied_filter_is_named_with_its_values(self) -> None:
        parts = describe_filters(
            FilterSpec(
                neighborhoods=["mission"],
                cuisines=["thai"],
                style_tags=["lively"],
                min_price_band=1,
                max_price_band=2,
                party_size=8,
                exclude_ids=["x"],
            )
        )
        joined = " | ".join(parts)
        assert "mission" in joined
        assert "thai" in joined
        assert "lively" in joined
        assert "price_band in [1, 2]" in joined
        assert "seats 8" in joined
        assert "1 id(s) explicitly excluded" in joined

    def test_the_price_description_states_that_unknown_is_kept(self) -> None:
        text = " ".join(describe_filters(FilterSpec(max_price_band=2)))
        assert "unknown is kept" in text

    def test_an_allergy_is_described_as_explicitly_not_filtered(self) -> None:
        """A reviewer who sees an allergy in the request and no matching WHERE clause must
        find the reason stated here, not have to infer that it was forgotten."""
        text = " ".join(describe_filters(FilterSpec(), (ALLERGY,)))
        assert "gluten_free" in text
        assert "NOT filtered in SQL" in text
        assert "evidence ladder" in text

    def test_a_preference_is_described_differently_from_an_allergy(self) -> None:
        allergy_text = " ".join(describe_filters(FilterSpec(), (ALLERGY,)))
        preference_text = " ".join(describe_filters(FilterSpec(), (PREFERENCE,)))
        assert allergy_text != preference_text
        assert "preference vegan" in preference_text


class TestCountQuery:
    def test_it_counts_over_the_same_filters(self) -> None:
        compiled = str(
            count_query(FilterSpec(neighborhoods=["mission"])).compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "count(*)" in compiled
        assert "'mission'" in compiled
