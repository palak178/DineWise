"""The three baselines: that they are comparable, and that they fail the way they should.

A baseline suite has an unusual job. Most tests prove code does the right thing; several of
these prove a baseline does the *wrong* thing, because a baseline whose failure mode has been
quietly patched out reports zero violations and is read as evidence that the design it exists
to justify was unnecessary. `TestB2ReturnsConstraintViolations` is the clearest case: it asserts
that a restaurant too small, too expensive and in the wrong neighborhood reaches the picks.

Four properties are load-bearing here and each has a test that fails loudly if it stops holding:

1. **One interface.** All four systems satisfy `PlannerSystem`, so the harness has no reason to
   branch on which one it is running. A branch there turns "B0 scored lower" into a statement
   about two harnesses.
2. **B0 reports its truncation.** A B0 that silently dropped most of the knowledge base is
   answering a much easier question and would flatter the agent graph for the wrong reason.
3. **Cost lands in the recorder.** Comparing cost per request across four systems requires all
   four to account through `trace/recorder.py` rather than through anything of their own.
4. **No baseline can claim a verified allergy.** The structural reason is that none of them
   resolves any evidence, and the evidence ladder decides what zero evidence entitles a system
   to say. This is checked rather than assumed, because it is the one mistake that would make a
   baseline *look* safe while being measured as such.

Only the outside is faked - models, the database - and the recorder, the router, the evidence
ladder and the writer all run for real, as in the node suites.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
from typing import Any

import pytest

from dinewise.agents.run import execute_plan
from dinewise.db.models import RestaurantRow
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import Gap, GapKind, GapReport, RetrievalResult
from dinewise.schemas import (
    ConstraintStatus,
    DateOverride,
    DayHours,
    HoursRecord,
    ModelCallEvent,
    PriceBand,
    TimeRange,
    Weekday,
    WeeklyHours,
)
from evals.baselines import (
    SYSTEMS,
    B0SinglePrompt,
    B1KnowledgeBaseOnly,
    B2VectorOnly,
    ContextBudgetReport,
    PlannerSystem,
    ReferencePipeline,
)
from evals.baselines.b0_single_prompt import OMITTED_FIELDS, fit_rows, render_row
from evals.baselines.protocol import SystemRun
from tests.unit.agent_harness import (
    CHRISTMAS,
    FakeResponse,
    ScriptedModel,
    canonical_request,
    decisions,
    deps,
    events_of,
    row,
)

# ---------------------------------------------------------------------------------------
# Fakes that the shared harness does not carry
# ---------------------------------------------------------------------------------------


class _Result:
    """One `session.execute` result, answering both access shapes.

    SQLAlchemy returns rows through `.all()` and ORM objects through `.scalars().all()`, and a
    single baseline run uses both. One class serving both keeps the script below a flat list of
    payloads instead of a list of payloads paired with the accessor the caller happens to use.
    """

    def __init__(self, payload: list[Any]) -> None:
        self._payload = payload

    def all(self) -> list[Any]:
        return self._payload

    def scalars(self) -> _Result:
        return self

    def __iter__(self) -> Any:
        return iter(self._payload)


class ScriptedSession:
    """Answers `execute` from a script, one payload per call, recording the statements.

    Deliberately the same shape as `agent_harness.ScriptedModel`: the interesting database
    behaviour in a baseline is a *sequence* - the planner's coverage counts, then the kNN
    ranking, then the row load - and a statement-keyed fake cannot express the ordering that
    `load_rows` being called twice depends on.
    """

    def __init__(self, *payloads: list[Any]) -> None:
        self.payloads = list(payloads)
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *_a: Any, **_kw: Any) -> _Result:
        self.statements.append(statement)
        if not self.payloads:
            raise AssertionError(
                f"session.execute was called {len(self.statements)} time(s) but the script has "
                "run out; the system queried more than the test expected"
            )
        return _Result(self.payloads.pop(0))


def plan_reply(**overrides: Any) -> str:
    """A planner turn. Bayview by default, matching `canonical_request`."""
    base: dict[str, Any] = {"neighborhoods": ["bayview"], "reasoning": "test"}
    base.update(overrides)
    return json.dumps(base)


def written_reply(*picks: str, summary: str = "A plain summary.") -> str:
    """A writer turn naming `picks`, with no citation markers and no contact details."""
    return json.dumps(
        {
            "summary": summary,
            "picks": [{"restaurant_id": rid, "why": "It suits the group."} for rid in picks],
        }
    )


def priced(response: FakeResponse, cost_usd: float) -> FakeResponse:
    """Attach the cost litellm reports on a real response.

    `router._cost` reads `_hidden_params["response_cost"]` before falling back to
    `litellm.completion_cost`. Setting it here is what lets a unit test assert that a dollar
    figure travelled from the provider's response into `CostSummary` - asserting on a cost of
    zero would pass just as well if the whole accounting path were missing.
    """
    response._hidden_params = {"response_cost": cost_usd}
    return response


def kb_rows() -> list[RestaurantRow]:
    """A small knowledge base: two Bayview rows that fit the request, one that does not."""
    return [
        row("osm:node:1", name="Bayview Taqueria", neighborhood="bayview", price_band=2),
        row("osm:node:2", name="Bayview Noodles", neighborhood="bayview", price_band=1),
        row(
            "osm:node:9",
            name="Mission Tasting Room",
            neighborhood="mission",
            price_band=4,
            max_party_size=2,
        ),
    ]


def assert_cost_recorded(run: SystemRun, *, expected_usd: float) -> None:
    """Every model call reached the recorder, with its tokens and its dollars."""
    calls = [e for e in run.recorder.events if isinstance(e, ModelCallEvent)]
    assert calls, "no model call reached the trace recorder"
    assert all(e.tokens_in > 0 for e in calls), "a model call recorded no prompt tokens"

    totals = run.response().cost
    assert totals.total_usd == pytest.approx(expected_usd)
    assert totals.total_tokens_in == sum(e.tokens_in for e in calls)
    assert totals.total_tokens_out == sum(e.tokens_out for e in calls)


# ---------------------------------------------------------------------------------------
# The shared interface
# ---------------------------------------------------------------------------------------


class TestTheSharedInterface:
    """One interface, so the harness never has to know which system it is running."""

    @pytest.mark.parametrize("system_id", sorted(SYSTEMS))
    def test_every_system_satisfies_the_protocol(self, system_id: str) -> None:
        assert isinstance(SYSTEMS[system_id], PlannerSystem)

    def test_the_registry_key_is_the_systems_own_id(self) -> None:
        """A registry keyed by hand drifts from the object it points at, and the key is what
        ends up in the results table."""
        assert all(key == system.system_id for key, system in SYSTEMS.items())

    def test_the_four_pre_registered_systems_are_present(self) -> None:
        assert sorted(SYSTEMS) == ["b0", "b1", "b2", "reference"]

    @pytest.mark.parametrize("system_id", sorted(SYSTEMS))
    def test_run_mirrors_the_orchestrators_entry_point(self, system_id: str) -> None:
        """`run()` is `execute_plan` with the reference-only knobs removed.

        A harness written against `execute_plan` has to be able to call any of these without
        adapting, so the shared parameters must agree in name, kind *and* default. `enable_web`
        and `use_graph` are deliberately absent: they are configuration of the reference
        pipeline, and a baseline that accepted `enable_web=True` would be offering to stop
        being a baseline.
        """
        reference = inspect.signature(execute_plan).parameters
        actual = inspect.signature(SYSTEMS[system_id].run).parameters
        assert list(actual) == ["request", "session", "run_id", "now"]
        for name, param in actual.items():
            assert param.kind is reference[name].kind, name
            assert param.default == reference[name].default, name

    def test_the_reference_declares_every_capability_and_each_baseline_declares_fewer(
        self,
    ) -> None:
        """An ablation that ablates nothing is not a baseline. This catches a capability flag
        copied from the reference into a baseline by accident, which would silently make the
        results table claim the baseline had something switched off that it did not."""
        assert ReferencePipeline().capabilities.missing == ()
        for system_id in ("b0", "b1", "b2"):
            assert SYSTEMS[system_id].capabilities.missing, system_id

    @pytest.mark.parametrize(
        "system",
        [B0SinglePrompt(), B1KnowledgeBaseOnly(), B2VectorOnly()],
        ids=lambda s: s.system_id,
    )
    async def test_a_baseline_handed_live_web_tools_refuses_to_run(
        self, system: PlannerSystem, tmp_path: Any
    ) -> None:
        """Not a degradation. A baseline that reached the web is a different system wearing the
        label, and every lift attributed to live escalation would be wrong by an unknown
        amount with nothing in the output to say so."""
        with pytest.raises(ValueError, match="live web tools"):
            await system.run_with_deps(
                canonical_request(),
                deps(tmp_path, ScriptedModel(), searcher=object(), fetcher=object()),
            )


# ---------------------------------------------------------------------------------------
# B0
# ---------------------------------------------------------------------------------------


class TestB0ReportsWhatItCouldNotFit:
    """B0's claim is 'the knowledge base was in the context window'. The report is the evidence."""

    def test_the_report_must_account_for_every_row_it_dropped(self) -> None:
        """The invariant that makes the report trustworthy. A bare count would let a counting
        bug through; an id list has to be produced by the code that did the dropping."""
        with pytest.raises(ValueError, match="must name every row it dropped"):
            ContextBudgetReport(
                rows_available=10,
                rows_included=3,
                dropped_ids=("osm:node:1",),
                char_budget=100,
                chars_included=90,
                token_budget=25,
                estimated_tokens=22,
            )

    def test_a_generous_budget_includes_every_row(self) -> None:
        included, rendered, report = fit_rows(kb_rows(), char_budget=100_000, token_budget=48_000)
        assert len(included) == 3
        assert len(rendered) == 3
        assert report.rows_dropped == 0
        assert report.dropped_ids == ()
        assert report.row_coverage == 1.0
        assert "all 3 knowledge-base row(s) fitted" in report.because()

    def test_a_tight_budget_names_every_row_it_dropped(self) -> None:
        rows = kb_rows()
        one_row = len(render_row(rows[0])) + 1
        included, _rendered, report = fit_rows(rows, char_budget=one_row, token_budget=400)
        assert [r.id for r in included] == ["osm:node:1"]
        assert report.dropped_ids == ("osm:node:2", "osm:node:9")
        assert report.row_coverage == pytest.approx(1 / 3)
        assert "2 row(s) were dropped entirely" in report.because()

    def test_the_fill_stops_rather_than_skipping_an_oversized_row(self) -> None:
        """A greedy fill that stepped over a large row to squeeze in smaller ones would bias
        the included set toward thin records - restaurants with no hours and no dietary
        evidence are the cheapest to render and the least useful to recommend from. That is an
        invisible selection effect, so the fill is a prefix of a stated ordering."""
        rows = kb_rows()
        rows[1].menu_text = None
        rows[1].name = "A" * 400  # makes row 2 far larger than rows 1 and 3
        budget = len(render_row(rows[0])) + len(render_row(rows[2])) + 2
        included, _rendered, report = fit_rows(rows, char_budget=budget, token_budget=400)
        assert [r.id for r in included] == ["osm:node:1"], (
            "the third row fits the remaining budget; including it would have made the "
            "included set a filtered sample rather than a prefix"
        )
        assert report.dropped_ids == ("osm:node:2", "osm:node:9")

    def test_the_report_reaches_the_trace_and_the_user(self, tmp_path: Any) -> None:
        report = ContextBudgetReport(
            rows_available=4,
            rows_included=1,
            dropped_ids=("b", "c", "d"),
            char_budget=10,
            chars_included=9,
            token_budget=3,
            estimated_tokens=2,
            omitted_fields=("menu_text",),
        )
        assert "25% of the knowledge base" in report.because()
        assert "every row omits menu_text" in report.because()


class TestTheRowsItShowsTheModel:
    """`render_row` is the whole of B0's input. If it is wrong, B0 measures the renderer."""

    def test_an_absent_value_is_stated_as_unknown_rather_than_omitted(self) -> None:
        """The opposite of the writer brief's rule, deliberately. The writer must not be able
        to quote a placeholder; B0 must be able to tell "we do not know" apart from "it was not
        mentioned", because distinguishing those is one of the things being measured."""
        text = render_row(row("osm:node:1", neighborhood="bayview"))
        assert "hours: unknown" in text
        assert "price: unknown" in text
        assert "hours_checked: never" in text
        assert "dietary_evidence: none recorded" in text

    def test_real_hours_render_as_one_line_keeping_closed_distinct_from_unknown(self) -> None:
        record = HoursRecord(
            weekly=WeeklyHours(
                days={
                    Weekday.MONDAY: DayHours(ranges=(TimeRange(open_min=660, close_min=1320),)),
                    Weekday.TUESDAY: DayHours(),
                }
            ),
            overrides=(
                DateOverride(date=dt.date(2026, 12, 25), hours=DayHours(), reason="Christmas Day"),
            ),
        )
        text = render_row(
            row("osm:node:1", hours=record.model_dump(mode="json")),
        )
        assert "hours: Mon 11:00-22:00, Tue closed" in text
        assert "overrides: 2026-12-25 closed (Christmas Day)" in text

    def test_the_largest_column_is_named_as_omitted_rather_than_quietly_left_out(self) -> None:
        """`menu_text` is the single biggest column and the one most relevant to a dietary
        question. Including it would cut the row count by roughly an order of magnitude, so it
        is dropped - and dropping a column from every row is truncation that the report has to
        state, separately from dropping rows entirely."""
        text = render_row(row("osm:node:1", menu_text="A" * 5000))
        assert "A" * 50 not in text
        assert "menu_text" in OMITTED_FIELDS


class TestB0IsOneModelCall:
    """'One model call' is a property of this baseline, not a description of it."""

    async def test_exactly_one_model_call_is_made(self, tmp_path: Any) -> None:
        model = ScriptedModel(written_reply("osm:node:1", "osm:node:2"))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert len(model.calls) == 1
        assert [p.restaurant_id for p in run.state.picks] == ["osm:node:1", "osm:node:2"]

    async def test_the_models_prose_reaches_the_pick_but_nothing_else_does(
        self, tmp_path: Any
    ) -> None:
        """Every field of a `Pick` except `why` comes from the database row. That is what makes
        a fabricated phone number structurally impossible rather than merely checked for, and
        it has to hold for a baseline too - otherwise B0's fabrication rate would be measuring
        this assembly code rather than the model."""
        model = ScriptedModel(
            written_reply("osm:node:1", summary="Two Bayview options.").replace(
                "It suits the group.", "Roomy enough for eight."
            )
        )
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        pick = run.state.picks[0]
        assert pick.why == "Roomy enough for eight."
        assert run.state.summary == "Two Bayview options."
        assert pick.phone == "+14155550123"
        assert pick.name == "Bayview Taqueria"

    async def test_a_pick_the_model_skipped_keeps_the_deterministic_prose(
        self, tmp_path: Any
    ) -> None:
        """A silently empty `why` would read as "no reason given" rather than "the model did
        not write about this one"."""
        model = ScriptedModel(json.dumps({"summary": "One option.", "picks": []}))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert run.state.picks == ()
        assert run.state.summary == "One option."

    async def test_the_pick_past_max_picks_is_marked_as_the_fallback(self, tmp_path: Any) -> None:
        """Same shape as the real verifier, which keeps `max_picks` plus one. Without it the
        two systems would not be comparable pick-for-pick."""
        rows = [row(f"osm:node:{n}", neighborhood="bayview", price_band=2) for n in range(1, 6)]
        model = ScriptedModel(written_reply(*(r.id for r in rows)))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(max_picks=2),
            deps(tmp_path, model, session=ScriptedSession(rows), now=CHRISTMAS),
        )
        assert [p.is_fallback for p in run.state.picks] == [False, False, True]

    async def test_a_malformed_reply_degrades_instead_of_repairing(self, tmp_path: Any) -> None:
        """`complete_structured`'s repair loop is a real capability and the reference pipeline
        uses it. Letting B0 have it would quietly make this a two-call baseline whenever the
        first reply was malformed - and a 40,000-token prompt with no scaffolding is exactly
        the setting that produces malformed replies."""
        model = ScriptedModel("not json at all")
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert len(model.calls) == 1
        assert run.state.written is None
        assert any(
            "did not return a usable answer" in d.what_failed
            for d in events_of(run.recorder, "degradation")
        )

    async def test_the_whole_knowledge_base_reaches_the_prompt(self, tmp_path: Any) -> None:
        model = ScriptedModel(written_reply("osm:node:1"))
        await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        prompt = "\n".join(model.prompts)
        assert all(rid in prompt for rid in ("osm:node:1", "osm:node:2", "osm:node:9"))

    async def test_truncation_reaches_the_user_as_a_degradation(self, tmp_path: Any) -> None:
        """A reviewer reading the answer must be able to see that most of the knowledge base
        never reached it. The report in the trace is not enough on its own: conventions §10
        says an unavailable capability appears in `degradations`, and the number a reviewer
        needs - what fraction was actually considered - belongs in the consequence."""
        # A budget below `RESERVED_TOKENS`, so the character budget floors at zero: the extreme
        # case, where B0's central claim is false for every row and must say so.
        run = await B0SinglePrompt(token_budget=100).run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(written_reply()),
                session=ScriptedSession(kb_rows()),
                now=CHRISTMAS,
            ),
        )
        assert run.context_budget is not None
        assert run.context_budget.rows_included == 0
        assert run.context_budget.dropped_ids == ("osm:node:1", "osm:node:2", "osm:node:9")

        truncation = [d for d in run.state.degradations if "did not fit" in d.what_failed]
        assert len(truncation) == 1
        assert "0% of what we know" in truncation[0].consequence
        assert run.response().status.value == "degraded"

    async def test_the_budget_decision_is_in_the_trace_with_its_real_reason(
        self, tmp_path: Any
    ) -> None:
        run = await B0SinglePrompt(token_budget=100).run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(written_reply()),
                session=ScriptedSession(kb_rows()),
                now=CHRISTMAS,
            ),
        )
        chosen = decisions(run.recorder)["knowledge base in context"]
        assert chosen == "0 of 3 row(s)"
        because = next(
            e.because
            for e in events_of(run.recorder, "decision")
            if e.decision == "knowledge base in context"
        )
        assert "3 row(s) were dropped entirely" in because
        assert "menu_text" in because


class TestB0DoesNotSurfaceAFabricatedRestaurant:
    async def test_an_unknown_id_is_recorded_rather_than_silently_dropped(
        self, tmp_path: Any
    ) -> None:
        """An id that is not in the rows the model was shown is a fabricated entity (MH-7), and
        the count of them is a result. A bare `continue` would hide the failure this baseline
        is most likely to exhibit."""
        model = ScriptedModel(written_reply("osm:node:1", "osm:node:404"))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert run.state.bundle is not None
        assert run.state.bundle.dropped == (
            (
                "osm:node:404",
                "not present in the knowledge base rows the model was given; discarded as a "
                "fabricated entity",
            ),
        )
        assert [p.restaurant_id for p in run.state.picks] == ["osm:node:1"]
        assert decisions(run.recorder)["pick discarded"] == "osm:node:404"

    async def test_the_same_restaurant_named_twice_is_recorded_with_its_own_reason(
        self, tmp_path: Any
    ) -> None:
        """A duplicate is a different defect from an invented id. `PlanState` would reject the
        duplicate rank anyway, so without this the failure would surface three layers down as a
        ranking error and be counted as the wrong thing."""
        model = ScriptedModel(written_reply("osm:node:1", "osm:node:1"))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert run.state.bundle is not None
        assert run.state.bundle.dropped == (
            ("osm:node:1", "named more than once by the model; kept only once"),
        )
        assert [p.restaurant_id for p in run.state.picks] == ["osm:node:1"]


# ---------------------------------------------------------------------------------------
# B1
# ---------------------------------------------------------------------------------------


def patch_search(monkeypatch: pytest.MonkeyPatch, result: RetrievalResult) -> None:
    """Patch retrieval at the name the retriever node resolved, as `test_agent_retriever` does."""

    async def _search(_session: Any, _spec: Any, *, now: Any = None) -> RetrievalResult:
        return result

    monkeypatch.setattr("dinewise.agents.retriever.search", _search)


class TestB1IsTheRealPipelineWithTheWebOff:
    """`EVAL_PLAN.md` §5 commits to B1 being a configuration flag, not a reimplementation."""

    async def test_it_runs_the_production_nodes(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_search(
            monkeypatch,
            RetrievalResult(
                candidates=(FusedCandidate(restaurant_id="osm:node:1", fused_rank=1),),
                gap_report=GapReport(
                    gaps=(
                        Gap(
                            kind=GapKind.ALLERGY_UNVERIFIED,
                            detail="no first-party gluten-free statement",
                            restaurant_ids=("osm:node:1",),
                        ),
                    ),
                    candidates_considered=1,
                ),
                filtered_count=1,
            ),
        )
        rows = [kb_rows()[0]]
        model = ScriptedModel(
            plan_reply(), written_reply("osm:node:1"), written_reply("osm:node:1")
        )
        run = await B1KnowledgeBaseOnly().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                model,
                session=ScriptedSession([("bayview", 1)], rows, rows),
                now=CHRISTMAS,
            ),
        )
        nodes = {e.node for e in run.recorder.events}
        assert {"planner", "retriever", "researcher", "verifier", "writer"} <= nodes
        assert run.state.bundle is not None

    async def test_the_researcher_is_reached_and_degrades_rather_than_being_skipped(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The whole mechanism under ablation. `research_node` already has an honest degraded
        path for 'no tools', which is why B1 needs no code of its own - but if the node were
        ever skipped instead, B1 would stop recording that live verification was unavailable
        and its answers would read as fully checked."""
        patch_search(
            monkeypatch,
            RetrievalResult(
                candidates=(FusedCandidate(restaurant_id="osm:node:1", fused_rank=1),),
                gap_report=GapReport(
                    gaps=(Gap(kind=GapKind.THIN_COVERAGE, detail="bayview is thin"),),
                    candidates_considered=1,
                ),
                filtered_count=1,
            ),
        )
        rows = [kb_rows()[0]]
        run = await B1KnowledgeBaseOnly().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(
                    plan_reply(), written_reply("osm:node:1"), written_reply("osm:node:1")
                ),
                session=ScriptedSession([("bayview", 1)], rows, rows),
                now=CHRISTMAS,
            ),
        )
        assert any(
            "live web search and fetch unavailable" in d.what_failed for d in run.state.degradations
        )
        assert not [e for e in events_of(run.recorder, "tool_call") if e.tool == "web_search"]

    async def test_it_says_plainly_that_no_fact_can_carry_a_live_citation(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An answer with no citations and no explanation reads as 'nothing here needed
        citing'. For a question about Christmas Day opening hours that is false."""
        patch_search(monkeypatch, RetrievalResult(gap_report=GapReport()))
        run = await B1KnowledgeBaseOnly().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(plan_reply()),
                session=ScriptedSession([("bayview", 0)]),
                now=CHRISTMAS,
            ),
        )
        consequences = " ".join(d.consequence for d in run.state.degradations)
        assert "fetched today" in consequences
        assert run.response().citations == ()


# ---------------------------------------------------------------------------------------
# B2
# ---------------------------------------------------------------------------------------


def patch_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep FastEmbed out of a unit test. What is embedded is irrelevant here - the fake
    session decides the ranking - and loading a 130MB model would make the suite need a
    download."""
    monkeypatch.setattr("evals.baselines.b2_vector_only.embed_query", lambda _text: [0.0] * 384)


class TestB2ReturnsConstraintViolations:
    """The point of the baseline. These tests assert the failure, not the fix."""

    async def test_a_candidate_that_breaks_every_hard_constraint_reaches_the_picks(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mission Tasting Room is in the wrong neighborhood, is `$$$$` against a `$`-`$$`
        budget, and seats two against a party of eight. The real retriever's SQL filter
        excludes it and the verifier would drop it again; cosine similarity has no opinion
        about any of it. If this test ever starts failing because a filter crept in, the
        measured violation rate drops to zero and the retrieval design loses the evidence that
        justifies it."""
        patch_embedding(monkeypatch)
        violating = kb_rows()[2]
        session = ScriptedSession(
            [("bayview", 1)],  # planner coverage counts
            [("osm:node:9", 0.1)],  # the kNN ranking
            [violating],  # B2's own load_rows
            [violating],  # the writer's load_rows
        )
        run = await B2VectorOnly().run_with_deps(
            canonical_request(dietary_needs=()),
            deps(
                tmp_path,
                ScriptedModel(
                    plan_reply(),
                    written_reply("osm:node:9"),
                    written_reply("osm:node:9"),
                ),
                session=session,
                now=CHRISTMAS,
            ),
        )
        picked = [p.restaurant_id for p in run.state.picks]
        assert picked == ["osm:node:9"]
        pick = run.state.picks[0]
        assert pick.neighborhood == "mission", "the diner asked for Bayview"
        assert pick.price_band is PriceBand.FINE, "the diner's budget was $ to $$"
        assert violating.max_party_size == 2, "and the party is eight"
        assert run.state.bundle is not None
        assert run.state.bundle.dropped == (), "B2 must not filter its own kNN result"

    async def test_the_vector_query_is_not_restricted_to_a_filtered_set(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`restrict_to=None` is the one argument that makes this vector-*only* rather than
        vector-over-the-filtered-set, and it is a single keyword away from quietly becoming
        the latter."""
        patch_embedding(monkeypatch)
        seen: list[Any] = []
        from dinewise.retrieval import semantic

        def _spy(vector: Any, *, limit: int = 50, restrict_to: Any = None) -> Any:
            seen.append({"limit": limit, "restrict_to": restrict_to})
            return semantic.build_semantic_query(vector, limit=limit, restrict_to=restrict_to)

        monkeypatch.setattr("evals.baselines.b2_vector_only.build_semantic_query", _spy)
        await B2VectorOnly().run_with_deps(
            canonical_request(dietary_needs=()),
            deps(
                tmp_path,
                ScriptedModel(plan_reply()),
                session=ScriptedSession([("bayview", 1)], []),
                now=CHRISTMAS,
            ),
        )
        assert seen == [{"limit": 20, "restrict_to": None}]

    async def test_no_lexical_or_fused_retrieval_happens(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_embedding(monkeypatch)
        run = await B2VectorOnly().run_with_deps(
            canonical_request(dietary_needs=()),
            deps(
                tmp_path,
                ScriptedModel(plan_reply()),
                session=ScriptedSession([("bayview", 1)], []),
                now=CHRISTMAS,
            ),
        )
        tools = {e.tool for e in events_of(run.recorder, "tool_call")}
        assert tools == {"vector_search"}, "kb_search would mean the hybrid stack ran"

    async def test_an_empty_semantic_profile_returns_nothing_rather_than_falling_back(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real retriever still has the SQL filter when there is nothing to embed. A
        vector-only system has no path at all, and that is a true result for this
        configuration rather than a hole to paper over with a filter."""
        patch_embedding(monkeypatch)
        run = await B2VectorOnly().run_with_deps(
            canonical_request(dietary_needs=(), neighborhoods=("anywhere",), styles=()),
            deps(
                tmp_path,
                ScriptedModel(plan_reply(neighborhoods=[], style_tags=[])),
                session=ScriptedSession([("bayview", 1)]),
                now=CHRISTMAS,
            ),
        )
        assert run.state.picks == ()


# ---------------------------------------------------------------------------------------
# Properties every baseline shares
# ---------------------------------------------------------------------------------------


class TestNoBaselineCanReportAVerifiedAllergy:
    """Structural, not prompted: none of them resolves any evidence, and the evidence ladder
    decides what zero evidence entitles a system to claim."""

    async def test_b0_fills_the_matrix_with_call_to_confirm_and_the_question_to_ask(
        self, tmp_path: Any
    ) -> None:
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(written_reply("osm:node:1")),
                session=ScriptedSession(kb_rows()),
                now=CHRISTMAS,
            ),
        )
        cells = run.state.picks[0].constraints
        assert [c.kind.value for c in cells] == ["halal", "gluten_free"]
        assert all(c.status is ConstraintStatus.CALL_TO_CONFIRM for c in cells)
        assert all(c.question_to_ask for c in cells)
        assert all("no live check of any kind" in (c.detail or "") for c in cells)

    async def test_b0_hands_over_the_phone_number_and_the_question(self, tmp_path: Any) -> None:
        """Half an answer is handing over a number without the question. A baseline is still
        held to that, because it is a property of the evidence ladder rather than of the graph."""
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(written_reply("osm:node:1")),
                session=ScriptedSession(kb_rows()),
                now=CHRISTMAS,
            ),
        )
        items = {i.field: i for i in run.response().could_not_verify}
        assert "gluten free" in items
        action = items["gluten free"].suggested_action or ""
        assert "+14155550123" in action
        assert "gluten" in action.lower()
        assert run.response().disclaimer is not None


class TestEverySystemRecordsCostTheSameWay:
    """Cost per request is only comparable if all four account through the same recorder."""

    async def test_b0_records_tokens_and_dollars_for_its_single_call(self, tmp_path: Any) -> None:
        model = ScriptedModel(priced(FakeResponse(written_reply("osm:node:1"), "fake/mid"), 0.0004))
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(tmp_path, model, session=ScriptedSession(kb_rows()), now=CHRISTMAS),
        )
        assert_cost_recorded(run, expected_usd=0.0004)

    async def test_b1_records_tokens_and_dollars_for_every_node_that_called_a_model(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_search(monkeypatch, RetrievalResult(gap_report=GapReport()))
        model = ScriptedModel(priced(FakeResponse(plan_reply(), "fake/small"), 0.0002))
        run = await B1KnowledgeBaseOnly().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                model,
                session=ScriptedSession([("bayview", 0)]),
                now=CHRISTMAS,
            ),
        )
        assert_cost_recorded(run, expected_usd=0.0002)
        assert run.context_budget is None, "only B0 puts the knowledge base in a prompt"

    async def test_b2_records_tokens_and_dollars(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_embedding(monkeypatch)
        model = ScriptedModel(priced(FakeResponse(plan_reply(), "fake/small"), 0.0003))
        run = await B2VectorOnly().run_with_deps(
            canonical_request(dietary_needs=()),
            deps(
                tmp_path,
                model,
                session=ScriptedSession([("bayview", 1)], []),
                now=CHRISTMAS,
            ),
        )
        assert_cost_recorded(run, expected_usd=0.0003)
        assert run.context_budget is None, "only B0 puts the knowledge base in a prompt"


class TestEveryBaselineProducesAGradableResponse:
    """MH-1: the response validates against `PlanResponse`. A baseline the graders cannot read
    is not a baseline, and the conversion goes through `agents.run.plan_response` so there is
    one shape rather than four."""

    async def test_b0_produces_a_degraded_plan_response(self, tmp_path: Any) -> None:
        run = await B0SinglePrompt().run_with_deps(
            canonical_request(),
            deps(
                tmp_path,
                ScriptedModel(written_reply("osm:node:1")),
                session=ScriptedSession(kb_rows()),
                now=CHRISTMAS,
            ),
        )
        response = run.response()
        assert response.status.value == "degraded", (
            "a baseline run is a degraded run by construction; collapsing it into `complete` "
            "would make the declared limits invisible in exactly the runs that have them"
        )
        assert response.summary
        assert response.could_not_verify
        assert run.context_budget is not None
