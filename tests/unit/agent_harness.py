"""Shared fakes for the agent-node suites.

Not a conftest: these are explicit constructors that a test calls and parameterises, and the
node tests read far better when the fake router's scripted responses sit next to the
assertion about what the node did with them.

The principle throughout is that only the *outside* is faked - models, the web, the database -
and everything inside the node runs for real, including the recorder. A node test that stubbed
the recorder would stop testing the thing the brief grades.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from dinewise.agents.state import PlanState, RunDeps
from dinewise.config import Settings
from dinewise.db.models import RestaurantRow
from dinewise.llm.router import (
    BreakerConfig,
    Defaults,
    LLMRouter,
    RoutingConfig,
    Step,
    StepConfig,
    Tier,
)
from dinewise.schemas import DietaryNeed, DietKind, DiningStyle, PlanRequest, Severity
from dinewise.trace.recorder import TraceRecorder

#: Christmas Day, 19:00. The brief's canonical case, used as the default so that the gap logic
#: under test is the interesting one rather than the happy path.
CHRISTMAS = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)
ORDINARY = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)


# ---------------------------------------------------------------------------------------
# Requests and rows
# ---------------------------------------------------------------------------------------


def canonical_request(**overrides: Any) -> PlanRequest:
    """The brief's own example: eight people, one halal diner, one coeliac, thin area, holiday."""
    base: dict[str, Any] = {
        "neighborhoods": ("bayview",),
        "party_size": 8,
        "styles": (DiningStyle.CASUAL,),
        "budget_min": 1,
        "budget_max": 2,
        "when": CHRISTMAS,
        "dietary_needs": (
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
            DietaryNeed(
                kind=DietKind.GLUTEN_FREE,
                severity=Severity.ALLERGY,
                note="coeliac, cross-contamination matters",
            ),
        ),
    }
    base.update(overrides)
    return PlanRequest.model_validate(base)


def row(
    rid: str = "osm:node:1",
    *,
    name: str = "Test Taqueria",
    neighborhood: str = "bayview",
    cuisines: tuple[str, ...] = ("mexican",),
    hours: Any = None,
    dietary: tuple[Any, ...] = (),
    **overrides: Any,
) -> RestaurantRow:
    """A detached `RestaurantRow`, never added to a session.

    Website and phone are always real-looking and always present, because the database refuses
    a row without them and a fixture that could reach the KB must not model one that cannot
    exist.
    """
    built = RestaurantRow(
        id=rid,
        name=name,
        address="1 Test St, San Francisco, CA",
        lat=37.73,
        lon=-122.38,
        neighborhood=neighborhood,
        coverage_tier="thin" if neighborhood == "bayview" else "deep",
        website=f"https://example.invalid/{rid.replace(':', '-')}",
        phone="+14155550123",
        cuisines=list(cuisines),
        style_tags=["casual"],
        hours=hours,
    )
    for key, value in overrides.items():
        setattr(built, key, value)
    built.dietary = list(dietary)  # type: ignore[assignment]
    return built


# ---------------------------------------------------------------------------------------
# Fake model
# ---------------------------------------------------------------------------------------


class FakeResponse:
    """litellm's shape: object attributes, not a dict."""

    def __init__(self, text: str, model: str, tool_calls: list[dict[str, Any]] | None = None):
        self.model = model
        message = type(
            "Msg",
            (),
            {
                "content": text,
                "tool_calls": [
                    type(
                        "Call",
                        (),
                        {
                            "id": c.get("id", f"call_{i}"),
                            "type": "function",
                            "function": type(
                                "Fn",
                                (),
                                {"name": c["name"], "arguments": json.dumps(c.get("args", {}))},
                            )(),
                        },
                    )()
                    for i, c in enumerate(tool_calls or [])
                ]
                or None,
            },
        )()
        self.choices = [type("Choice", (), {"message": message})()]
        self.usage = type(
            "Usage", (), {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        )()


class ScriptedModel:
    """Replies from a script, one entry per call, and records what it was asked.

    A list rather than a mapping keyed on step, because the interesting cases are sequences:
    "the first draft is rejected and the second is accepted" is the writer's retry contract,
    and a step-keyed fake cannot express it.
    """

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.replies:
            raise AssertionError(
                f"the model was called {len(self.calls)} time(s) but the script has run out; "
                "the node asked for more than the test expected"
            )
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(**kwargs)
        if isinstance(reply, str):
            return FakeResponse(reply, str(kwargs.get("model", "fake/model")))
        return reply

    @property
    def prompts(self) -> list[str]:
        """Every message body the node sent, flattened - for asserting what a node was told."""
        return [
            str(m.get("content", ""))
            for call in self.calls
            for m in call.get("messages", [])
            if isinstance(m, dict)
        ]


def tool_reply(name: str, **args: Any) -> FakeResponse:
    """A model turn that calls one tool."""
    return FakeResponse("", "fake/model", tool_calls=[{"name": name, "args": args}])


# ---------------------------------------------------------------------------------------
# Router and deps
# ---------------------------------------------------------------------------------------


def routing_config(**overrides: Any) -> RoutingConfig:
    base: dict[str, Any] = {
        "active_profile": "fake",
        "profiles": {
            "fake": {Tier.SMALL: "fake/small", Tier.MID: "fake/mid", Tier.LARGE: "fake/large"}
        },
        "defaults": Defaults(timeout_s=5, max_retries=0, retry_backoff_s=0.0),
        "circuit_breaker": BreakerConfig(consecutive_failures=99, reset_after_s=1.0),
        "steps": {
            Step.PLANNER: StepConfig(tier=Tier.SMALL, why="t"),
            Step.RESEARCHER: StepConfig(tier=Tier.MID, why="t"),
            Step.VERIFIER: StepConfig(tier=Tier.LARGE, why="t"),
            Step.WRITER: StepConfig(tier=Tier.MID, why="t"),
            Step.JUDGE: StepConfig(tier=Tier.LARGE, why="t"),
            Step.EXTRACTOR: StepConfig(tier=Tier.SMALL, why="t"),
        },
    }
    base.update(overrides)
    return RoutingConfig.model_validate(base)


def fake_router(model: Any, **cfg: Any) -> LLMRouter:
    """A router whose ladder has a single rung, so a scripted failure is a node failure.

    `consecutive_failures=99` keeps the breaker out of the way: these tests are about what a
    node does when a model fails, and a breaker tripping mid-test would be a second variable.
    """
    return LLMRouter(
        routing_config(**cfg),
        Settings(_env_file=None, database_url="postgresql://u:p@h/d", groq_api_key="gsk_test"),  # type: ignore[call-arg]
        completion_fn=model,
        sleeper=lambda _s: _noop(),
    )


async def _noop() -> None:
    return None


class NullSession:
    """Stands in for `AsyncSession` where the node's database calls are patched out.

    Raises on use rather than returning None: a test that forgot to patch `search` or
    `load_rows` should fail loudly at the call, not produce a confusing empty result that looks
    like "the knowledge base has nothing".
    """

    def __getattr__(self, item: str) -> Any:
        raise AssertionError(
            f"the node called session.{item}(); patch the retrieval function instead of "
            "letting a unit test reach for a database"
        )


def recorder(tmp_path: Any, **kwargs: Any) -> TraceRecorder:
    """A real recorder writing into a tmp dir. Never registered globally."""
    return TraceRecorder(
        "run_test",
        "trace_test",
        trace_dir=tmp_path,
        write_jsonl=True,
        register=False,
        **kwargs,
    )


def deps(
    tmp_path: Any,
    model: Any = None,
    *,
    searcher: Any = None,
    fetcher: Any = None,
    now: dt.datetime = CHRISTMAS,
    session: Any = None,
) -> RunDeps:
    return RunDeps(
        session=session if session is not None else NullSession(),  # type: ignore[arg-type]
        router=fake_router(model or ScriptedModel()),
        recorder=recorder(tmp_path),
        searcher=searcher,
        fetcher=fetcher,
        now=now,
    )


def initial_state(request: PlanRequest | None = None, **overrides: Any) -> PlanState:
    state = PlanState(
        request=request or canonical_request(), run_id="run_test", trace_id="trace_test"
    )
    return state.advance(**overrides) if overrides else state


def events_of(rec: TraceRecorder, kind: str) -> list[Any]:
    return [e for e in rec.events if e.kind == kind]


def decisions(rec: TraceRecorder) -> dict[str, str]:
    """Decision → chosen, for asserting what a node concluded."""
    return {e.decision: e.chosen for e in events_of(rec, "decision")}
