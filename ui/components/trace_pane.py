"""The trace pane.

The brief requires the screen to show the agent's steps and tool calls alongside the final
picks, so this is a first-class feature of the product rather than a debug panel, and it is
built to be *read* — by someone who wants to know why these three restaurants and not three
others.

What that means concretely:

- Every event carries its `EventKind` badge, the step it belongs to, and how long it took.
- A `decision` shows its `because` text prominently. That field is the entire reason the
  trace is explanatory rather than merely chronological, so it is not hidden in an expander.
- A `model_call` shows the resolved model id, tokens and cost, and a loud marker when
  `fallback_from` is set. Silent model substitution is a defect (conventions §6), and the
  only way the UI can hold up its end of that is to show the substitution.
- A `tool_call` shows the tool, a collapsed argument and result digest, and a badge when
  `from_cassette` is true, so a replayed run can never be mistaken for a live one.
- `degradation` and `error` are rendered as callouts, not list items. They are the events a
  reader most needs to not scroll past.

Colours come from Streamlit's markdown colour syntax rather than the newer badge syntax,
because the pinned floor is `streamlit>=1.40` and badges arrived later. Function over fashion.
"""

from __future__ import annotations

import datetime as dt
import html
import json
from collections.abc import Iterable, Sequence
from typing import TypeGuard

import streamlit as st

from dinewise.schemas import (
    CostSummary,
    DecisionEvent,
    DegradationEvent,
    ErrorEvent,
    EventKind,
    ModelCallEvent,
    RunEndEvent,
    RunStartEvent,
    StepEndEvent,
    StepStartEvent,
    ToolCallEvent,
    TraceEvent,
)
from ui.theme import event_row_html, pane_heading

BADGE_TEXT: dict[EventKind, str] = {
    EventKind.RUN_START: "RUN START",
    EventKind.RUN_END: "RUN END",
    EventKind.STEP_START: "STEP ▸",
    EventKind.STEP_END: "STEP ✓",
    EventKind.MODEL_CALL: "MODEL",
    EventKind.TOOL_CALL: "TOOL",
    EventKind.DECISION: "DECISION",
    EventKind.DEGRADATION: "DEGRADED",
    EventKind.ERROR: "ERROR",
}

BADGE_COLOR: dict[EventKind, str] = {
    EventKind.RUN_START: "gray",
    EventKind.RUN_END: "gray",
    EventKind.STEP_START: "blue",
    EventKind.STEP_END: "blue",
    EventKind.MODEL_CALL: "violet",
    EventKind.TOOL_CALL: "green",
    EventKind.DECISION: "orange",
    EventKind.DEGRADATION: "red",
    EventKind.ERROR: "red",
}

ALARMING_KINDS: frozenset[EventKind] = frozenset({EventKind.DEGRADATION, EventKind.ERROR})
"""Rendered as callouts rather than timeline rows. Impossible to miss, by design."""

EMPHASISED_KINDS: frozenset[EventKind] = frozenset(
    {EventKind.STEP_START, EventKind.RUN_START, EventKind.RUN_END}
)
"""Rows that carry the trace's skeleton, set slightly heavier than the rest.

A run is five steps and forty-odd events. Without a visual spine, finding "where did the
researcher start?" means reading every row; with one, the five step boundaries are findable at
a glance and everything else reads as detail hanging off them."""


# ---------------------------------------------------------------------------
# Display values (pure; these are what the tests assert on)
# ---------------------------------------------------------------------------


def badge(kind: EventKind) -> str:
    """Markdown badge for an event kind. Total over `EventKind`, so a new kind fails fast."""
    return f":{BADGE_COLOR[kind]}[**{BADGE_TEXT[kind]}**]"


def trace_origin(events: Sequence[TraceEvent]) -> dt.datetime | None:
    """The run's start time, used as the zero point for elapsed times."""
    return events[0].at if events else None


def elapsed_ms(event: TraceEvent, origin: dt.datetime | None) -> int:
    """Milliseconds from the start of the run to this event."""
    if origin is None:
        return 0
    return int((event.at - origin).total_seconds() * 1000)


def duration_ms(event: TraceEvent) -> int | None:
    """How long this event itself took, where the schema records it."""
    if is_step_end(event) or is_run_end(event):
        return event.duration_ms
    if is_model_call(event) or is_tool_call(event):
        return event.latency_ms
    return None


# ---------------------------------------------------------------------------
# Dispatch on the discriminator, not on the class
# ---------------------------------------------------------------------------
#
# These exist because the trace pane crashed in front of a user with
# `AttributeError: 'RunStartEvent' object has no attribute 'where'` - every `isinstance` branch
# in `headline` missed, so dispatch fell through to the `ErrorEvent` case and read a field the
# event does not have. The same cause zeroed the cost readout at the same time, because
# `running_cost` could not recognise a `ModelCallEvent` either: 45 events on screen, `$0.0000`
# beside them.
#
# Nothing was wrong with the events or with this module. `streamlit run` watches the source
# tree and reloads changed modules, and a reloaded module defines *new class objects*. While
# `src/dinewise/schemas/trace.py` was being edited, events arrived built from the reloaded
# classes while this module - untouched, so never reloaded - still held the originals. The
# object's type is `RunStartEvent` by every name you can print, and `isinstance` against the
# other generation of that class is False.
#
# `TraceEvent` is a discriminated union: `kind` is the tag, the schema already declares it, and
# `isinstance` was a second, redundant, fragile encoding of the same fact. Comparing `kind`
# cannot care which generation of a class an object came from, because `EventKind` is a
# `StrEnum` and compares by value. `TypeGuard` keeps mypy's narrowing, so the renderers below
# are typed exactly as before.
#
# The line `e.kind in ALARMING_KINDS` further down was already doing this. The rest of the file
# simply had not followed it.


def is_run_start(event: TraceEvent) -> TypeGuard[RunStartEvent]:
    return event.kind == EventKind.RUN_START


def is_run_end(event: TraceEvent) -> TypeGuard[RunEndEvent]:
    return event.kind == EventKind.RUN_END


def is_step_start(event: TraceEvent) -> TypeGuard[StepStartEvent]:
    return event.kind == EventKind.STEP_START


def is_step_end(event: TraceEvent) -> TypeGuard[StepEndEvent]:
    return event.kind == EventKind.STEP_END


def is_model_call(event: TraceEvent) -> TypeGuard[ModelCallEvent]:
    return event.kind == EventKind.MODEL_CALL


def is_tool_call(event: TraceEvent) -> TypeGuard[ToolCallEvent]:
    return event.kind == EventKind.TOOL_CALL


def is_decision(event: TraceEvent) -> TypeGuard[DecisionEvent]:
    return event.kind == EventKind.DECISION


def is_degradation(event: TraceEvent) -> TypeGuard[DegradationEvent]:
    return event.kind == EventKind.DEGRADATION


def is_error(event: TraceEvent) -> TypeGuard[ErrorEvent]:
    return event.kind == EventKind.ERROR


def headline(event: TraceEvent) -> str:
    """One-line name for the event, used as the row title."""
    if is_run_start(event):
        return "Run started"
    if is_run_end(event):
        return f"Run finished — {event.status}"
    if is_step_start(event) or is_step_end(event):
        return event.label
    if is_model_call(event):
        return f"{event.purpose} · {event.model}"
    if is_tool_call(event):
        return event.tool
    if is_decision(event):
        return f"{event.decision} → {event.chosen}"
    if is_degradation(event):
        return f"{event.stage}: {event.what_failed}"
    if is_error(event):
        return f"{event.where}: {event.error_type}"
    # Reached only if a new `EventKind` is added without a branch here. Naming the kind beats
    # both a crash and a blank row, and it is how the original defect would have presented if
    # the final branch had never been an unguarded `ErrorEvent` assumption: the fall-through
    # read `event.where` off whatever arrived, which is exactly how a `RunStartEvent` came to be
    # asked for a field it does not have.
    return str(event.kind)


def running_cost(events: Iterable[TraceEvent]) -> CostSummary:
    """Cost and tokens so far, broken down by node.

    Reuses the contract's own `CostSummary` rather than inventing a UI-local total, so the
    running figure in the trace pane and the final figure in `PlanResponse.cost` are the same
    shape and can be compared directly.
    """
    total_usd = 0.0
    tokens_in = 0
    tokens_out = 0
    by_node: dict[str, float] = {}
    for event in events:
        if not is_model_call(event):
            continue
        total_usd += event.cost_usd
        tokens_in += event.tokens_in
        tokens_out += event.tokens_out
        key = event.node or event.purpose
        by_node[key] = round(by_node.get(key, 0.0) + event.cost_usd, 6)
    return CostSummary(
        total_usd=round(total_usd, 6),
        total_tokens_in=tokens_in,
        total_tokens_out=tokens_out,
        by_node=by_node,
    )


def digest_lines(event: ToolCallEvent) -> list[str]:
    """The collapsed argument/result digest for a tool call."""
    lines: list[str] = []
    if event.args:
        lines.append(f"args: {json.dumps(event.args, default=str, sort_keys=True)}")
    if event.result_count is not None:
        lines.append(f"results: {event.result_count}")
    if event.result_digest:
        lines.append(f"digest: {event.result_digest}")
    if event.result_preview:
        lines.append(f"preview: {event.result_preview}")
    if event.error:
        lines.append(f"error: {event.error}")
    return lines


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def timing_text(event: TraceEvent, origin: dt.datetime | None) -> str:
    """The `+1234ms · took 56ms` suffix. Pure, so the format is asserted rather than eyeballed."""
    text = f"+{elapsed_ms(event, origin)}ms"
    took = duration_ms(event)
    if took is not None:
        text += f" · took {took}ms"
    return text


def detail_html(event: TraceEvent) -> str:
    """The sub-line beneath a row's headline, as escaped HTML.

    Returns `""` for kinds that have nothing to add. Separated from rendering and kept pure
    because this is where untrusted strings land: a tool's `result_preview` is text lifted off
    a restaurant's own page, and a model `error` is a provider's message. `_sub` escapes every
    one of them, and the tags around them are the only HTML in the output.
    """
    if is_model_call(event):
        bits = [
            f"<code>{html.escape(event.model)}</code>",
            f"in {event.tokens_in:,} / out {event.tokens_out:,} tok",
            f"${event.cost_usd:.4f}",
        ]
        if event.attempt > 1:
            bits.append(f"attempt {event.attempt}")
        if event.prompt_version:
            bits.append(f"prompt {html.escape(event.prompt_version)}")
        if not event.ok and event.error:
            bits.append(f"failed: {html.escape(event.error)}")
        return _sub(" · ".join(bits))
    if is_tool_call(event):
        # The two flags come first and keep their weight. A replayed call and a failed call are
        # different *kinds* of row, not extra facts about an ordinary one, and the conventions
        # are explicit that a replayed run must never be mistakable for a live one - which a
        # grey clause between a result count and a digest would make it.
        flags = ""
        if event.from_cassette:
            flags += '<span class="dw-flag dw-flag-replay">REPLAYED FROM CASSETTE</span>'
        if not event.ok:
            flags += '<span class="dw-flag dw-flag-failed">FAILED</span>'
        bits = []
        if event.result_count is not None:
            bits.append(f"{event.result_count} result(s)")
        if event.result_digest:
            bits.append(html.escape(event.result_digest))
        if not flags and not bits:
            return ""
        return _sub(flags + " · ".join(bits))
    if is_decision(event):
        # `because` is the entire reason the trace explains rather than merely lists, so it
        # keeps its own tinted block rather than being folded into the dim sub-line.
        return (
            f'<div class="dw-because"><strong>Because:</strong> {html.escape(event.because)}</div>'
        )
    if is_step_end(event) and event.summary:
        return _sub(html.escape(event.summary))
    if is_run_start(event) and event.kb_snapshot_at:
        return _sub(f"KB snapshot {event.kb_snapshot_at:%Y-%m-%d %H:%M %Z}")
    return ""


def _sub(inner_html: str) -> str:
    """Wrap an already-escaped fragment as the dim sub-line."""
    return f'<div class="dw-sub">{inner_html}</div>' if inner_html else ""


def _render_row(event: TraceEvent, origin: dt.datetime | None) -> None:
    # A model substitution is a defect the conventions require the UI to surface, so it stays a
    # full-width callout above its row rather than becoming one more clause in a dim sub-line.
    if is_model_call(event) and event.fallback_from:
        st.error(
            f"**Model substituted.** The routing table fell back from "
            f"`{event.fallback_from}` to `{event.model}` (attempt {event.attempt}). "
            "The answer below was produced by the fallback model.",
            icon="🔀",
        )

    st.markdown(
        event_row_html(
            kind=event.kind,
            badge=BADGE_TEXT[event.kind],
            headline=headline(event),
            meta=timing_text(event, origin),
            node=event.node,
            detail_html=detail_html(event),
            emphasis=event.kind in EMPHASISED_KINDS,
        ),
        unsafe_allow_html=True,
    )

    # Drill-downs are real widgets: `st.json` and `st.code` give copy buttons and folding that
    # a hand-rolled `<pre>` would not, and these are the two places a reviewer digs.
    if is_tool_call(event):
        lines = digest_lines(event)
        if lines:
            with st.expander("arguments and result digest", expanded=False):
                st.code("\n".join(lines), language="text")
    elif is_decision(event) and event.inputs:
        with st.expander("decision inputs", expanded=False):
            st.json(event.inputs)


def render_trace(
    events: Sequence[TraceEvent],
    *,
    run_complete: bool,
    height: int = 620,
    collapsible: bool = False,
) -> None:
    """Draw the whole pane: running totals, then the chronological timeline.

    `collapsible` puts the whole thing inside an expander, for the stacked layout where the
    answer comes first. The brief requires the trace to sit *alongside* the picks rather than
    behind a tab, so two things are deliberate about how it collapses. The headline figures move
    into the **label**, which stays on screen whatever the expander is doing - a run's event
    count, spend and token total are never hidden. And it is open while the run is in flight and
    folds only once the answer has arrived, because watching the agent work is the part of this
    that is a feature rather than a log.
    """
    cost = running_cost(events)
    if collapsible:
        summary = " · ".join(
            (
                f"{len(events)} event(s)",
                f"${cost.total_usd:.4f}",
                f"{cost.total_tokens_in + cost.total_tokens_out:,} tokens",
            )
        )
        with st.expander(f"Agent trace — {summary}", expanded=not run_complete):
            _render_trace_body(events, cost, run_complete=run_complete, height=height)
        return

    st.markdown(
        pane_heading(
            "Agent trace",
            "live" if not run_complete else f"{len(events)} events",
        ),
        unsafe_allow_html=True,
    )
    col_events, col_cost, col_tokens = st.columns(3)
    col_events.metric("Events", len(events))
    col_cost.metric("Cost so far", f"${cost.total_usd:.4f}")
    col_tokens.metric(
        "Tokens",
        f"{cost.total_tokens_in + cost.total_tokens_out:,}",
        help=f"{cost.total_tokens_in:,} in / {cost.total_tokens_out:,} out",
    )
    _render_trace_body(events, cost, run_complete=run_complete, height=height)


def _render_trace_body(
    events: Sequence[TraceEvent],
    cost: CostSummary,
    *,
    run_complete: bool,
    height: int,
) -> None:
    """The timeline itself. Shared by both layouts so neither can drift from the other."""
    if not events:
        st.caption("No events yet.")
        return

    problems = [e for e in events if e.kind in ALARMING_KINDS]
    if problems:
        st.markdown(f":red[**{len(problems)} degradation/error event(s) in this run**]")

    origin = trace_origin(events)
    with st.container(height=height, border=False):
        for event in events:
            if is_degradation(event):
                st.warning(
                    f"**Degraded — {event.stage}** &nbsp; `+{elapsed_ms(event, origin)}ms`\n\n"
                    f"{event.what_failed}\n\n**Consequence:** {event.consequence}",
                    icon="⚠️",
                )
            elif is_error(event):
                recovery = (
                    "Recovered by a retry or fallback." if event.recovered else "**Not recovered.**"
                )
                st.error(
                    f"**Error in {event.where}** &nbsp; `+{elapsed_ms(event, origin)}ms`\n\n"
                    f"`{event.error_type}` {event.message}\n\n{recovery}",
                    icon="⛔",
                )
            else:
                _render_row(event, origin)

    if cost.by_node:
        with st.expander("cost by node", expanded=False):
            st.json({k: f"${v:.4f}" for k, v in cost.by_node.items()})

    if not run_complete:
        st.caption("Polling `/api/plan/{run_id}/events?since=N` every 500ms…")
