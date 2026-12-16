"""The planner's deterministic half.

`plan_node` itself needs a router, a recorder and a session; the functions tested here are the
parts that decide what gets searched, and they are pure. They are worth testing separately
because a wrong answer from them is silent: the search still succeeds, it just searches
somewhere other than where the diner asked.
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from dinewise.agents.planner import (
    _repair,
    _requested_slugs,
    coverage_table,
    deterministic_plan,
    plan_node,
    spec_from_plan,
)
from dinewise.agents.state import NodeName, RetrievalPlan, validate_against_request
from dinewise.neighborhoods import load_neighborhood_config
from dinewise.schemas import (
    ANYWHERE,
    DietaryNeed,
    DietKind,
    DiningStyle,
    PlanRequest,
    Severity,
)
from tests.unit.agent_harness import ScriptedModel, deps, events_of, initial_state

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


class TestTheRequestedCuisineIsAFloor:
    """Regression for the defect the first full eval run exposed.

    Asked for Mexican in the Mission, the planner model returned `cuisines: []`. The spec took
    the model's empty list, the search widened to every restaurant in the Mission, and the run
    escalated to the live web over a candidate the diner's own cuisine filter would have
    excluded - without telling them their cuisine had been dropped. A-01 and A-04 both failed
    on it. These tests pin the direction: a cuisine may be added, never removed.
    """

    def _plan(self, **kw: object) -> RetrievalPlan:
        base: dict[str, object] = {"neighborhoods": ("mission",), "reasoning": "t"}
        base.update(kw)
        return RetrievalPlan.model_validate(base)

    def test_dropping_the_only_requested_cuisine_is_a_correction(self) -> None:
        corrections = validate_against_request(
            self._plan(cuisines=()),
            _request(neighborhoods=("mission",), cuisines=("mexican",)),
            normalised_cuisines=("mexican",),
        )
        assert any("dropped requested cuisine" in c for c in corrections)
        assert any("mexican" in c for c in corrections)

    def test_dropping_one_of_several_is_also_a_correction(self) -> None:
        """A partial drop halves what the diner asked for and used to pass unnoticed."""
        corrections = validate_against_request(
            self._plan(cuisines=("japanese",)),
            _request(cuisines=("japanese", "korean", "vietnamese")),
            normalised_cuisines=("japanese", "korean", "vietnamese"),
        )
        assert any("korean" in c and "vietnamese" in c for c in corrections)

    def test_keeping_every_requested_cuisine_is_not_a_correction(self) -> None:
        assert (
            validate_against_request(
                self._plan(cuisines=("japanese", "korean")),
                _request(cuisines=("japanese", "korean")),
                normalised_cuisines=("japanese", "korean"),
            )
            == []
        )

    def test_adding_a_cuisine_on_top_is_allowed(self) -> None:
        """Broadening is the one thing the model is genuinely useful for here."""
        assert (
            validate_against_request(
                self._plan(cuisines=("mexican", "latin_american")),
                _request(cuisines=("mexican",)),
                normalised_cuisines=("mexican",),
            )
            == []
        )

    def test_a_diner_who_named_none_leaves_the_model_free(self) -> None:
        """The model proposing `mexican` from "we want tacos" is the reason it is called."""
        assert (
            validate_against_request(
                self._plan(cuisines=("mexican",)),
                _request(cuisines=()),
                normalised_cuisines=(),
            )
            == []
        )

    def test_the_check_is_case_insensitive(self) -> None:
        assert (
            validate_against_request(
                self._plan(cuisines=("Mexican",)),
                _request(cuisines=("mexican",)),
                normalised_cuisines=("mexican",),
            )
            == []
        )

    def test_repair_restores_the_dropped_cuisine_and_keeps_the_models_addition(
        self, config
    ) -> None:  # type: ignore[no-untyped-def]
        """End to end through `_repair`: the floor is restored, the addition survives, and the
        reasoning carries the correction so the trace says it happened."""
        request = _request(neighborhoods=("mission",), cuisines=("mexican",))
        fallback = deterministic_plan(request, config)
        state = SimpleNamespace(request=request)
        repaired = _repair(
            self._plan(cuisines=("peruvian",), reasoning="widened for variety"),
            state,  # type: ignore[arg-type]
            fallback,
        )
        assert set(repaired.cuisines) == {"mexican", "peruvian"}
        assert repaired.cuisines[0] == "mexican"
        assert "dropped requested cuisine" in repaired.reasoning

    def test_repair_does_not_duplicate_a_cuisine_the_model_kept(self, config) -> None:  # type: ignore[no-untyped-def]
        """`_repair` also runs for a neighborhood correction, so the cuisine union has to be
        idempotent for a plan whose cuisines were never wrong."""
        request = _request(neighborhoods=("mission",), cuisines=("mexican",))
        fallback = deterministic_plan(request, config)
        state = SimpleNamespace(request=request)
        repaired = _repair(
            self._plan(neighborhoods=("mission", "chinatown"), cuisines=("mexican",)),
            state,  # type: ignore[arg-type]
            fallback,
        )
        assert repaired.cuisines == ("mexican",)
        assert repaired.neighborhoods == ("mission",)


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


class TestPlanNodeSurvivesADeadModelLadder:
    """`plan_node` had no test at all, which is how this shipped.

    The node carries the most load-bearing fallback in the system - a deterministic plan built
    from the questionnaire before the model is called at all - and nothing exercised it, so
    "the planner degrades gracefully" was a claim resting on a reading of the code.

    These tests were written while chasing a production 500 that turned out to have a
    different cause entirely (a stale `RoutingConfig`, not a dead ladder). The first version
    of them asserted a bug that did not exist: `llm/structured.py` already translates
    `AllModelsFailed` into `StructuredOutputError` at every call site, so the narrow `except`
    here was never the hole it looked like. A mutant that reverted the "fix" survived the
    whole suite, which is what said so. The tests are kept because the paths genuinely had no
    coverage; the story they used to tell has been deleted.
    """

    @pytest.fixture(autouse=True)
    def _no_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def _counts(_deps: object) -> dict[str, int]:
            return {"mission": 40, "chinatown": 25, "bayview": 6}

        monkeypatch.setattr("dinewise.agents.planner._kb_counts", _counts)

    async def test_a_dead_ladder_falls_back_instead_of_failing_the_run(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        request = _request(neighborhoods=("mission",), cuisines=("mexican",))
        d = deps(tmp_path, ScriptedModel(RuntimeError("every rung is refusing")))
        state = await plan_node(initial_state(request), d)

        assert state.plan is not None, "the run must continue on the deterministic plan"
        assert state.search_spec is not None
        assert state.search_spec.neighborhoods == ("mission",)
        assert state.search_spec.cuisines == ("mexican",), (
            "the questionnaire answers are still the search, with or without a model"
        )

    async def test_the_fallback_is_reported_rather_than_hidden(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A shortlist built without the model's reading of the free text is a worse
        shortlist, and the brief asks what happens when a model is down. Silently degrading
        would answer that question wrongly."""
        d = deps(tmp_path, ScriptedModel(RuntimeError("every rung is refusing")))
        state = await plan_node(initial_state(_request()), d)

        assert state.degradations, "losing the planner must be visible to the user"
        assert any(deg.stage == NodeName.PLANNER.value for deg in state.degradations)
        assert events_of(d.recorder, "degradation"), "and visible in the trace"

    async def test_a_schema_failure_still_falls_back_the_same_way(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The case that already worked. Widening the catch must not narrow this one - both
        failures mean the same thing to this node and take the same path."""
        d = deps(tmp_path, ScriptedModel("not json", "still not json", "and again"))
        state = await plan_node(initial_state(_request()), d)

        assert state.plan is not None
        assert state.degradations

    async def test_a_working_model_is_not_treated_as_a_failure(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The control. A test that only proves the failure paths work would pass just as
        happily if the node had stopped calling the model at all."""
        plan = {
            "neighborhoods": ["mission"],
            "cuisines": ["mexican"],
            "style_tags": ["lively"],
            "suspected_gaps": [],
            "reasoning": "the diner named the neighborhood and the cuisine",
        }
        d = deps(tmp_path, ScriptedModel(json.dumps(plan)))
        state = await plan_node(
            initial_state(_request(neighborhoods=("mission",), cuisines=("mexican",))), d
        )

        assert state.degradations == (), "a model that answered is not a degradation"
        assert state.plan is not None and state.plan.reasoning.startswith("the diner named")
