"""Trace events.

The brief requires that "every step, tool call and model call is recorded in a trace, so
anyone can follow why the agent did what it did, across every model involved." That makes the
trace a graded deliverable, which is why its schema lives here, under our control, rather
than being whatever an orchestration framework happens to emit.

One artifact, three consumers:

1. The UI trace pane (polled via `/api/plan/{run_id}/events?since=N`).
2. The deterministic graders, which assert tool-call sequences from the trace rather than
   trusting the agent's own account of what it did.
3. Trace-based error analysis — the taxonomy-with-counts loop the brief describes.

Because the graders depend on it, the event schema is append-only and discriminated: adding
a field is fine, renaming one breaks the suite loudly.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class EventKind(StrEnum):
    RUN_START = "run_start"
    RUN_END = "run_end"
    STEP_START = "step_start"
    STEP_END = "step_end"
    MODEL_CALL = "model_call"
    TOOL_CALL = "tool_call"
    DECISION = "decision"
    DEGRADATION = "degradation"
    ERROR = "error"


class _BaseEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: str
    seq: int = Field(ge=0, description="Monotonic within a trace; the UI polls on it.")
    at: dt.datetime
    node: str | None = Field(
        default=None, description="Which agent node emitted this, e.g. 'planner'."
    )


class RunStartEvent(_BaseEvent):
    kind: Literal[EventKind.RUN_START] = EventKind.RUN_START
    request_digest: str = Field(description="Hash of the PlanRequest, for dedup and replay.")
    kb_snapshot_at: dt.datetime | None = None


class RunEndEvent(_BaseEvent):
    kind: Literal[EventKind.RUN_END] = EventKind.RUN_END
    status: str
    duration_ms: int
    total_cost_usd: float = 0.0


class StepStartEvent(_BaseEvent):
    kind: Literal[EventKind.STEP_START] = EventKind.STEP_START
    label: str = Field(description="Human-readable, shown in the UI timeline.")


class StepEndEvent(_BaseEvent):
    kind: Literal[EventKind.STEP_END] = EventKind.STEP_END
    label: str
    duration_ms: int
    summary: str | None = Field(default=None, description="One line on what the step concluded.")


class ModelCallEvent(_BaseEvent):
    """A single LLM call.

    `prompt_hash` rather than the full prompt by default: traces are committed to the repo
    and shown in the UI, and dumping entire prompts makes them unreadable. The hash is enough
    to tie a behaviour change to a prompt change during error analysis, which is the actual
    use case. `prompt_version` names the file the prompt came from.
    """

    kind: Literal[EventKind.MODEL_CALL] = EventKind.MODEL_CALL
    model: str = Field(description="Resolved model id, e.g. the LiteLLM route actually used.")
    purpose: str = Field(description="Which routing-table step this was, e.g. 'verifier'.")
    prompt_version: str | None = None
    prompt_hash: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = Field(default=0, description="The provider call itself.")
    queued_ms: int = Field(
        default=0,
        description="Time between the router being asked for this call and the provider call "
        "starting: ladder construction, and any backoff or rate-limit wait before the attempt "
        "that succeeded. Separate from `latency_ms` because they have different causes and "
        "different fixes, and because a trace that reports only the second cannot explain a "
        "slow request. Run 8 is why it exists - 211 of B-07's 369 seconds fell between two "
        "consecutive events, with no event and no log line to name it.",
    )
    temperature: float | None = None
    attempt: int = Field(default=1, description="1 = first try; >1 means a retry or repair.")
    fallback_from: str | None = Field(
        default=None,
        description="Set when the routing table fell back from a primary model, so model "
        "substitution is visible rather than silent.",
    )
    ok: bool = True
    error: str | None = None


class ToolCallEvent(_BaseEvent):
    """A tool invocation and what came back.

    `result_digest` and `result_preview` rather than the full payload: a fetched menu page is
    tens of kilobytes and would drown the trace. The digest makes cassette replay verifiable;
    the preview is what a human actually reads.
    """

    kind: Literal[EventKind.TOOL_CALL] = EventKind.TOOL_CALL
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    result_digest: str | None = None
    result_preview: str | None = Field(default=None, max_length=1000)
    result_count: int | None = Field(
        default=None, description="For search/retrieval tools, how many results came back."
    )
    latency_ms: int = Field(default=0, description="The call itself.")
    waited_ms: int = Field(
        default=0,
        description="Time this call cost before it could be made - for a fetch, the per-host "
        "politeness delay, a declared Crawl-delay and a first-time robots.txt lookup. Being "
        "polite to a webserver is a real cost of a request, and a trace that reports only the "
        "request makes it look free.",
    )
    ok: bool = True
    error: str | None = None
    from_cassette: bool = Field(
        default=False,
        description="True when replayed from a recorded cassette during evals, so a reader "
        "can never mistake a replayed run for a live one.",
    )


class DecisionEvent(_BaseEvent):
    """A branch point, recorded with its reason.

    This is what makes the trace explanatory rather than merely chronological — in particular
    the escalate-to-web decision, which is the hinge of the whole design.
    """

    kind: Literal[EventKind.DECISION] = EventKind.DECISION
    decision: str = Field(description="e.g. 'escalate_to_web'.")
    chosen: str
    because: str = Field(description="The actual reason, not a restatement of the choice.")
    inputs: dict[str, Any] = Field(default_factory=dict)


class DegradationEvent(_BaseEvent):
    kind: Literal[EventKind.DEGRADATION] = EventKind.DEGRADATION
    stage: str
    what_failed: str
    consequence: str


class ErrorEvent(_BaseEvent):
    kind: Literal[EventKind.ERROR] = EventKind.ERROR
    where: str
    error_type: str
    message: str
    recovered: bool = Field(
        default=False, description="Whether a retry or fallback rescued the run."
    )


TraceEvent = Annotated[
    RunStartEvent
    | RunEndEvent
    | StepStartEvent
    | StepEndEvent
    | ModelCallEvent
    | ToolCallEvent
    | DecisionEvent
    | DegradationEvent
    | ErrorEvent,
    Field(discriminator="kind"),
]


class TraceEventPage(BaseModel):
    """Response from `GET /api/plan/{run_id}/events?since=N`.

    Polled rather than streamed over SSE: Streamlit's rerun model fights long-lived streams,
    and the trace pane is too important to build on the fragile path. An SSE endpoint exists
    alongside this for API completeness.
    """

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    events: tuple[TraceEvent, ...]
    next_since: int
    run_complete: bool
