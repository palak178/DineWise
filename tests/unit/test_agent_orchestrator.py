"""The orchestrator, and the claim it exists to make checkable.

`CHOICES.md` says LangGraph here is a thin wiring file over framework-agnostic nodes, and that
the hand-rolled loop is what proves it. That is rhetoric until something asserts the two paths
produce the same answer, so that is the first test below.

The nodes themselves are replaced with recorders of their own invocation. These tests are about
*sequencing* - which nodes run, in what order, and what stops the pipeline - and a real node
here would make a wiring bug and a node bug look identical.
"""

from __future__ import annotations

from typing import Any

import pytest

from dinewise.agents import orchestrator
from dinewise.agents.orchestrator import (
    NODES,
    _should_escalate,
    build_graph,
    graph_mermaid,
    run_plan,
)
from dinewise.agents.state import NodeName, PlanState
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import Gap, GapKind, GapReport
from tests.unit.agent_harness import deps, initial_state


def _tracking_nodes(monkeypatch: pytest.MonkeyPatch, order: list[str], **behaviour: Any) -> None:
    """Replace every node with one that records that it ran.

    Patched on the orchestrator module's `NODES` tuple, which is the single source of pipeline
    order, so a node added to the pipeline without a test is visible as an unexpected name in
    `order` rather than silently untested.
    """

    def _make(name: NodeName) -> Any:
        async def _node(state: PlanState, _deps: Any) -> PlanState:
            order.append(name.value)
            hook = behaviour.get(name.value)
            return hook(state) if hook else state

        return _node

    monkeypatch.setattr(orchestrator, "NODES", tuple((n, _make(n)) for n, _ in NODES))


@pytest.mark.asyncio
class TestPipelineOrder:
    async def test_all_five_nodes_run_in_order(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        order: list[str] = []
        _tracking_nodes(monkeypatch, order)
        await run_plan(initial_state(), deps(tmp_path))
        assert order == ["planner", "retriever", "researcher", "verifier", "writer"]

    async def test_the_pipeline_stops_at_a_failed_state(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A dead knowledge base means there is nothing to recommend *from*. Continuing to the
        researcher would invite it to assemble a shortlist out of the open web, which is the
        one thing this product must never do."""
        order: list[str] = []
        _tracking_nodes(
            monkeypatch,
            order,
            retriever=lambda s: s.advance(failed=True, failure_reason="kb unavailable"),
        )
        state = await run_plan(initial_state(), deps(tmp_path))
        assert order == ["planner", "retriever"]
        assert state.failed and state.failure_reason == "kb unavailable"

    async def test_the_researcher_is_not_skipped_by_the_loop(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Deliberate: `research_node` returns immediately and records the decision when the
        state is not escalated. A second check here would be a place for the two paths to
        disagree about exactly the behaviour the escalation eval criteria measure."""
        order: list[str] = []
        _tracking_nodes(monkeypatch, order)
        await run_plan(initial_state(), deps(tmp_path))
        assert "researcher" in order


class TestEscalationEdge:
    """The graph's one conditional edge. It reads state the retriever wrote; it decides nothing."""

    def test_an_escalated_state_routes_to_the_researcher(self) -> None:
        state = initial_state(
            escalated=True,
            gap_report=GapReport(gaps=(Gap(kind=GapKind.PUBLIC_HOLIDAY, detail="Christmas Day"),)),
        )
        assert _should_escalate(state) == NodeName.RESEARCHER.value

    def test_a_clean_state_skips_to_the_verifier(self) -> None:
        assert _should_escalate(initial_state(gap_report=GapReport())) == NodeName.VERIFIER.value

    def test_the_edge_reads_the_retrievers_decision_not_the_gap_report(self) -> None:
        """`escalated` is written by the retriever as the union of code-computed and
        planner-proposed gaps. Re-deriving it from `gap_report` here would drop the planner's
        half and make the two halves of the escalation rule disagree."""
        state = initial_state(
            escalated=True,
            gap_report=GapReport(),  # the planner proposed it; the code found nothing
        )
        assert _should_escalate(state) == NodeName.RESEARCHER.value


@pytest.mark.asyncio
class TestTheTwoPathsAgree:
    """The checkable form of the LangGraph claim.

    If these diverge, one of two things is true: LangGraph is doing something the hand-rolled
    loop is not, or the wiring is wrong. Both are worth knowing, and `CHOICES.md` asserts
    neither is the case.
    """

    @pytest.mark.parametrize("escalate", [True, False])
    async def test_both_paths_visit_the_same_nodes(self, tmp_path, monkeypatch, escalate) -> None:  # type: ignore[no-untyped-def]
        start = initial_state(
            escalated=escalate,
            gap_report=(
                GapReport(gaps=(Gap(kind=GapKind.THIN_COVERAGE, detail="bayview"),))
                if escalate
                else GapReport()
            ),
        )

        loop_order: list[str] = []
        _tracking_nodes(monkeypatch, loop_order)
        await run_plan(start, deps(tmp_path))

        graph_order: list[str] = []
        _tracking_nodes(monkeypatch, graph_order)
        graph = build_graph(deps(tmp_path))
        await graph.ainvoke(start)

        if escalate:
            assert loop_order == graph_order
        else:
            # The one intended structural difference: the graph's conditional edge routes
            # around the researcher, while the loop walks the node and lets it return early.
            # A graph that visited it anyway would make the edge decorative. What must *not*
            # differ is the trace - see `test_both_paths_record_the_skip_identically`, which
            # was added after this comment turned out to be hiding a real divergence.
            assert graph_order == [n for n in loop_order if n != "researcher"]

    async def test_both_paths_record_the_skip_identically(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Visiting the same nodes is not enough: the trace has to say the same thing.

        The divergence this caught. `research_node` records `live web research: skipped` when
        there is no gap, so the loop's trace says the system decided not to go to the web. The
        graph routed around the node, nothing recorded it, and its trace showed only an
        absence - leaving "we deliberately did not go live" indistinguishable from "the
        researcher never ran". The first is a graded behaviour and the second is a bug, and
        the graders read the trace. The conditional edge now records it on the skip branch.
        """

        def _researcher_skips(state: PlanState) -> PlanState:
            return state

        loop_order: list[str] = []
        _tracking_nodes(monkeypatch, loop_order, researcher=_researcher_skips)
        loop_deps = deps(tmp_path / "loop")
        # The real `research_node` records the skip itself; the stub cannot, so the loop's
        # half of this parity is asserted directly against the real node's behaviour in
        # `tests/unit/test_agent_researcher.py`. What is checked here is that the *graph*
        # produces that same event, which it previously did not at all.
        await run_plan(initial_state(escalated=False), loop_deps)

        graph_order: list[str] = []
        _tracking_nodes(monkeypatch, graph_order, researcher=_researcher_skips)
        graph_deps = deps(tmp_path / "graph")
        await build_graph(graph_deps).ainvoke(initial_state(escalated=False))

        graph_decisions = {
            e.decision: e.chosen for e in graph_deps.recorder.events if e.kind == "decision"
        }
        assert graph_decisions.get("live web research") == "skipped"

    async def test_the_graph_does_not_claim_a_skip_when_research_actually_ran(
        self,
        tmp_path,  # type: ignore[no-untyped-def]
        monkeypatch,  # type: ignore[no-untyped-def]
    ) -> None:
        """The edge records on the skip branch only. A 'skipped' event in the trace of a run
        that did go to the web is worse than the absence it replaced."""
        order: list[str] = []
        _tracking_nodes(monkeypatch, order)
        graph_deps = deps(tmp_path)
        await build_graph(graph_deps).ainvoke(initial_state(escalated=True))
        assert not [
            e
            for e in graph_deps.recorder.events
            if e.kind == "decision" and e.decision == "live web research"
        ]

    async def test_both_paths_return_the_same_state(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Order is not enough: a graph that ran the right nodes and dropped their output
        would pass the test above."""
        order: list[str] = []
        _tracking_nodes(
            monkeypatch,
            order,
            planner=lambda s: s.advance(
                candidates=(FusedCandidate(restaurant_id="osm:node:1", fused_rank=1),)
            ),
        )
        from_loop = await run_plan(initial_state(), deps(tmp_path))

        order.clear()
        graph = build_graph(deps(tmp_path))
        raw = await graph.ainvoke(initial_state())
        from_graph = raw if isinstance(raw, PlanState) else PlanState.model_validate(raw)

        assert from_loop.candidates == from_graph.candidates
        assert from_loop.failed == from_graph.failed


def test_the_mermaid_diagram_names_every_node() -> None:
    """The one thing LangGraph genuinely buys here, per `CHOICES.md`: a README diagram
    generated from the code and therefore provably in sync with it. A diagram that silently
    stopped rendering would make that claim false while everything still passed."""
    diagram = graph_mermaid()
    for name, _node in NODES:
        assert name.value in diagram
    assert "-->" in diagram or "---" in diagram


def test_the_node_tuple_is_the_only_statement_of_pipeline_order() -> None:
    """Guards against a second, drifting list. `run_plan` and `build_graph` both read `NODES`,
    so adding a sixth node is one edit - which is the extensibility claim in `CHOICES.md`."""
    assert [name for name, _ in NODES] == [
        NodeName.PLANNER,
        NodeName.RETRIEVER,
        NodeName.RESEARCHER,
        NodeName.VERIFIER,
        NodeName.WRITER,
    ]
    assert len({name for name, _ in NODES}) == len(NODES), "a node appears twice"
