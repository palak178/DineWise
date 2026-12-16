"""Starting a run in the background and persisting what happened to it.

The API answers `POST /api/plan` with `202` and a run id, then the UI polls. That shape is
forced by the product: a run takes 20-45 seconds and the brief requires the trace to be
visible *while* it happens, which a synchronous request cannot do.

Two things this module exists to get right.

**A run must leave a row before it starts.** `runs` is written at `queued`, before any node
executes. The alternative - write the row at the end - means a poll arriving during the run
gets a 404 that is indistinguishable from a bad run id, and a crashed run leaves no evidence
it was ever attempted. The row is also what makes the API stateless across replicas: Railway
can run more than one, and `GET /api/plan/{run_id}` has to work on the replica that did not
serve the POST.

**A background task owns its own session.** The request-scoped session is closed the moment
the 202 is returned, so reusing it would fail on the first query inside the task, usually as
`Session is already flushing` or a closed-connection error minutes later. Each run opens its
own `session_scope`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from dinewise.agents.run import execute_plan, plan_response
from dinewise.db.engine import session_scope
from dinewise.db.models import KBSnapshotRow, RunRow
from dinewise.schemas import PlanRequest, PlanResponse, RunStatus
from dinewise.trace.recorder import digest_value

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_CONCURRENT_RUNS",
    "active_run_count",
    "create_run",
    "load_run",
    "run_in_background",
    "start_run",
]

MAX_CONCURRENT_RUNS: Final[int] = 4
"""Concurrent in-flight runs per process.

A ceiling rather than a queue: each run holds a database session, an HTTP client and makes
several model calls, so an unbounded accept loop turns a burst into timeouts across every
run at once instead of a clear refusal on the ones over the line. Four is sized for a demo
deployment on a small instance, not for throughput.
"""

_active: set[asyncio.Task[None]] = set()
"""Strong references to running tasks. `asyncio` only holds weak references to tasks, so a
background run with no strong reference anywhere can be garbage-collected mid-flight - which
presents as a run that silently stops after a few events."""


def active_run_count() -> int:
    return len(_active)


async def create_run(
    request: PlanRequest,
    *,
    session: AsyncSession,
    run_id: str | None = None,
    trace_id: str | None = None,
) -> RunRow:
    """Insert the `queued` row and return it. Committed before the run starts.

    `started_at` is set here, at acceptance, rather than when the background task picks the
    row up. Two reasons, and the second is the one that matters:

    * `runs.started_at` is `NOT NULL` and indexed — it is how runs are listed and how a stuck
      queue is noticed. A nullable "has not started yet" would make the index skip exactly the
      rows worth looking at.
    * Queue latency is part of the latency a diner experiences. Dating a run from when a
      worker got to it would report a fast run that nobody received for a minute, and the
      concurrency ceiling in this module exists precisely because that can happen.

    Omitting it raised `NotNullViolationError` on every single `POST /api/plan`. Like the
    `request_digest` width, it was invisible to the contract suite, which runs against a
    session double that enforces no constraints at all.
    """
    rid = run_id or f"run_{uuid.uuid4().hex[:12]}"
    tid = trace_id or f"trace_{uuid.uuid4().hex[:12]}"
    row = RunRow(
        run_id=rid,
        trace_id=tid,
        status=RunStatus.QUEUED.value,
        request=request.model_dump(mode="json"),
        request_digest=digest_value(request.model_dump(mode="json")),
        started_at=dt.datetime.now(dt.UTC),
    )
    session.add(row)
    await session.commit()
    return row


async def load_run(run_id: str, *, session: AsyncSession) -> RunRow | None:
    return await session.get(RunRow, run_id)


async def active_snapshot_at(session: AsyncSession) -> dt.datetime | None:
    """When the loaded knowledge base was built.

    Reported on every response so an answer can be dated. A recommendation without its data
    version cannot be reproduced, and "the hours were right in November" is the single most
    likely true explanation of a wrong answer.
    """
    stmt = (
        select(KBSnapshotRow.snapshot_at)
        .where(KBSnapshotRow.is_active.is_(True))
        .order_by(KBSnapshotRow.snapshot_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def run_in_background(
    request: PlanRequest,
    *,
    run_id: str,
    trace_id: str,
    now: dt.datetime | None = None,
    enable_web: bool = True,
) -> None:
    """Execute one run to completion and persist its outcome.

    Never raises. An exception escaping a background task is logged by the event loop and lost,
    leaving the run row at `queued` forever and the UI polling a run that will never finish.
    So every failure is caught here and written as `failed` with its reason - which is also
    what the UI needs in order to say something true to the person waiting.
    """
    try:
        async with session_scope() as session:
            await _set_status(run_id, RunStatus.RUNNING, session=session)
            state, recorder = await execute_plan(
                request,
                session=session,
                run_id=run_id,
                now=now,
                enable_web=enable_web,
            )
            snapshot_at = await active_snapshot_at(session)
            response = plan_response(state, recorder, kb_snapshot_at=snapshot_at)
            # Flush the trace before the run row, so a client that sees a terminal status can
            # always read the events that produced it. The other order leaves a window where
            # the answer exists and its justification does not.
            await recorder.flush(session)
            await _persist_result(run_id, response, session=session)
    except Exception as exc:  # a background task must not raise
        logger.exception("background run %s failed", run_id)
        await _record_failure(run_id, exc)


def start_run(
    request: PlanRequest,
    *,
    run_id: str,
    trace_id: str,
    now: dt.datetime | None = None,
    enable_web: bool = True,
) -> asyncio.Task[None]:
    """Schedule `run_in_background` and keep a strong reference to the task."""
    task = asyncio.create_task(
        run_in_background(
            request, run_id=run_id, trace_id=trace_id, now=now, enable_web=enable_web
        ),
        name=f"plan:{run_id}",
    )
    _active.add(task)
    task.add_done_callback(_active.discard)
    return task


async def _set_status(run_id: str, status: RunStatus, *, session: AsyncSession) -> None:
    row = await session.get(RunRow, run_id)
    if row is None:  # pragma: no cover - the row is written before the task is scheduled
        logger.error("run %s has no row; the task was scheduled before the insert", run_id)
        return
    row.status = status.value
    await session.commit()


async def _persist_result(run_id: str, response: PlanResponse, *, session: AsyncSession) -> None:
    row = await session.get(RunRow, run_id)
    if row is None:  # pragma: no cover
        logger.error("run %s vanished before its result could be stored", run_id)
        return
    row.status = response.status.value
    row.response = response.model_dump(mode="json")
    row.kb_snapshot_at = response.kb_snapshot_at
    row.cost_usd = response.cost.total_usd
    await session.commit()


async def _record_failure(run_id: str, exc: BaseException) -> None:
    """Write the failure on a *fresh* session.

    The session that raised may be in a broken transaction, so reusing it to record the error
    is how a failure becomes a failure to record a failure, and the run stays `queued`.
    """
    try:
        async with session_scope() as session:
            row = await session.get(RunRow, run_id)
            if row is None:  # pragma: no cover
                return
            row.status = RunStatus.FAILED.value
            row.error = f"{type(exc).__name__}: {exc}"[:2000]
            await session.commit()
    except Exception:  # nothing useful remains if this fails too
        logger.exception("could not record the failure of run %s", run_id)


def stored_response(row: RunRow) -> PlanResponse | None:
    """Parse a persisted response, or None if the run has not produced one.

    Validates rather than returning the raw dict: a response written by an older schema should
    fail loudly here instead of reaching the UI as a half-populated answer.
    """
    payload: Any = row.response
    if payload is None:
        return None
    return PlanResponse.model_validate(payload)
