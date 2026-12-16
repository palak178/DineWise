"""The planner's deterministic half.

`plan_node` itself needs a router, a recorder and a session; the functions tested here are the
parts that decide what gets searched, and they are pure. They are worth testing separately
because a wrong answer from them is silent: the search still succeeds, it just searches
somewhere other than where the diner asked.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.agents.planner import (
    _requested_slugs,
    coverage_table,
    deterministic_plan,
    spec_from_plan,
)
from dinewise.agents.state import RetrievalPlan
from dinewise.neighborhoods import load_neighborhood_config
from dinewise.schemas import (
    ANYWHERE,
    DietaryNeed,
    DietKind,
    DiningStyle,
    PlanRequest,
    Severity,
)

WHEN = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)


@pytest.fixture
def config():  # type: ignore[no-untyped-def]
    return load_neighborhood_config()


def _request(**kw: object) -> PlanRequest:
    base: dict[str, object] = {"party_size": 4, "when": WHEN}
    base.update(kw)
    return PlanRequest.model_validate(base)


class TestRequestedSlugs:
    """Regression suite for a silent scope bug.

    The UI built its multiselect from `name` and sent the label; `_requested_slugs` kept only
    entries matching a *slug*, so every one was dropped - and the `or config.slugs` fallback
    then widened the search to all five neighborhoods. A request for Hayes Valley was answered
    with the whole knowledge base and nothing in the trace said so.
    """

    def test_a_slug_is_accepted(self, config) -> None:  # type: ignore[no-untyped-def]
        assert _requested_slugs(_request(neighborhoods=("bayview",)), config) == (("bayview",), ())

    def test_a_display_name_is_accepted_too(self, config) -> None:  # type: ignore[no-untyped-def]
        """The exact strings the UI was sending."""
        assert _requested_slugs(_request(neighborhoods=("Hayes Valley",)), config) == (
            ("hayes-valley",),
            (),
        )
        assert _requested_slugs(_request(neighborhoods=("Bayview-Hunters Point",)), config) == (
            ("bayview",),
            (),
        )

    def test_case_and_surrounding_space_do_not_matter(self, config) -> None:  # type: ignore[no-untyped-def]
        assert _requested_slugs(_request(neighborhoods=("  MISSION  ",)), config) == (
            ("mission",),
            (),
        )

    def test_the_sentinel_expands_to_every_covered_neighborhood(self, config) -> None:  # type: ignore[no-untyped-def]
        slugs, unrecognised = _requested_slugs(_request(neighborhoods=(ANYWHERE,)), config)
        assert slugs == config.slugs
        assert unrecognised == ()

    def test_an_uncovered_neighborhood_is_reported_not_swallowed(self, config) -> None:  # type: ignore[no-untyped-def]
        """The heart of it. The caller must be able to tell the diner we do not cover it; the
        old signature made that impossible, which is why the widening went unnoticed."""
        slugs, unrecognised = _requested_slugs(
            _request(neighborhoods=("Outer Sunset",)),
            config,
        )
        assert unrecognised == ("Outer Sunset",)
        assert slugs == config.slugs, "widening is still the behaviour - but now it is reportable"

    def test_a_mix_keeps_the_known_and_reports_the_rest(self, config) -> None:  # type: ignore[no-untyped-def]
        """It must NOT widen to the whole city just because one entry was unknown: the diner
        named somewhere real, and that is where to look."""
        slugs, unrecognised = _requested_slugs(
            _request(neighborhoods=("Mission", "Outer Sunset")),
            config,
        )
        assert slugs == ("mission",)
        assert unrecognised == ("Outer Sunset",)

    def test_duplicates_collapse(self, config) -> None:  # type: ignore[no-untyped-def]
        """A slug and its own display name are the same place."""
        slugs, _ = _requested_slugs(
            _request(neighborhoods=("bayview", "Bayview-Hunters Point")),
            config,
        )
        assert slugs == ("bayview",)

    def test_order_follows_the_request(self, config) -> None:  # type: ignore[no-untyped-def]
        slugs, _ = _requested_slugs(
            _request(neighborhoods=("Chinatown", "Mission")),
            config,
        )
        assert slugs == ("chinatown", "mission")


class TestDeterministicPlan:
    def test_it_searches_where_the_diner_asked(self, config) -> None:  # type: ignore[no-untyped-def]
        plan = deterministic_plan(_request(neighborhoods=("Hayes Valley",)), config)
        assert plan.neighborhoods == ("hayes-valley",)

    def test_a_style_outside_the_vocabulary_is_dropped_rather_than_guessed(self, config) -> None:  # type: ignore[no-untyped-def]
        """An empty field widens the search; a wrong one narrows it to nothing."""
        plan = deterministic_plan(
            _request(neighborhoods=("mission",), styles=(DiningStyle.CASUAL,)), config
        )
        assert set(plan.style_tags) <= set(config.style_vocabulary)

    def test_cuisine_aliases_are_normalised(self, config) -> None:  # type: ignore[no-untyped-def]
        plan = deterministic_plan(_request(neighborhoods=("mission",), cuisines=("Pho",)), config)
        assert plan.cuisines == ("vietnamese",)

    def test_it_never_invents_a_free_text_query_or_an_occasion(self, config) -> None:  # type: ignore[no-untyped-def]
        """Both require interpretation, which is the model's job. Guessing them here would
        make the fallback plan differ from the form it is supposed to reflect."""
        plan = deterministic_plan(
            _request(neighborhoods=("mission",), style_notes="my brother's send-off"), config
        )
        assert plan.free_text is None
        assert plan.occasion is None


class TestSpecFromPlan:
    def test_the_requirements_win_over_the_models_advice(self) -> None:
        """The join point. A model that omitted the allergy from its plan must not be able to
        drop it from the search, so needs and budget come from the request."""
        request = _request(
            neighborhoods=("mission",),
            budget_min=1,
            budget_max=2,
            dietary_needs=(DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),),
        )
        plan = RetrievalPlan(neighborhoods=("mission",), reasoning="t")
        spec = spec_from_plan(plan, request)
        assert spec.needs == request.dietary_needs
        assert (spec.min_price_band, spec.max_price_band) == (1, 2)
        assert spec.party_size == request.party_size
        assert spec.when == request.when


def test_the_coverage_table_names_every_neighborhood(config) -> None:  # type: ignore[no-untyped-def]
    """The planner is shown this so it does not plan Bayview's six rows like the Mission's
    forty. A neighborhood missing from it is one the planner cannot reason about."""
    table = coverage_table({"mission": 40, "bayview": 6}, config)
    for slug in config.slugs:
        assert slug in table
    assert "40" in table and "6" in table


def test_an_uncounted_neighborhood_reads_as_zero_not_as_absent(config) -> None:  # type: ignore[no-untyped-def]
    """Honest about an empty neighborhood rather than quietly omitting it."""
    table = coverage_table({}, config)
    assert table.count("0 restaurants") == len(config.slugs)
