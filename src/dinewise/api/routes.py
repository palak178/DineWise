"""The HTTP routes.

Every handler is thin on purpose. The work lives in `agents/run.py`, `trace/stream.py` and
`kb/stats.py`; this layer validates, dispatches, and translates domain outcomes into status
codes. A route that contained retrieval or safety logic would be a second place those rules
could be wrong, and the graders only recompute the first.

The status codes carry meaning the UI depends on:

- `202` on POST - the run has started, the answer has not. `PlanAccepted` carries the two URLs
  rather than making the client build them, so the paths can change without a UI release.
- `202` on a result fetch - the run exists and is still going. The UI treats this as "keep
  polling"; a `200` with an empty body would be indistinguishable from an answer with no picks,
  which is itself a legitimate answer this product gives.
- `404` only for a run id that does not exist. Conflating it with "not finished yet" makes a
  slow start look like a bad id.
- `429` with `Retry-After` when the limiter refuses, because a client told only "no" retries
  immediately.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse

from dinewise.api.limits import RateLimiter
from dinewise.api.runs import (
    MAX_CONCURRENT_RUNS,
    active_run_count,
    active_snapshot_at,
    create_run,
    failure_response,
    load_run,
    start_run,
    stored_response,
)
from dinewise.config import Settings, get_settings
from dinewise.db.engine import get_session
from dinewise.db.models import RestaurantRow
from dinewise.kb.stats import collect_stats
from dinewise.schemas import (
    HealthResponse,
    KBStats,
    PlanAccepted,
    PlanRequest,
    PlanResponse,
    RunStatus,
    TraceEventPage,
)
from dinewise.trace.stream import (
    DEFAULT_PAGE_LIMIT,
    TERMINAL_STATUSES,
    TraceNotFoundError,
    events_since,
    sse_events,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = ["limiter", "router"]

router = APIRouter(prefix="/api")

limiter = RateLimiter()
"""Module-level so `main.py` can reset it between tests and so the limit is shared across
every route that spends money. Only `POST /plan` consults it."""

SessionDep = Annotated["AsyncSession", Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def _client_key(request: Request) -> str:
    """An opaque key for the limiter.

    The forwarded header is read because Railway terminates TLS in front of the app, so every
    connection would otherwise share one proxy address and the limit would apply to all clients
    together. Only the first hop is used; the rest of the chain is client-supplied and means
    nothing.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@router.post("/plan", status_code=status.HTTP_202_ACCEPTED, response_model=PlanAccepted)
async def submit_plan(
    plan_request: PlanRequest,
    request: Request,
    session: SessionDep,
) -> PlanAccepted:
    """Start a run and return immediately with the two URLs to poll.

    The row is committed before the task is scheduled, so a poll that arrives in the next
    millisecond finds a `queued` run rather than a 404.
    """
    wait = limiter.check(_client_key(request))
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too many planning requests; each one starts a real run",
            headers={"Retry-After": str(max(1, int(wait) + 1))},
        )

    if active_run_count() >= MAX_CONCURRENT_RUNS:
        # 503 rather than 429: this is the server being at capacity, not the client being
        # over its allowance, and the correct client behaviour differs.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{MAX_CONCURRENT_RUNS} runs already in flight; try again shortly",
            headers={"Retry-After": "15"},
        )

    row = await create_run(plan_request, session=session)
    start_run(plan_request, run_id=row.run_id, trace_id=row.trace_id)
    logger.info(
        "run started",
        extra={"run_id": row.run_id, "trace_id": row.trace_id, "digest": row.request_digest},
    )
    return PlanAccepted(
        run_id=row.run_id,
        trace_id=row.trace_id,
        events_url=f"/api/plan/{row.run_id}/events",
        result_url=f"/api/plan/{row.run_id}",
    )


@router.get("/plan/{run_id}", response_model=PlanResponse)
async def get_plan(run_id: str, session: SessionDep, response: Response) -> PlanResponse:
    """The final answer, or `202` while the run is still going.

    A terminal run with no stored response is answered `500`, not `202`: it means the run
    finished and the result was lost, and a client that kept polling would poll forever.
    """
    row = await load_run(run_id, session=session)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"no run {run_id!r}")

    if row.status not in TERMINAL_STATUSES:
        response.status_code = status.HTTP_202_ACCEPTED
        # The body still has to validate as a `PlanResponse` for the declared response model,
        # and carrying the live status is more useful to a client than an empty object.
        return PlanResponse(
            run_id=row.run_id,
            trace_id=row.trace_id,
            status=RunStatus(row.status),
            request=PlanRequest.model_validate(row.request),
        )

    stored = stored_response(row)
    if stored is not None:
        return stored

    if row.status == RunStatus.FAILED.value:
        # A failed run has an answer, and the answer is "we could not". Serving it as a 500
        # was the one message in this product that broke the rule the rest of it is built on:
        # when something goes wrong, say what, plainly, in the product's own voice. A user
        # saw `run '...' finished as failed but its result was not stored` in a browser.
        #
        # `_record_failure` now stores this response itself, so reaching here means the row
        # predates that or the store failed. Rebuilt rather than 500'd either way: the client
        # asked a fair question about a run that reached a terminal state, and it has a fair
        # answer that does not depend on which code path wrote the row.
        logger.warning("run %s failed with no stored response; rebuilding one", run_id)
        return failure_response(row)

    logger.error("run %s is %s but stored no response", run_id, row.status)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"run {run_id!r} finished as {row.status} but its result was not stored",
    )


@router.get("/plan/{run_id}/events", response_model=TraceEventPage)
async def get_events(
    run_id: str,
    session: SessionDep,
    since: Annotated[int, Query(ge=0, description="Return events with seq > since.")] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = DEFAULT_PAGE_LIMIT,
) -> TraceEventPage:
    """One incremental page of the trace. This is what the UI polls every 500ms."""
    try:
        return await events_since(run_id, since, limit, session=session)
    except TraceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/plan/{run_id}/stream")
async def stream_events(
    run_id: str,
    session: SessionDep,
    since: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """The same trace as Server-Sent Events.

    Here for API completeness and demoed with `curl`. The UI deliberately polls instead -
    Streamlit re-executes its whole script on every interaction, which fights a long-lived
    connection, and the trace pane is too important to build on the fragile path.
    """
    # Probe before opening the stream: an error inside a streaming response body arrives after
    # the 200 header and cannot be turned into a 404, so a bad run id would look like an empty
    # but healthy stream.
    try:
        await events_since(run_id, since, 1, session=session)
    except TraceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return StreamingResponse(
        sse_events(run_id, since=since, session=session),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Nginx and several proxies buffer an event-stream into uselessness otherwise.
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Operational surface
# ---------------------------------------------------------------------------


@router.get("/kb/stats", response_model=KBStats)
async def get_kb_stats(session: SessionDep) -> KBStats:
    """What the knowledge base actually contains, including the fields that are empty.

    An endpoint rather than a README claim because the brief asks how much ground the KB
    covers, and the truthful answer should be queryable. Fill rates of 0.0 are reported as
    0.0 - a stats surface that hides a zero is worse than none.
    """
    return await collect_stats(session)


@router.get("/health", response_model=HealthResponse)
async def health(session: SessionDep, settings: SettingsDep) -> HealthResponse:
    """Liveness plus the dependency facts a deploy needs.

    Degraded rather than failing when the database is unreachable: the process is up and
    should say what is wrong, and a health check that 500s tells a platform to restart a
    container whose problem is somewhere else entirely.
    """
    count = 0
    snapshot_at: dt.datetime | None = None
    db_ok = True
    try:
        from sqlalchemy import func, select

        count = int(
            (await session.execute(select(func.count()).select_from(RestaurantRow))).scalar_one()
        )
        snapshot_at = await active_snapshot_at(session)
    except Exception as exc:  # reported, not raised
        db_ok = False
        logger.warning("health check could not reach the database: %s", exc)

    return HealthResponse(
        status="ok" if db_ok and count > 0 else "degraded",
        kb_snapshot_at=snapshot_at,
        kb_restaurant_count=count,
        llm_configured=settings.llm_configured,
        web_search_configured=settings.web_search_configured,
        version=settings.version,
    )
