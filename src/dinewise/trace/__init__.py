"""Trace recording and replay.

`recorder` writes (in-memory sink + append-only JSONL + optional database), `stream` reads
(`?since=N` paging, SSE, JSONL replay). The event *schema* is not here: it lives in
`dinewise.schemas.trace`, frozen, because the graders and the UI depend on its shape.
"""

from dinewise.trace.recorder import (
    DEFAULT_TRACE_DIR,
    TraceRecorder,
    digest_value,
    hash_text,
    live_recorder,
    scrub,
    scrub_text,
)
from dinewise.trace.stream import (
    TraceNotFoundError,
    assert_total_order,
    events_since,
    load_trace,
    sse_events,
)

__all__ = [
    "DEFAULT_TRACE_DIR",
    "TraceNotFoundError",
    "TraceRecorder",
    "assert_total_order",
    "digest_value",
    "events_since",
    "hash_text",
    "live_recorder",
    "load_trace",
    "scrub",
    "scrub_text",
    "sse_events",
]
