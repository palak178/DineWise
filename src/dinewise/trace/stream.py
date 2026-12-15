"""Reading a trace back: incremental paging, SSE, and JSONL replay.

Three readers, one event stream:

1. **`events_since`** — what `GET /api/plan/{run_id}/events?since=N` serves. It reads the
   in-memory sink while the run is live in this process and falls back to the database
   otherwise. That fallback is the whole reason `runs`/`trace_events` are tables rather than a
   process dict: Railway can run more than one replica, and a poll that lands on the replica
   which did not start the run must still return the trace.

2. **`sse_events`** — the same page loop rendered as Server-Sent Events, for API completeness
   and a `curl` demo. The UI deliberately polls instead: Streamlit reruns its whole script on
   every interaction, which fights a long-lived connection, and the trace pane is too
   important to build on the fragile path. Do not wire the UI to this.

3. **`load_trace`** — reads `data/traces/<trace_id>.jsonl` back into validated events. This is
   what eval error analysis opens, and it validates rather than `json.loads`-and-hopes, so a
   trace written by an older schema fails loudly instead of being half-read.

`next_since` is always the seq of the last event handed out, never a count: sequence numbers
are assigned by the recorder and are gap-free, so the cursor and the count agree today — but a
consumer that assumed "count" would break the first time a page is filtered.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Final

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dinewise.db.models import RunRow, TraceEventRow
from dinewise.schemas import RunStatus, TraceEvent, TraceEventPage
from dinewise.trace.recorder import live_recorder

DEFAULT_PAGE_LIMIT: Final[int] = 200
"""Events per page. The UI polls every 500ms, so this is a ceiling against a pathological
trace rather than a number the UI ever reaches."""

TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {RunStatus.COMPLETE, RunStatus.FAILED, RunStatus.DEGRADED}
)
"""Mirrors `ck_runs_status`. `degraded` is terminal and *not* an error: the run produced an
answer with reduced capability, which the UI says out loud."""

_EVENT_ADAPTER: Final[TypeAdapter[TraceEvent]] = TypeAdapter(TraceEvent)


class TraceNotFoundError(LookupError):
    """No such run, in this process or in the database.

    Distinct from "a run with no events yet", which is an empty page: the API answers the first
    with 404 and the second with 200, and conflating them makes a run that is merely slow to
    start look like a run that never existed.
    """


async def events_since(
    run_id: str,
    since: int = 0,
    limit: int = DEFAULT_PAGE_LIMIT,
    *,
    session: AsyncSession | None = None,
) -> TraceEventPage:
    """One page of a trace: events with `seq > since`, in order.

    Live runs are served from the recorder's in-memory sink so a 500ms poll costs no database
    round trip; everything else is served from `trace_events`.
    """
    limit = max(1, limit)
    recorder = live_recorder(run_id)
    if recorder is not None:
        events = recorder.events_after(since, limit)
        next_since = events[-1].seq if events else since
        return TraceEventPage(
            trace_id=recorder.trace_id,
            events=events,
            next_since=next_since,
            # Only complete once the *client* has everything: reporting completion while a tail
            # page is still unread would stop the UI's timer before it rendered the end of the
            # run, which looks exactly like a hung step.
            run_complete=recorder.run_complete and next_since >= recorder.last_seq,
        )

    if session is None:
        raise TraceNotFoundError(
            f"run {run_id!r} is not live in this process and no database session was supplied"
        )
    return await _events_from_db(run_id, since, limit, session=session)


async def _events_from_db(
    run_id: str,
    since: int,
    limit: int,
    *,
    session: AsyncSession,
) -> TraceEventPage:
    run = await session.get(RunRow, run_id)
    if run is None:
        raise TraceNotFoundError(f"run {run_id!r} not found")

    stmt = (
        select(TraceEventRow)
        .where(TraceEventRow.run_id == run_id, TraceEventRow.seq > since)
        .order_by(TraceEventRow.seq)
        .limit(limit)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    events = tuple(_EVENT_ADAPTER.validate_python(row.payload) for row in rows)
    next_since = rows[-1].seq if rows else since
    complete = run.status in TERMINAL_STATUSES
    return TraceEventPage(
        trace_id=run.trace_id,
        events=events,
        next_since=next_since,
        # A page shorter than the limit means the reader has caught up with what is stored, so
        # a terminal run really is finished for this client.
        run_complete=complete and len(rows) < limit,
    )


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


def sse_frame(event: TraceEvent) -> str:
    """One `text/event-stream` frame. `id:` is the seq, so a client can resume with
    `Last-Event-ID` — which is the same cursor `?since=N` uses."""
    payload = json.dumps(event.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return f"id: {event.seq}\nevent: {event.kind}\ndata: {payload}\n\n"


def sse_comment(text: str) -> str:
    """A keepalive. Proxies drop an idle event-stream connection; a comment line is the
    cheapest thing that stops them without the client seeing an event."""
    return f": {text}\n\n"


async def sse_events(
    run_id: str,
    *,
    since: int = 0,
    limit: int = DEFAULT_PAGE_LIMIT,
    session: AsyncSession | None = None,
    poll_interval_s: float = 0.5,
    max_polls: int | None = 1200,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AsyncIterator[str]:
    """Stream a trace as Server-Sent Events until the run completes.

    Exists for API completeness and is demoed with `curl`; the UI polls `events_since`
    instead (see the module docstring). `sleep` is injected so tests can drive the loop
    without waiting, and `max_polls` bounds a connection whose run never finishes — an
    unbounded generator would hold a worker open forever if the orchestrator died.
    """
    cursor = since
    polls = 0
    while True:
        page = await events_since(run_id, cursor, limit, session=session)
        for event in page.events:
            yield sse_frame(event)
        cursor = page.next_since
        if page.run_complete:
            yield f"event: complete\ndata: {json.dumps({'next_since': cursor})}\n\n"
            return
        if not page.events:
            yield sse_comment("keepalive")
        polls += 1
        if max_polls is not None and polls >= max_polls:
            # Honest about why it stopped: a client that sees `timeout` knows to re-open with
            # `?since=cursor`, whereas a silently closed stream looks like a finished run.
            yield f"event: timeout\ndata: {json.dumps({'next_since': cursor})}\n\n"
            return
        await sleep(poll_interval_s)


# ---------------------------------------------------------------------------
# JSONL
# ---------------------------------------------------------------------------


def load_trace(path: str | Path) -> list[TraceEvent]:
    """Read a JSONL trace back into validated events.

    Validation is the point: error analysis counts tool-call sequences out of these files, and
    a line this code cannot parse must stop the analysis rather than quietly lower a
    denominator. The line number is in the error because a 400-line trace is otherwise
    unsearchable.
    """
    file = Path(path)
    events: list[TraceEvent] = []
    with file.open(encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                payload: Any = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{file}:{lineno}: not valid JSON ({exc})") from exc
            try:
                events.append(_EVENT_ADAPTER.validate_python(payload))
            except ValidationError as exc:
                raise ValueError(f"{file}:{lineno}: not a valid trace event ({exc})") from exc
    return events


def assert_total_order(events: Sequence[TraceEvent]) -> None:
    """Raise unless sequence numbers are gap-free and strictly increasing from 1.

    Used by the graders and by `load_trace` callers that are about to assert on a tool-call
    *sequence*: a trace with a hole in it would make a missing tool call indistinguishable
    from a dropped event.
    """
    for index, event in enumerate(events, start=1):
        if event.seq != index:
            raise ValueError(f"trace is not gap-free: expected seq {index}, got {event.seq}")
