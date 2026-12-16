"""B1: the real pipeline with the live web switched off. What does escalation actually buy?

The whole system minus one capability. Planner, retriever, verifier and writer are the
production nodes, retrieval is the full hybrid stack, the hard rules are still recomputed and
the evidence ladder still runs. The researcher is reached and finds it has no tools.

**Why this is a configuration flag and not a reimplementation**, as `EVAL_PLAN.md` §5 commits
to: `run_dependencies(enable_web=False)` builds no `WebSearchTool` and no `WebFetchTool`, and
`research_node` already has an honest degraded path for exactly that case — it records the
degradation, reports every open gap as unresolved, and returns. So B1 is `run_plan` over the
same state the API builds, and the only lines here are the trace envelope and the declared
limit. A reimplemented B1 would be measuring a second pipeline's retrieval rather than ours,
which is the opposite of what an ablation is for.

**Entailment is declared off even though the verifier runs.** `_check_entailment` returns
immediately when there are no claims, and with no web research there are never any claims, so
the mechanism is structurally inert rather than merely unused. Declaring it `True` because the
code path exists would overstate what this configuration was able to check.

**What it cannot fill, and says so.** Citations. The verifier still builds citations for
first-party dietary evidence already stored in the knowledge base, so B1's citation list is
not always empty — but it can never contain a page fetched during the run, which is where a
holiday-hours or allergen answer would have to come from. The limit declared below says that
in words, because an answer with no citations and no explanation reads as "nothing here needed
citing", and for a request about Christmas Day opening hours that is false.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dinewise.agents.orchestrator import run_plan
from evals.baselines import runner
from evals.baselines.protocol import RetrievalMode, SystemCapabilities, SystemRun

if TYPE_CHECKING:
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import RunDeps
    from dinewise.schemas import PlanRequest

__all__ = ["B1KnowledgeBaseOnly"]

SYSTEM_ID = "b1"


class B1KnowledgeBaseOnly:
    """Full retrieval and verification, no live web. See the module docstring."""

    system_id = SYSTEM_ID

    capabilities = SystemCapabilities(
        retrieval=RetrievalMode.HYBRID,
        hard_constraint_filters=True,
        lexical_search=True,
        semantic_search=True,
        rank_fusion=True,
        rerank=True,
        web_research=False,
        entailment_verification=False,
        hard_rule_recomputation=True,
        evidence_ladder=True,
        web_citations=False,
        agent_graph=True,
    )

    LIMITS = (
        (
            "live web research was switched off for this run",
            "Anything the stored knowledge base could not confirm is reported as unconfirmed "
            "rather than looked up. No fact in this answer can be supported by a page fetched "
            "today, so a question about holiday hours or a kitchen's allergen handling is "
            "answered from the snapshot or not at all.",
        ),
    )

    async def run(
        self,
        request: PlanRequest,
        *,
        session: AsyncSession,
        run_id: str | None = None,
        now: dt.datetime | None = None,
    ) -> SystemRun:
        return await runner.with_own_dependencies(
            self, request, session=session, run_id=run_id, now=now
        )

    async def run_with_deps(self, request: PlanRequest, deps: RunDeps) -> SystemRun:
        """The production pipeline, over dependencies that carry no web tools.

        `refuse_web_tools` runs first rather than trusting the caller: `run()` passes
        `enable_web=False`, but a harness assembling its own `RunDeps` could hand this a live
        searcher, and a B1 that quietly did web research would make every "lift from
        escalation" number in the results table wrong by an unknown amount.
        """
        runner.refuse_web_tools(deps, system_id=self.system_id)
        state = runner.start(request, deps, system_id=self.system_id)
        state = runner.declare_limits(state, deps, stage=self.system_id, limits=list(self.LIMITS))
        state = await run_plan(state, deps)
        return runner.finish(self.system_id, state, deps)
