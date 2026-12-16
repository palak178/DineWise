"""Node 2: execute the plan against the knowledge base. **No model call.**

An LLM here would add latency, cost and nondeterminism in exchange for nothing. The plan is
already structured, the query is already composed, and the ranking is already decided by
code the graders can recompute independently. There is no language problem left to solve.

That makes this node the load-bearing one for measurability. The escalation criteria in
`EVAL_PLAN.md` - "class C always escalates", "class A never over-escalates" - are properties
of a function with no temperature, so they are testable rather than merely observed.

The node is thin on purpose: `retrieval.search.search` does the work, and this wraps it in
the trace. Keeping the retrieval logic out of the node means `make eval-retrieval` can
measure it without constructing an agent run.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from dinewise.agents.state import NodeName
from dinewise.retrieval.fuse import explain
from dinewise.retrieval.search import search
from dinewise.schemas import Degradation

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dinewise.agents.state import PlannerGap, PlanState, RunDeps
    from dinewise.retrieval.search import GapReport

logger = logging.getLogger(__name__)

__all__ = ["partition_planner_gaps", "retrieve_node"]

#: How many candidate explanations reach the trace. All of them would make the trace pane
#: unreadable and the JSONL large; the top handful is what anyone actually inspects.
TRACE_EXPLAIN_LIMIT = 10


def partition_planner_gaps(
    proposed: Sequence[PlannerGap], report: GapReport
) -> tuple[tuple[PlannerGap, ...], tuple[PlannerGap, ...]]:
    """Split the planner's proposals into the ones that count and the ones the code answered.

    Returns `(admitted, overruled)`.

    The rule, stated once so it can be argued with: **a positive finding beats a suspicion
    about the same thing; a suspicion about something nobody checked wins by default.** So a
    planner gap is admitted unless the code evaluated that kind this run and found nothing.

    Why it is not simply "the union", which is what this was:

    The union made the escalation decision model-driven in practice. The planner reads a date
    and a party size and, being a careful language model, proposes gaps for things the SQL
    filter and the hours check have already settled - "whether any Mission restaurant can seat
    a party of two" was a real one, on a request where party size was a hard filter. Because
    any proposal forced a web call, `no_web_search` and `over_escalates` could not be passed by
    a correct system, and the brief's "when the knowledge base suffices, do not go live"
    requirement was untestable.

    Why it is not simply "code decides", which is the other obvious answer:

    That makes the escalation decision an `if` statement over a fixed list of gap kinds, and
    the list is a guess about what matters. `GapKind.OTHER` is never produced by `search`, so a
    planner naming it always escalates - the model keeps a genuine veto over "the rules did not
    anticipate this", which is the case the union existed for.

    Being overruled is not a silent event: the caller records it in the trace.
    """
    resolved = report.resolved
    admitted = tuple(gap for gap in proposed if gap.kind not in resolved)
    overruled = tuple(gap for gap in proposed if gap.kind in resolved)
    return admitted, overruled


async def retrieve_node(state: PlanState, deps: RunDeps) -> PlanState:
    """Filter, rank, fuse, rerank, and compute the gap report."""
    recorder = deps.recorder
    spec = state.search_spec
    if spec is None:  # pragma: no cover - the planner always sets it
        raise RuntimeError("retriever reached without a search spec; planner did not run")

    with recorder.step("retrieve", node=NodeName.RETRIEVER.value):
        recorder.tool_call(
            "kb_search",
            args={
                "neighborhoods": list(spec.neighborhoods),
                "cuisines": list(spec.cuisines),
                "style_tags": list(spec.style_tags),
                "price_band": [spec.min_price_band, spec.max_price_band],
                "party_size": spec.party_size,
                "needs": [n.kind.value for n in spec.needs],
                "when": spec.when.isoformat() if spec.when else None,
            },
            node=NodeName.RETRIEVER.value,
        )

        try:
            result = await search(deps.session, spec, now=deps.now)
        except Exception as exc:
            # The knowledge base being unreachable is not recoverable here - there is nothing
            # to recommend from and nothing to escalate *about*, since escalation is scoped
            # to gaps in a candidate set that does not exist. Fail the run honestly rather
            # than letting the researcher invent a shortlist from the open web.
            logger.exception("retrieval failed")
            recorder.exception(where="retriever", exc=exc, node=NodeName.RETRIEVER.value)
            return state.with_degradation(
                Degradation(
                    stage=NodeName.RETRIEVER.value,
                    what_failed=f"knowledge base query failed: {type(exc).__name__}",
                    consequence=(
                        "No recommendations could be produced. The knowledge base is the "
                        "only source we will recommend restaurants from."
                    ),
                    occurred_at=deps.now,
                )
            ).advance(failed=True, failure_reason="knowledge base unavailable")

        for candidate in result.candidates[:TRACE_EXPLAIN_LIMIT]:
            logger.debug("candidate: %s", explain(candidate))

        recorder.decision(
            "escalate to live web",
            "yes" if result.gap_report.should_escalate else "no",
            result.gap_report.because(),
            inputs={"candidates": len(result.candidates), "filtered": result.filtered_count},
            node=NodeName.RETRIEVER.value,
        )

    # The planner's suspected gaps are combined here rather than inside `search`, because
    # `search` is also used by the retrieval eval and by baseline B1, neither of which has a
    # planner. Keeping the model's contribution at the node boundary means the measured
    # retrieval behaviour is the code's behaviour.
    proposed = tuple(state.plan.suspected_gaps) if state.plan else ()
    admitted, overruled = partition_planner_gaps(proposed, result.gap_report)

    escalate = result.gap_report.should_escalate or bool(admitted)
    reason_parts = [result.gap_report.because()]
    if admitted:
        reason_parts.append("planner also suspected: " + "; ".join(str(g) for g in admitted))

    if overruled:
        # Recorded as its own decision because it is the one place the system tells a model
        # it is wrong, and a reviewer asking "can the planner force a web call?" deserves to
        # see the answer in the trace rather than infer it from an absence.
        recorder.decision(
            "planner gap overruled",
            f"dropped {len(overruled)} of {len(proposed)} proposed gap(s)",
            "the code checked these kinds itself and found nothing: "
            + "; ".join(str(g) for g in overruled),
            node=NodeName.RETRIEVER.value,
        )

    if admitted and not result.gap_report.should_escalate:
        recorder.decision(
            "escalate to live web",
            "yes",
            "code found no gap, but the planner proposed one the code does not check: "
            + "; ".join(str(g) for g in admitted),
            node=NodeName.RETRIEVER.value,
        )

    return state.advance(
        candidates=result.candidates,
        gap_report=result.gap_report,
        filters_applied=result.filters_applied,
        filtered_count=result.filtered_count,
        escalated=escalate,
        escalation_reason=" | ".join(p for p in reason_parts if p),
    )
