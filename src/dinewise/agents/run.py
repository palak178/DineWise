"""Assembling a run: dependencies in, `PlanResponse` out.

Separated from `orchestrator.py` because wiring and topology are different concerns. The
orchestrator says what the pipeline is; this says how one request gets a database session, a
router, a recorder, a search tool and a fetch tool, and how the final state becomes the API
response.

**The fetch allowlist starts empty.** `WebFetchTool.create(hosts=())` means no host is
fetchable until a search in this run returns it. A configured allowlist would be a standing
permission; a derived one is scoped to the evidence the run actually gathered. That is the
difference between "the agent may fetch restaurant sites" and "the agent may fetch what it
just found", and only the second survives an agent that reads a URL inside a hostile page.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import uuid
from typing import TYPE_CHECKING

import httpx

from dinewise.agents.orchestrator import run_plan
from dinewise.agents.state import PlanState, RunDeps
from dinewise.config import get_settings
from dinewise.llm.router import LLMRouter
from dinewise.schemas import PlanResponse, RunStatus
from dinewise.tools.web_fetch import WebFetchTool
from dinewise.tools.web_search import WebSearchTool
from dinewise.trace.recorder import TraceRecorder, digest_value

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.schemas import PlanRequest

logger = logging.getLogger(__name__)

__all__ = ["execute_plan", "plan_response", "run_dependencies"]


@contextlib.asynccontextmanager
async def run_dependencies(
    *,
    session: AsyncSession,
    run_id: str,
    trace_id: str,
    now: dt.datetime | None = None,
    enable_web: bool = True,
) -> AsyncIterator[RunDeps]:
    """Build and tear down everything one run needs.

    A context manager because the HTTP clients are the only things here that leak if a run
    raises, and a leaked connection pool in a long-lived API process is the kind of fault that
    shows up as unrelated timeouts three hours later.
    """
    settings = get_settings()
    recorder = TraceRecorder(run_id=run_id, trace_id=trace_id)
    router = LLMRouter()

    searcher: WebSearchTool | None = None
    fetcher: WebFetchTool | None = None
    search_client: httpx.AsyncClient | None = None

    try:
        if enable_web:
            search_client = httpx.AsyncClient(timeout=httpx.Timeout(settings.web_timeout_s))
            searcher = WebSearchTool(settings, client=search_client)
            # Empty allowlist. The researcher's `web_search` handler is the only thing that
            # ever widens it, and only to URLs a search actually returned.
            fetcher = WebFetchTool.create(settings, hosts=())
        yield RunDeps(
            session=session,
            router=router,
            recorder=recorder,
            searcher=searcher,
            fetcher=fetcher,
            now=now,
        )
    finally:
        if fetcher is not None:
            await fetcher.aclose()
        if search_client is not None:
            await search_client.aclose()
        recorder.release()


async def execute_plan(
    request: PlanRequest,
    *,
    session: AsyncSession,
    run_id: str | None = None,
    now: dt.datetime | None = None,
    enable_web: bool = True,
    use_graph: bool = False,
) -> tuple[PlanState, TraceRecorder]:
    """Run the pipeline for one request. Returns the final state and its recorder.

    `use_graph` selects LangGraph over the plain loop. Both are kept and both are tested
    against each other, because "the orchestrator is a thin wiring file" is a claim this
    project makes in writing and a test is how it stays true.
    """
    rid = run_id or f"run_{uuid.uuid4().hex[:12]}"
    tid = f"trace_{uuid.uuid4().hex[:12]}"

    async with run_dependencies(
        session=session, run_id=rid, trace_id=tid, now=now, enable_web=enable_web
    ) as deps:
        # The request digest, not the request. A questionnaire is user data, and a trace is
        # a committed artifact that gets read by reviewers and shipped as a golden trace.
        deps.recorder.run_start(request_digest=digest_value(request.model_dump(mode="json")))
        state = PlanState(run_id=rid, trace_id=tid, request=request)
        try:
            if use_graph:
                from dinewise.agents.orchestrator import build_graph

                raw = await build_graph(deps).ainvoke(state)
                final = PlanState.model_validate(raw) if isinstance(raw, dict) else raw
            else:
                final = await run_plan(state, deps)
        except Exception as exc:
            logger.exception("run %s failed", rid)
            deps.recorder.exception(where="orchestrator", exc=exc)
            final = state.advance(failed=True, failure_reason=f"{type(exc).__name__}: {exc}")
            deps.recorder.run_end(status=RunStatus.FAILED.value)
            return final, deps.recorder

        deps.recorder.run_end(status=_status_of(final).value)
        return final, deps.recorder


def plan_response(
    state: PlanState,
    recorder: TraceRecorder,
    *,
    kb_snapshot_at: dt.datetime | None = None,
) -> PlanResponse:
    """Turn the final state into the API contract.

    Cost is read from the recorder rather than accumulated in state: the recorder already
    sees every model call, and a second running total would be a second thing to keep correct.
    """
    events = recorder.events
    return PlanResponse(
        run_id=state.run_id,
        trace_id=state.trace_id,
        status=_status_of(state),
        request=state.request,
        summary=state.summary,
        picks=state.picks,
        citations=state.bundle.citations if state.bundle else (),
        could_not_verify=state.bundle.could_not_verify if state.bundle else (),
        degradations=state.degradations,
        disclaimer=state.disclaimer,
        cost=recorder.totals(),
        kb_snapshot_at=kb_snapshot_at,
        started_at=events[0].at if events else None,
        finished_at=events[-1].at if events else None,
    )


def _status_of(state: PlanState) -> RunStatus:
    """`DEGRADED` is a distinct outcome from `COMPLETE`, and the difference is surfaced.

    A run that answered without live verification, or on a fallback model, produced a real
    answer - but a reviewer and a diner both deserve to know it was not the full capability.
    Collapsing the two would make the degradation machinery invisible in exactly the runs
    where it fired.
    """
    if state.failed:
        return RunStatus.FAILED
    return RunStatus.DEGRADED if state.degradations else RunStatus.COMPLETE
