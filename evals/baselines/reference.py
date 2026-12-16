"""The real pipeline, wearing the same interface as the baselines.

Not a baseline. It is here because a comparison needs all four systems to be run by the same
harness code: the moment the harness special-cases the system under test, "B0 scored lower"
stops being a statement about B0 and starts being a statement about two different harnesses.

`run()` delegates straight to `agents.run.execute_plan`, so the reference row in the results
table is produced by the exact function the API calls — not by a copy of it that happens to
look the same.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dinewise.agents.orchestrator import run_plan
from dinewise.agents.run import execute_plan
from evals.baselines import runner
from evals.baselines.protocol import RetrievalMode, SystemCapabilities, SystemRun

if TYPE_CHECKING:
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import RunDeps
    from dinewise.schemas import PlanRequest

__all__ = ["ReferencePipeline"]

SYSTEM_ID = "reference"


class ReferencePipeline:
    """The five-node graph with everything switched on."""

    system_id = SYSTEM_ID

    capabilities = SystemCapabilities(
        retrieval=RetrievalMode.HYBRID,
        hard_constraint_filters=True,
        lexical_search=True,
        semantic_search=True,
        rank_fusion=True,
        rerank=True,
        web_research=True,
        entailment_verification=True,
        hard_rule_recomputation=True,
        evidence_ladder=True,
        web_citations=True,
        agent_graph=True,
    )

    async def run(
        self,
        request: PlanRequest,
        *,
        session: AsyncSession,
        run_id: str | None = None,
        now: dt.datetime | None = None,
    ) -> SystemRun:
        state, recorder = await execute_plan(
            request, session=session, run_id=run_id, now=now, enable_web=True
        )
        return SystemRun(system_id=self.system_id, state=state, recorder=recorder)

    async def run_with_deps(self, request: PlanRequest, deps: RunDeps) -> SystemRun:
        """The pipeline over caller-supplied dependencies.

        `execute_plan` builds its own, so this reproduces its envelope rather than calling it.
        The envelope is `runner.start` / `runner.finish`, which is the same envelope the
        baselines use — that is the point of routing it through here at all.
        """
        state = runner.start(request, deps, system_id=self.system_id)
        state = await run_plan(state, deps)
        return runner.finish(self.system_id, state, deps)
