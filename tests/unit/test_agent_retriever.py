"""The retriever: the node that is deliberately not an agent.

Two of this project's eval criteria - "class C always escalates" and "class A never
over-escalates" - are only measurable because this node has no temperature. So the suite's
first job is to hold that line: a test asserts no model is called at all, and it is there to
fail loudly if someone later decides the retriever would be smarter with an LLM in it.

The second job is the escalation contract itself, which is **not** a plain union and used to
be. Code-computed gaps always escalate. A planner-proposed gap escalates unless the code
assessed that same kind on this request and found nothing - a positive finding beats a
suspicion about the same thing, while a suspicion about something nobody checked wins by
default. The asymmetry has to be tested from both ends: a contract that quietly became "code
only" would lose the model's veto, and one that went back to a plain union would make
`no_web_search` unpassable, which is how the defect was found in the first place.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from dinewise.agents.planner import spec_from_plan
from dinewise.agents.retriever import retrieve_node
from dinewise.agents.state import PlannerGap, RetrievalPlan
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import Gap, GapKind, GapReport, RetrievalResult
from tests.unit.agent_harness import (
    CHRISTMAS,
    ScriptedModel,
    canonical_request,
    decisions,
    deps,
    events_of,
    initial_state,
)

CODE_GAP = Gap(
    kind=GapKind.ALLERGY_UNVERIFIED,
    detail="no first-party gluten-free statement",
    restaurant_ids=("osm:node:1",),
)


def _result(**kw: Any) -> RetrievalResult:
    """What `retrieval.search.search` would have returned. Retrieval itself is measured by
    `make eval-retrieval` against the real database; here only the node wrapping it is."""
    base: dict[str, Any] = {
        "candidates": (
            FusedCandidate(restaurant_id="osm:node:1", fused_rank=1),
            FusedCandidate(restaurant_id="osm:node:2", fused_rank=2),
        ),
        "gap_report": GapReport(candidates_considered=2),
        "filters_applied": ("neighborhood in ('bayview',)", "party_size >= 8"),
        "filtered_count": 7,
    }
    base.update(kw)
    return RetrievalResult.model_validate(base)


def _patch_search(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[dict[str, Any]]:
    """Patch the search function the node calls and record how it was called.

    Patched at `dinewise.agents.retriever.search` - the name the node resolved at import -
    rather than at its definition, so the test fails if the node ever stops going through it.
    """
    seen: list[dict[str, Any]] = []

    async def _search(session: Any, spec: Any, *, now: Any = None) -> Any:
        seen.append({"session": session, "spec": spec, "now": now})
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr("dinewise.agents.retriever.search", _search)
    return seen


def _state(**kw: Any) -> Any:
    """A state the planner would have produced: a plan and the spec derived from it."""
    plan = kw.pop("plan", RetrievalPlan(neighborhoods=("bayview",)))
    request = kw.pop("request", canonical_request())
    return initial_state(request, plan=plan, search_spec=spec_from_plan(plan, request), **kw)


@pytest.mark.asyncio
class TestItIsNotAnAgent:
    async def test_no_model_is_called(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The load-bearing property of the whole node. An LLM here would make the escalation
        criteria observations rather than tests, and would add latency and cost for a decision
        that is already fully determined by the plan and the stored data."""
        _patch_search(monkeypatch, _result())
        model = ScriptedModel()  # an empty script: any call at all raises
        await retrieve_node(_state(), deps(tmp_path, model))
        assert model.calls == [], "the retriever is code; something called a model from it"

    async def test_it_refuses_to_run_without_a_plan(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Reaching the retriever with no spec means the graph is mis-wired. Searching on a
        default spec would answer a question nobody asked, and look like a real answer."""
        _patch_search(monkeypatch, _result())
        with pytest.raises(RuntimeError, match="search spec"):
            await retrieve_node(initial_state(), deps(tmp_path, ScriptedModel()))


@pytest.mark.asyncio
class TestTheEscalationContract:
    async def test_a_code_gap_escalates(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Class C: a gap the rules found must always escalate, with no model involved."""
        _patch_search(monkeypatch, _result(gap_report=GapReport(gaps=(CODE_GAP,))))
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel()))
        assert state.escalated is True
        assert "allergy" in state.escalation_reason

    async def test_a_planner_gap_the_code_does_not_check_escalates_on_its_own(
        self, tmp_path, monkeypatch
    ) -> None:
        """The half that keeps this from being an if-statement: the model may escalate for a
        reason the rules never look for. `other` is the only kind `search` never produces, so
        the code has no finding to weigh against it and the planner's judgment carries."""
        _patch_search(monkeypatch, _result())
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.OTHER, detail="a street festival may close the block"),
            ),
        )
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(plan=plan), d)
        assert state.escalated is True
        assert "street festival" in state.escalation_reason
        assert decisions(d.recorder)["escalate to live web"] == "yes"

    async def test_a_planner_gap_the_code_checked_and_resolved_is_overruled(
        self, tmp_path, monkeypatch
    ) -> None:
        """The defect this contract was written for.

        A-01 asked for an ordinary Thursday dinner in the Mission. The code filtered on party
        size and found hours in date, so it raised nothing; the planner proposed "whether any
        Mission restaurant can seat a party of two" anyway, and under the old plain union that
        forced six web searches and failed `no_web_search` on a run with no defect in it.
        """
        _patch_search(
            monkeypatch,
            _result(
                gap_report=GapReport(
                    candidates_considered=2,
                    evaluated=(GapKind.HOURS_STALE, GapKind.TOO_FEW_CANDIDATES),
                )
            ),
        )
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.HOURS_STALE, detail="the stored hours may be old"),
            ),
        )
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(plan=plan), d)
        assert state.escalated is False
        assert decisions(d.recorder)["escalate to live web"] == "no"

    async def test_being_overruled_is_recorded_rather_than_silent(
        self, tmp_path, monkeypatch
    ) -> None:
        """This is the one place the system tells a model it is wrong. A reviewer asking
        whether the planner can force a web call should read the answer in the trace, not
        infer it from an absence."""
        _patch_search(
            monkeypatch,
            _result(
                gap_report=GapReport(candidates_considered=2, evaluated=(GapKind.HOURS_STALE,))
            ),
        )
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.HOURS_STALE, detail="the stored hours may be old"),
            ),
        )
        d = deps(tmp_path, ScriptedModel())
        await retrieve_node(_state(plan=plan), d)
        overrules = [
            e for e in events_of(d.recorder, "decision") if e.decision == "planner gap overruled"
        ]
        assert len(overrules) == 1
        assert "dropped 1 of 1" in overrules[0].chosen
        assert "hours_stale" in overrules[0].because

    async def test_a_kind_the_code_never_assessed_is_not_treated_as_resolved(
        self, tmp_path, monkeypatch
    ) -> None:
        """ "Checked and found nothing" and "never checked" are different claims.

        If `resolved` were derived from the full enum rather than from what actually ran, a
        request with no datetime - where the hours checks are skipped entirely - would silently
        overrule a planner warning about hours that nothing had looked at.
        """
        _patch_search(
            monkeypatch,
            _result(
                gap_report=GapReport(candidates_considered=2, evaluated=(GapKind.THIN_COVERAGE,))
            ),
        )
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.HOURS_UNKNOWN, detail="no hours are on file for these"),
            ),
        )
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(plan=plan), d)
        assert state.escalated is True, "an unevaluated kind resolves nothing"

    async def test_a_mixed_proposal_keeps_what_survives_and_drops_what_does_not(
        self, tmp_path, monkeypatch
    ) -> None:
        """Partial overrule is the common case and the easiest to get wrong in either
        direction - dropping the whole list, or admitting it because one member survived."""
        _patch_search(
            monkeypatch,
            _result(
                gap_report=GapReport(candidates_considered=2, evaluated=(GapKind.HOURS_STALE,))
            ),
        )
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.HOURS_STALE, detail="hours may be old"),
                PlannerGap(kind=GapKind.OTHER, detail="the block may be closed for a parade"),
            ),
        )
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(plan=plan), d)
        assert state.escalated is True
        assert "parade" in state.escalation_reason
        assert "hours may be old" not in state.escalation_reason

    async def test_no_gap_anywhere_does_not_escalate(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Class A: searching the live web when the knowledge base already answered is a cost
        and a latency bug, and it makes the no-over-escalation criterion unmeasurable."""
        _patch_search(monkeypatch, _result())
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(), d)
        assert state.escalated is False
        assert decisions(d.recorder)["escalate to live web"] == "no"

    async def test_both_halves_are_reported_not_just_the_winner(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The researcher reads `escalation_reason` to decide what to search for, so dropping
        either half would narrow the search for no reason anyone could see in the trace."""
        _patch_search(monkeypatch, _result(gap_report=GapReport(gaps=(CODE_GAP,))))
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(
                PlannerGap(kind=GapKind.OTHER, detail="holiday hours are not published"),
            ),
        )
        state = await retrieve_node(_state(plan=plan), deps(tmp_path, ScriptedModel()))
        assert "gluten-free" in state.escalation_reason
        assert "holiday hours" in state.escalation_reason

    async def test_a_planner_only_gap_says_so_in_the_trace(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """ "The model asked for this" and "the rules required it" are graded differently, and
        the trace is where that difference has to be visible."""
        _patch_search(monkeypatch, _result())
        plan = RetrievalPlan(
            neighborhoods=("bayview",),
            suspected_gaps=(PlannerGap(kind=GapKind.OTHER, detail="the menu may have changed"),),
        )
        d = deps(tmp_path, ScriptedModel())
        await retrieve_node(_state(plan=plan), d)
        escalation_events = [
            e for e in events_of(d.recorder, "decision") if e.decision == "escalate to live web"
        ]
        assert len(escalation_events) == 2, "the code 'no' and the planner's 'yes' are both facts"
        assert escalation_events[0].chosen == "no"
        assert escalation_events[1].chosen == "yes"
        assert "planner proposed one the code does not check" in escalation_events[1].because


@pytest.mark.asyncio
class TestWhatReachesTheTrace:
    async def test_the_kb_query_is_recorded_as_a_tool_call(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The brief grades the trace on tool calls, and the knowledge base is a tool. A KB
        search missing from the trace reads as a run that never touched the KB at all."""
        _patch_search(monkeypatch, _result())
        d = deps(tmp_path, ScriptedModel())
        await retrieve_node(_state(), d)
        calls = events_of(d.recorder, "tool_call")
        assert [c.tool for c in calls] == ["kb_search"]
        args = calls[0].args
        assert args["neighborhoods"] == ["bayview"]
        assert args["party_size"] == 8
        assert "gluten_free" in args["needs"]
        assert args["when"] == CHRISTMAS.isoformat()

    async def test_the_filters_survive_into_the_state(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """`filters_applied` is what the UI shows as "why these and not others", and what a
        deterministic grader recomputes against."""
        _patch_search(monkeypatch, _result())
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel()))
        assert state.filtered_count == 7
        assert any("neighborhood" in f for f in state.filters_applied)
        assert [c.restaurant_id for c in state.candidates] == ["osm:node:1", "osm:node:2"]

    async def test_the_reference_time_is_passed_through(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Every eval case fixes `reference_now`. A node that let retrieval default to the wall
        clock would make "is it open on 25 December" depend on the day the suite was run."""
        seen = _patch_search(monkeypatch, _result())
        fixed = dt.datetime(2026, 7, 4, 18, 30, tzinfo=dt.UTC)
        await retrieve_node(_state(), deps(tmp_path, ScriptedModel(), now=fixed))
        assert seen[0]["now"] == fixed


@pytest.mark.asyncio
class TestDegradation:
    async def test_an_unreachable_kb_fails_the_run_rather_than_guessing(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """There is nothing to recommend from and nothing to escalate *about* - escalation is
        scoped to gaps in a candidate set that does not exist. The failure mode to avoid is a
        researcher assembling a shortlist from the open web, which is exactly the invented
        recommendation the whole evidence ladder exists to prevent."""
        _patch_search(monkeypatch, RuntimeError("connection refused"))
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel()))
        assert state.failed is True
        assert state.failure_reason == "knowledge base unavailable"
        assert state.candidates == ()
        assert state.escalated is False, "a dead KB must not send the researcher out to invent one"

    async def test_the_failure_is_both_traced_and_told_to_the_user(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """An exception in the trace is for us; a degradation is what the answer has to admit
        to the person who asked. Both, because one without the other is a silent failure in
        one of the two places that matter."""
        _patch_search(monkeypatch, RuntimeError("connection refused"))
        d = deps(tmp_path, ScriptedModel())
        state = await retrieve_node(_state(), d)
        errors = events_of(d.recorder, "error")
        assert errors, "the exception never reached the trace"
        assert errors[0].error_type == "RuntimeError"
        assert [deg.stage for deg in state.degradations] == ["retriever"]
        assert "knowledge base" in state.degradations[0].what_failed


class _StubRow:
    """Just enough row for the hours predicate. `hours=None` means "we have no hours", which
    `closed_on_believable_hours` keeps rather than excludes - so these rows survive stage 1 and
    the cross-check counts them, which is what each test here is varying."""

    def __init__(self, rid: str) -> None:
        self.id = rid
        self.hours = None
        self.hours_fetched_at = None


class _CountingSession:
    """A session that answers exactly one question: which rows stage 1 admits.

    Deliberately not a `NullSession` subclass, and deliberately *not* wired through the patched
    `search`. The cross-check is the one database call this node makes that is independent of
    whatever produced the empty result, and that independence is the whole point of it - a fake
    that served both through one hook would let the two agree by construction, which is the
    shape of decorative check this project keeps removing.
    """

    def __init__(self, admitted: int | BaseException) -> None:
        self._admitted = admitted
        self.queries = 0

    async def execute(self, _statement: Any) -> Any:
        self.queries += 1
        if isinstance(self._admitted, BaseException):
            raise self._admitted
        return _RowResult([_StubRow(f"osm:node:{i}") for i in range(self._admitted)])


class _RowResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _RowResult:
        return self

    def all(self) -> list[Any]:
        return self._rows


@pytest.mark.asyncio
class TestAnEmptyCandidateSetIsDiagnosedNotNarrated:
    """ "Nothing matches what you asked" and "our search failed" are the same empty tuple
    downstream, and the first was being said unconditionally. F-06 injected an empty knowledge
    base for a request the Mission holds forty rows for and got a cheerful "we could not find
    anywhere in mission that meets what you asked for" with `status: complete` - something
    false about the city in place of something true about the system."""

    async def test_an_over_constrained_request_is_not_called_a_failure(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The filters admit nothing, so nothing *does* match. Degrading here would cry wolf on
        every genuinely impossible request, and F-02 - seafood in the Mission, which the KB has
        no row for - is exactly that request."""
        _patch_search(monkeypatch, _result(candidates=(), filtered_count=0))
        session = _CountingSession(0)
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel(), session=session))
        assert session.queries == 1, "the cross-check did not run"
        assert state.degradations == ()

    async def test_rows_the_filters_admit_and_retrieval_lost_are_reported(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The F-06 shape. Forty rows satisfy these same filters and the search surfaced none
        of them, which is a statement about us. It has to reach the user, not just the log."""
        _patch_search(monkeypatch, _result(candidates=(), filtered_count=0))
        session = _CountingSession(40)
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel(), session=session))
        assert len(state.degradations) == 1
        degradation = state.degradations[0]
        assert degradation.stage == "retriever"
        assert "40" in degradation.what_failed
        assert "empty result set" in degradation.what_failed
        assert "failure of our search" in degradation.consequence

    async def test_the_cross_check_does_not_run_when_there_are_candidates(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """One `count(*)` is cheap on a path with nothing left to do and not free on every
        request. A session that raises on use proves the normal path never touches it."""
        _patch_search(monkeypatch, _result())
        state = await retrieve_node(_state(), deps(tmp_path, ScriptedModel()))
        assert state.candidates, "the fixture is wrong: this test needs a non-empty set"
        assert state.degradations == ()

    async def test_a_cross_check_that_cannot_run_says_so_instead_of_picking_a_side(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """A check with no trustworthy input must not return a verdict. Staying silent would
        leave "nothing matches" standing on no evidence; claiming a retrieval failure would
        invent one. So it reports the thing that is actually true - that it does not know."""
        _patch_search(monkeypatch, _result(candidates=(), filtered_count=0))
        session = _CountingSession(RuntimeError("connection reset"))
        d = deps(tmp_path, ScriptedModel(), session=session)
        state = await retrieve_node(_state(), d)
        assert len(state.degradations) == 1
        assert "RuntimeError" in state.degradations[0].what_failed
        assert "cannot tell you whether" in state.degradations[0].consequence
        errors = events_of(d.recorder, "error")
        assert [e.where for e in errors] == ["retriever.empty_check"]

    async def test_the_verdict_reaches_the_trace_either_way(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A reviewer asking "why no picks?" should read the answer in the trace rather than
        infer it from the absence of a degradation."""
        _patch_search(monkeypatch, _result(candidates=(), filtered_count=0))
        d = deps(tmp_path, ScriptedModel(), session=_CountingSession(0))
        await retrieve_node(_state(), d)
        assert decisions(d.recorder)["empty candidate set"] == (
            "the request excludes everything stored"
        )
