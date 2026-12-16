"""`make smoke` — one real end-to-end run, printed for a human to read.

Deliberately not a test. A test asserts and exits; this prints the trace and the answer so a
person can look at them and notice the things no assertion was written for — a summary that
buries an unverified allergy, a researcher that searched for the wrong city, prose that reads
like a brochure. The brief's work loop starts with "read real traces", and this is the thing
that produces one.

Defaults to the canonical case from the brief: **a group of eight, one halal diner, one
gluten-free diner, a thinly-covered neighborhood, on a public holiday.** That request is
designed so the knowledge base cannot answer it: Bayview holds six rows, and no restaurant
publishes Christmas Day hours in December. The correct behaviour is to go to the live web and
then say plainly what could not be confirmed — not to come back with a confident answer.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import sys
from typing import TYPE_CHECKING

from dinewise.agents.run import execute_plan, plan_response
from dinewise.db.engine import session_scope
from dinewise.schemas import (
    ConstraintStatus,
    DecisionEvent,
    DegradationEvent,
    DietaryNeed,
    DietKind,
    DiningStyle,
    ErrorEvent,
    ModelCallEvent,
    PlanRequest,
    PriceBand,
    RunEndEvent,
    Severity,
    StepEndEvent,
    StepStartEvent,
    ToolCallEvent,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dinewise.schemas import PlanResponse, TraceEvent

logger = logging.getLogger(__name__)

__all__ = ["canonical_request", "main"]


def canonical_request(*, when: dt.datetime | None = None) -> PlanRequest:
    """The brief's own example case, verbatim in substance."""
    return PlanRequest(
        neighborhoods=("bayview",),
        party_size=8,
        cuisines=(),
        dietary_needs=(
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
            DietaryNeed(
                kind=DietKind.GLUTEN_FREE,
                severity=Severity.ALLERGY,
                note="coeliac, cross-contamination matters",
            ),
        ),
        budget_min=PriceBand.BUDGET,
        budget_max=PriceBand.MODERATE,
        styles=(DiningStyle.CASUAL,),
        style_notes="We want to all sit at one table - it's my brother's send-off.",
        when=when or dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC),
        max_picks=3,
    )


def _print_trace(events: Sequence[TraceEvent]) -> None:
    print("\n" + "=" * 78)
    print("TRACE")
    print("=" * 78)
    for event in events:
        node = event.node or "-"
        print(f"  [{event.seq:>3}] {node:<11} {event.kind.value:<13} {_detail(event)}")


def _detail(event: TraceEvent) -> str:
    """One line per event, dispatched on type rather than on a string kind.

    `isinstance` rather than comparing `event.kind`: the events are a discriminated union, so
    narrowing by type lets mypy check every field access. Keying off the string compiles
    cleanly and then fails at runtime the first time a field is renamed - and a trace printer
    that crashes is a trace nobody reads.
    """
    if isinstance(event, ModelCallEvent):
        detail = (
            f"{event.model} · {event.latency_ms}ms · "
            f"{event.tokens_in}+{event.tokens_out} tok · ${event.cost_usd:.5f}"
        )
        return detail + (f" (FELL BACK FROM {event.fallback_from})" if event.fallback_from else "")
    if isinstance(event, ToolCallEvent):
        status = "" if event.ok else " [FAILED]"
        return f"{event.tool}({json.dumps(event.args)[:90]}){status} -> {event.result_preview}"
    if isinstance(event, DecisionEvent):
        return f"{event.decision} = {event.chosen} :: {event.because}"
    if isinstance(event, DegradationEvent):
        return f"{event.what_failed} -> {event.consequence}"
    if isinstance(event, ErrorEvent):
        return f"{event.error_type}: {event.message}"
    if isinstance(event, StepEndEvent):
        return f"{event.label} ({event.duration_ms}ms)"
    if isinstance(event, StepStartEvent):
        return event.label
    if isinstance(event, RunEndEvent):
        return f"{event.status} · {event.duration_ms}ms · ${event.total_cost_usd:.5f}"
    return ""


def _print_answer(response: PlanResponse) -> None:
    print("\n" + "=" * 78)
    print("ANSWER")
    print("=" * 78)
    print(f"\nstatus: {response.status.value}")
    print(f"\n{response.summary}\n")

    for pick in response.picks:
        tag = " [fallback]" if pick.is_fallback else ""
        print(f"--- {pick.rank}. {pick.name}{tag} ({pick.neighborhood}) ---")
        print(f"    {pick.website}  |  {pick.phone}")
        print(f"    {pick.why}")
        if pick.hours_note:
            print(f"    hours: {pick.hours_note}")
        for cell in pick.constraints:
            mark = {
                ConstraintStatus.VERIFIED: "OK ",
                ConstraintStatus.INFERRED: "~  ",
                ConstraintStatus.CALL_TO_CONFIRM: "ASK",
                ConstraintStatus.FAILS: "NO ",
            }[cell.status]
            print(f"    [{mark}] {cell.kind.value} ({cell.severity.value}): {cell.detail}")
            if cell.question_to_ask:
                print(f"           ask: {cell.question_to_ask}")
        print()

    if response.could_not_verify:
        print("--- what we could not verify ---")
        for item in response.could_not_verify:
            print(f"    {item.subject} / {item.field}: {item.why}")
            if item.suggested_action:
                print(f"      -> {item.suggested_action}")
        print()

    if response.degradations:
        print("--- degradations ---")
        for degradation in response.degradations:
            print(f"    {degradation.stage}: {degradation.what_failed}")
            print(f"      -> {degradation.consequence}")
        print()

    if response.citations:
        print("--- citations ---")
        for citation in response.citations:
            print(f"    [{citation.id}] {citation.url}")
            print(f'        "{citation.snippet[:160]}"')
        print()

    if response.disclaimer:
        print(f"--- disclaimer ---\n    {response.disclaimer}\n")

    cost = response.cost
    print(
        f"cost: ${cost.total_usd:.5f} · {cost.total_tokens_in} in / "
        f"{cost.total_tokens_out} out · by node: "
        + json.dumps({k: round(v, 5) for k, v in cost.by_node.items()})
    )


async def _amain(args: argparse.Namespace) -> int:
    when = dt.datetime.fromisoformat(args.when) if args.when else None
    request = canonical_request(when=when)
    if args.neighborhood:
        request = request.model_copy(update={"neighborhoods": (args.neighborhood,)})
    if args.no_allergy:
        request = request.model_copy(
            update={
                "dietary_needs": tuple(
                    n for n in request.dietary_needs if n.severity is not Severity.ALLERGY
                )
            }
        )

    print("=" * 78)
    print("REQUEST")
    print("=" * 78)
    print(json.dumps(request.model_dump(mode="json"), indent=2))

    async with session_scope() as session:
        state, recorder = await execute_plan(
            request,
            session=session,
            now=when,
            enable_web=not args.no_web,
            use_graph=args.graph,
        )
        response = plan_response(state, recorder)

    _print_trace(recorder.events)
    _print_answer(response)

    print(f"\ntrace JSONL: {recorder.jsonl_path}")
    return 1 if state.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--when", default=None, help="ISO datetime; default is Christmas Day.")
    parser.add_argument("--neighborhood", default=None, help="Override the neighborhood slug.")
    parser.add_argument("--no-web", action="store_true", help="Knowledge base only.")
    parser.add_argument("--no-allergy", action="store_true", help="Drop the allergy need.")
    parser.add_argument("--graph", action="store_true", help="Run through LangGraph.")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # Quiet the libraries that narrate every request; the trace is the record that matters.
    for noisy in ("httpx", "httpcore", "LiteLLM", "litellm"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
