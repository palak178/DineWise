"""Scaffolding every baseline shares: ids, the trace envelope, and declared limits.

Three jobs, all of them things that would otherwise be copied three times and drift:

1. **The run envelope.** `run_start` with a digest of the request, `run_end` with the run's
   status. Identical to `execute_plan`'s envelope on purpose — a trace that opens and closes
   differently from the real system's is one the trace pane and the graders have to special-case.
2. **Declared limits.** A baseline is defined by what it cannot do, and conventions §10 says a
   capability that was unavailable appears in `degradations` and in the trace. For a baseline
   that is not an incident, it is the entire point, so it is declared up front rather than
   discovered when something fails. This is also what stops a baseline emitting an empty
   `citations` list that reads as "there was nothing to cite".
3. **The no-web assertion.** All three baselines are defined as not touching the live web. A
   baseline that quietly did would invalidate every number in the comparison and nothing would
   say so, so it raises rather than degrades: there is no honest answer to give from a system
   that was not the system under test.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from dinewise.agents.run import plan_response, run_dependencies
from dinewise.agents.state import PlanState
from dinewise.schemas import Degradation
from dinewise.trace.recorder import digest_value
from evals.baselines.protocol import SystemRun

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import RunDeps
    from dinewise.schemas import PlanRequest
    from evals.baselines.protocol import ContextBudgetReport, PlannerSystem

__all__ = [
    "declare_limits",
    "finish",
    "new_ids",
    "refuse_web_tools",
    "start",
    "with_own_dependencies",
]


def new_ids(system_id: str) -> tuple[str, str]:
    """A run id and a trace id, with the system in the run id.

    The system name is in the id because baseline traces and reference traces land in the same
    `traces/` directory, and error analysis reads the filenames before it reads the files.
    """
    suffix = uuid.uuid4().hex[:12]
    return f"run_{system_id}_{suffix}", f"trace_{system_id}_{suffix}"


def start(request: PlanRequest, deps: RunDeps, *, system_id: str) -> PlanState:
    """Open the trace and build the initial state.

    The ids come off the recorder rather than being passed in again: the recorder was
    constructed with them, and a second copy threaded through the call is a second thing that
    can disagree with the trace a grader reads.

    The request is recorded as a digest, never as itself: a questionnaire is user data and a
    trace is a committed artifact that reviewers read. `execute_plan` does the same, for the
    same reason, and a baseline trace that leaked the request while the real one did not would
    be a privacy hole introduced by the measuring instrument.
    """
    run_id, trace_id = deps.recorder.run_id, deps.recorder.trace_id
    deps.recorder.run_start(request_digest=digest_value(request.model_dump(mode="json")))
    # Which system produced this trace, said once at the top. Error analysis opens traces from
    # four systems out of the same directory, and a trace that does not name its own system has
    # to be identified from the shape of its events - which is exactly the inference a reviewer
    # should not have to trust.
    deps.recorder.decision(
        "system under test",
        system_id,
        f"this run was produced by the {system_id} configuration",
        node=system_id,
    )
    return PlanState(run_id=run_id, trace_id=trace_id, request=request)


def declare_limits(
    state: PlanState,
    deps: RunDeps,
    *,
    stage: str,
    limits: Sequence[tuple[str, str]],
) -> PlanState:
    """Record each `(what_failed, consequence)` pair on the state and in the trace.

    The pairs are written out per baseline rather than generated from the capability flags.
    `web_research: false` is a field name; what a diner needs is a sentence saying that nothing
    here was checked today and what follows from that. The honesty graders read the sentence,
    so the sentence is the artifact, and a generated one would be the field name in prose.
    """
    for what_failed, consequence in limits:
        deps.recorder.degradation(
            stage=stage,
            what_failed=what_failed,
            consequence=consequence,
            node=stage,
        )
        state = state.with_degradation(
            Degradation(
                stage=stage,
                what_failed=what_failed,
                consequence=consequence,
                occurred_at=deps.now,
            )
        )
    return state


def refuse_web_tools(deps: RunDeps, *, system_id: str) -> None:
    """Raise if this run was handed live web tools. Called before any work happens.

    Not a degradation. A baseline that used the web is not a degraded baseline, it is a
    different system wearing the label, and every delta attributed to "live escalation" in
    the results table would be wrong by an unknown amount.
    """
    if deps.searcher is not None or deps.fetcher is not None:
        raise ValueError(
            f"{system_id} was given live web tools; it is defined as knowledge-base-only, and "
            "a baseline that reached the web would silently invalidate the comparison"
        )


def finish(
    system_id: str,
    state: PlanState,
    deps: RunDeps,
    *,
    context_budget: ContextBudgetReport | None = None,
) -> SystemRun:
    """Close the trace and return the run.

    The status comes from `plan_response` rather than from a second status rule written here.
    Building a throwaway response to read one enum off it is mildly wasteful and entirely
    correct: `run.py` owns what `DEGRADED` means, and a baseline deciding that for itself is
    how two systems end up disagreeing about whether they succeeded.
    """
    status = plan_response(state, deps.recorder).status
    deps.recorder.run_end(status=status.value)
    return SystemRun(
        system_id=system_id,
        state=state,
        recorder=deps.recorder,
        context_budget=context_budget,
    )


async def with_own_dependencies(
    system: PlannerSystem,
    request: PlanRequest,
    *,
    session: AsyncSession,
    run_id: str | None = None,
    now: dt.datetime | None = None,
    enable_web: bool = False,
) -> SystemRun:
    """Build dependencies, run the system, tear them down. The body of every `run()`.

    Reuses `agents.run.run_dependencies` rather than assembling a router and a recorder here,
    so a baseline and the reference system cannot end up on different routing configurations —
    which would make a cost comparison between them meaningless.
    """
    rid, tid = new_ids(system.system_id)
    if run_id is not None:
        rid = run_id
    async with run_dependencies(
        session=session, run_id=rid, trace_id=tid, now=now, enable_web=enable_web
    ) as deps:
        return await system.run_with_deps(request, deps)
