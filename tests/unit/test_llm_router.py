"""The routing failure matrix, driven through an injected `completion_fn`.

The brief asks what happens "when a model is slow, down, or wrong." That is a claim about
behaviour under fault, and the only honest way to make it is to inject the fault and assert
the behaviour. Every test here fails a model on purpose; none reaches a provider.

`completion_fn` injection exists for exactly this reason. Mocking `litellm.acompletion` with
`patch` would couple these tests to litellm's call signature, and a signature change would
then look like a routing bug.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest
from pydantic import BaseModel, Field, ValidationError

from dinewise.config import Settings
from dinewise.llm.router import (
    DEFAULT_CONFIG_PATH,
    AllModelsFailed,
    BreakerConfig,
    CircuitBreaker,
    Defaults,
    LLMRouter,
    ModelResult,
    RoutingConfig,
    Step,
    StepConfig,
    Tier,
    _is_rate_limit,
    _retry_after_seconds,
    _without_unsupported_params,
    load_routing_config,
    router_health,
)
from dinewise.llm.structured import (
    StructuredOutputError,
    complete_structured,
    extract_json,
    response_format_for,
)
from dinewise.schemas.trace import EventKind
from tests.unit.agent_harness import recorder

# ---------------------------------------------------------------------------
# Fixtures: a two-model profile so the ladder has somewhere to fall to
# ---------------------------------------------------------------------------


def _settings() -> Settings:
    # `_env_file=None` keeps the developer's real .env out of the test. A test that passes
    # or fails depending on which keys happen to be on the machine blames the wrong thing.
    return Settings(_env_file=None, groq_api_key="gsk_test", gemini_api_key=None)


def _config(**overrides: Any) -> RoutingConfig:
    base: dict[str, Any] = {
        "active_profile": "groq",
        "profiles": {
            "groq": {
                Tier.SMALL: "groq/small-model",
                Tier.MID: "groq/mid-model",
                Tier.LARGE: "groq/large-model",
            }
        },
        "defaults": Defaults(timeout_s=10, max_retries=0, retry_backoff_s=0.0),
        "circuit_breaker": BreakerConfig(consecutive_failures=2, reset_after_s=60.0),
        "steps": {
            Step.PLANNER: StepConfig(tier=Tier.SMALL, why="t", fallback_tiers=[Tier.MID]),
            Step.RESEARCHER: StepConfig(tier=Tier.MID, why="t"),
            Step.VERIFIER: StepConfig(tier=Tier.LARGE, why="t"),
            Step.WRITER: StepConfig(tier=Tier.MID, why="t", fallback_tiers=[Tier.SMALL]),
            Step.JUDGE: StepConfig(tier=Tier.LARGE, why="t"),
            Step.EXTRACTOR: StepConfig(tier=Tier.SMALL, why="t"),
        },
    }
    base.update(overrides)
    return RoutingConfig.model_validate(base)


class _FakeResponse:
    """The shape litellm returns: object attributes, not a dict."""

    def __init__(self, text: str, model: str, tokens_in: int = 10, tokens_out: int = 5):
        self.model = model
        self.choices = [
            type(
                "Choice",
                (),
                {"message": type("Msg", (), {"content": text, "tool_calls": None})()},
            )()
        ]
        self.usage = type(
            "Usage",
            (),
            {
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
            },
        )()


def _router(completion_fn: Any, *, clock: Any = None, **cfg: Any) -> LLMRouter:
    calls: list[float] = [0.0]

    def _clock() -> float:
        calls[0] += 0.1
        return calls[0]

    return LLMRouter(
        _config(**cfg),
        _settings(),
        completion_fn=completion_fn,
        clock=clock or _clock,
        sleeper=lambda _s: asyncio.sleep(0),
        profile_override="groq",
    )


MESSAGES = [{"role": "user", "content": "hello"}]


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def test_each_step_resolves_to_its_configured_tier() -> None:
    r = _router(None)
    assert r.model_for(Step.PLANNER) == "groq/small-model"
    assert r.model_for(Step.RESEARCHER) == "groq/mid-model"
    assert r.model_for(Step.VERIFIER) == "groq/large-model"


def test_model_override_wins_over_the_profile_when_its_key_is_held() -> None:
    cfg = _config()
    steps = dict(cfg.steps)
    steps[Step.JUDGE] = StepConfig(tier=Tier.LARGE, why="t", model_override="groq/pinned")
    r = _router(None, steps=steps)
    assert r.model_for(Step.JUDGE) == "groq/pinned"


def test_model_override_is_ignored_when_no_key_exists_for_its_provider() -> None:
    """A judge pinned to a provider we cannot call must not fail every judge call.

    Falling back to the profile and reporting that the judge now shares a family with the
    writer is strictly more useful than an auth error on every scored dimension.
    """
    cfg = _config()
    steps = dict(cfg.steps)
    steps[Step.JUDGE] = StepConfig(tier=Tier.LARGE, why="t", model_override="anthropic/claude-x")
    r = _router(None, steps=steps)
    assert r.model_for(Step.JUDGE) == "groq/large-model"


def test_judge_differs_from_writer_reports_false_when_they_collapse() -> None:
    """The self-preference-bias guard must not claim protection it does not have."""
    cfg = _config()
    steps = dict(cfg.steps)
    steps[Step.JUDGE] = StepConfig(tier=Tier.MID, why="t")  # same tier as the writer
    r = _router(None, steps=steps)
    assert r.model_for(Step.JUDGE) == r.model_for(Step.WRITER)
    assert r.judge_differs_from_writer() is False


def test_judge_differs_from_writer_reports_true_when_pinned_elsewhere() -> None:
    cfg = _config()
    steps = dict(cfg.steps)
    steps[Step.JUDGE] = StepConfig(tier=Tier.MID, why="t", model_override="groq/other")
    r = _router(None, steps=steps)
    assert r.judge_differs_from_writer() is True


def test_ladder_deduplicates_tiers_that_resolve_to_one_model() -> None:
    """Groq's mid and large are the same id; retrying it must not be logged as a fallback."""
    profiles = {"groq": {Tier.SMALL: "groq/a", Tier.MID: "groq/b", Tier.LARGE: "groq/b"}}
    cfg = _config()
    steps = dict(cfg.steps)
    steps[Step.VERIFIER] = StepConfig(
        tier=Tier.LARGE, why="t", fallback_tiers=[Tier.MID, Tier.SMALL]
    )
    r = _router(None, profiles=profiles, steps=steps)
    plan = r.plan_for(Step.VERIFIER)
    assert [a.model for a in plan] == ["groq/b", "groq/a"]


# ---------------------------------------------------------------------------
# Fault: a model is down
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failing_primary_falls_back_and_reports_what_it_fell_back_from() -> None:
    seen: list[str] = []

    async def fn(**kwargs: Any) -> Any:
        seen.append(kwargs["model"])
        if kwargs["model"] == "groq/mid-model":
            raise RuntimeError("503 service unavailable")
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn)
    result = await r.complete(Step.WRITER, MESSAGES)

    assert result.model == "groq/small-model"
    assert result.fallback_from == "groq/mid-model"
    assert result.attempts == 2
    assert seen == ["groq/mid-model", "groq/small-model"]


@pytest.mark.asyncio
async def test_every_model_failing_raises_with_the_whole_failure_list() -> None:
    async def fn(**kwargs: Any) -> Any:
        raise RuntimeError(f"down: {kwargs['model']}")

    r = _router(fn)
    with pytest.raises(AllModelsFailed) as exc:
        await r.complete(Step.WRITER, MESSAGES)

    assert exc.value.step is Step.WRITER
    assert [f.model for f in exc.value.failures] == ["groq/mid-model", "groq/small-model"]
    # The message must name the models, because this string is what reaches a log.
    assert "groq/mid-model" in str(exc.value)


@pytest.mark.asyncio
async def test_a_step_with_no_fallback_tier_still_raises_rather_than_hanging() -> None:
    async def fn(**kwargs: Any) -> Any:
        raise RuntimeError("down")

    r = _router(fn)
    with pytest.raises(AllModelsFailed):
        await r.complete(Step.RESEARCHER, MESSAGES)


# ---------------------------------------------------------------------------
# Fault: a model is slow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_timeout_is_a_failure_like_any_other_and_falls_back() -> None:
    async def fn(**kwargs: Any) -> Any:
        if kwargs["model"] == "groq/mid-model":
            raise TimeoutError("timed out after 10s")
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn)
    result = await r.complete(Step.WRITER, MESSAGES)
    assert result.model == "groq/small-model"


@pytest.mark.asyncio
async def test_the_configured_timeout_is_passed_to_the_provider() -> None:
    """A timeout that is never sent is a timeout that does not exist."""
    captured: dict[str, Any] = {}

    async def fn(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn)
    await r.complete(Step.WRITER, MESSAGES)
    assert captured["timeout"] == 10


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retries_happen_on_the_same_model_before_the_ladder_advances() -> None:
    seen: list[str] = []

    async def fn(**kwargs: Any) -> Any:
        seen.append(kwargs["model"])
        if len(seen) < 3:
            raise RuntimeError("flaky")
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn, defaults=Defaults(timeout_s=10, max_retries=1, retry_backoff_s=0.0))
    result = await r.complete(Step.WRITER, MESSAGES)

    # mid twice (initial + one retry), then small.
    assert seen == ["groq/mid-model", "groq/mid-model", "groq/small-model"]
    assert result.model == "groq/small-model"
    assert result.attempts == 3


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


def test_breaker_opens_after_the_threshold_and_closes_on_success() -> None:
    now = [0.0]
    b = CircuitBreaker(
        BreakerConfig(consecutive_failures=2, reset_after_s=60.0), clock=lambda: now[0]
    )

    b.record_failure("m")
    assert b.is_open("m") is False  # one failure is not a pattern
    b.record_failure("m")
    assert b.is_open("m") is True

    b.record_success("m")
    assert b.is_open("m") is False


def test_breaker_half_opens_after_the_reset_window() -> None:
    now = [0.0]
    b = CircuitBreaker(
        BreakerConfig(consecutive_failures=1, reset_after_s=60.0), clock=lambda: now[0]
    )
    b.record_failure("m")
    assert b.is_open("m") is True

    now[0] = 61.0
    assert b.is_open("m") is False, "a probe must be allowed once the window has passed"


@pytest.mark.asyncio
async def test_an_open_breaker_skips_the_model_entirely() -> None:
    seen: list[str] = []

    async def fn(**kwargs: Any) -> Any:
        seen.append(kwargs["model"])
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn)
    r.breaker.record_failure("groq/mid-model")
    r.breaker.record_failure("groq/mid-model")

    result = await r.complete(Step.WRITER, MESSAGES)
    assert seen == ["groq/small-model"], "the open model must not be called at all"
    assert result.model == "groq/small-model"


@pytest.mark.asyncio
async def test_when_every_model_is_open_the_router_probes_rather_than_refusing() -> None:
    """Refusing to make a single call is a worse failure than making one that may work.

    The provider, not our in-process counter, is the authority on whether it is back.
    """
    seen: list[str] = []

    async def fn(**kwargs: Any) -> Any:
        seen.append(kwargs["model"])
        return _FakeResponse("ok", kwargs["model"])

    r = _router(fn)
    for model in ("groq/mid-model", "groq/small-model"):
        r.breaker.record_failure(model)
        r.breaker.record_failure(model)

    result = await r.complete(Step.WRITER, MESSAGES)
    assert seen == ["groq/mid-model"]
    assert result.text == "ok"


@pytest.mark.asyncio
async def test_failures_through_complete_feed_the_breaker() -> None:
    async def fn(**kwargs: Any) -> Any:
        raise RuntimeError("down")

    r = _router(fn)
    with pytest.raises(AllModelsFailed):
        await r.complete(Step.WRITER, MESSAGES)

    assert r.breaker.snapshot()["groq/mid-model"] >= 1


# ---------------------------------------------------------------------------
# Usage and cost
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_counts_survive_a_dict_shaped_response() -> None:
    """Providers return dicts as often as objects; cost accounting must not depend on which."""

    async def fn(**kwargs: Any) -> Any:
        return {
            "model": kwargs["model"],
            "choices": [{"message": {"content": "ok", "tool_calls": None}}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 7},
        }

    r = _router(fn)
    result = await r.complete(Step.WRITER, MESSAGES)
    assert (result.tokens_in, result.tokens_out) == (42, 7)
    assert result.text == "ok"


@pytest.mark.asyncio
async def test_a_response_with_no_usage_block_does_not_crash_accounting() -> None:
    async def fn(**kwargs: Any) -> Any:
        return {"model": kwargs["model"], "choices": [{"message": {"content": "ok"}}]}

    r = _router(fn)
    result = await r.complete(Step.WRITER, MESSAGES)
    assert result.tokens_in == 0
    assert result.cost_usd == 0.0


def test_router_health_names_the_profile_and_the_resolved_models() -> None:
    health = router_health(_router(None))
    assert health.profile == "groq"
    assert health.models[Step.WRITER.value] == "groq/mid-model"
    assert health.open_breakers == {}


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def test_a_profile_missing_a_tier_is_rejected_at_load() -> None:
    with pytest.raises(ValueError, match="tier"):
        _config(profiles={"groq": {Tier.SMALL: "groq/a", Tier.MID: "groq/b"}})


def test_an_active_profile_that_does_not_exist_is_rejected_at_load() -> None:
    with pytest.raises(ValueError, match="active_profile"):
        _config(active_profile="nope")


def test_a_misspelled_config_key_is_rejected_rather_than_silently_defaulted() -> None:
    """`extra="forbid"`, learned the hard way.

    While writing these tests I passed `failure_threshold` instead of `consecutive_failures`
    and the breaker silently kept its default of 3, so two tests failed for a reason that had
    nothing to do with the breaker. In `config/models.yaml` the same typo would mean a
    deployment whose breaker is not configured the way the file says it is - and nothing
    would ever say so.
    """
    with pytest.raises(ValueError, match="failure_threshold"):
        _config(circuit_breaker={"failure_threshold": 2})
    with pytest.raises(ValueError, match="timout_s"):
        _config(defaults={"timout_s": 5})


def test_the_committed_models_yaml_still_validates() -> None:
    """Guards the tightening above: `extra="forbid"` must not reject the real file."""
    from dinewise.llm.router import load_routing_config

    cfg = load_routing_config()
    assert cfg.active_profile in cfg.profiles
    assert cfg.embeddings.dim == 384


def test_an_unconfigured_step_is_rejected_at_load() -> None:
    cfg = _config()
    steps = {k: v for k, v in cfg.steps.items() if k is not Step.WRITER}
    with pytest.raises(ValueError, match="writer"):
        _config(steps=steps)


# ---------------------------------------------------------------------------
# Structured output
# ---------------------------------------------------------------------------


class _Plan(BaseModel):
    neighborhoods: list[str]
    budget: int = Field(ge=1)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('Here is the plan:\n{"a": 1}', '{"a": 1}'),
        ('[{"a": 1}]', '[{"a": 1}]'),
        ("no json at all", "no json at all"),
        ("", ""),
    ],
)
def test_extract_json_survives_the_wrappers_models_actually_emit(raw: str, expected: str) -> None:
    assert extract_json(raw) == expected


def test_response_format_carries_the_schema_and_its_name() -> None:
    fmt = response_format_for(_Plan)
    assert fmt["json_schema"]["name"] == "_Plan"
    assert "neighborhoods" in fmt["json_schema"]["schema"]["properties"]


@pytest.mark.asyncio
async def test_structured_output_parses_a_clean_response() -> None:
    async def fn(**kwargs: Any) -> Any:
        return _FakeResponse('{"neighborhoods": ["mission"], "budget": 2}', kwargs["model"])

    plan = await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES)
    assert plan.neighborhoods == ["mission"]


@pytest.mark.asyncio
async def test_structured_output_repairs_once_and_succeeds() -> None:
    calls: list[list[dict[str, Any]]] = []

    async def fn(**kwargs: Any) -> Any:
        calls.append(kwargs["messages"])
        if len(calls) == 1:
            return _FakeResponse("I think the Mission is nice!", kwargs["model"])
        return _FakeResponse('{"neighborhoods": ["mission"], "budget": 2}', kwargs["model"])

    plan = await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES)
    assert plan.budget == 2
    assert len(calls) == 2
    # The repair turn must show the model its own bad output, or it cannot correct it.
    assert any("I think the Mission is nice!" in str(m) for m in calls[1])


@pytest.mark.asyncio
async def test_structured_output_gives_up_after_one_repair() -> None:
    """Bounded on purpose: a model that cannot produce the schema twice will not on the fifth,
    and every retry is latency a user waits through."""
    calls: list[int] = []

    async def fn(**kwargs: Any) -> Any:
        calls.append(1)
        return _FakeResponse("still not json", kwargs["model"])

    with pytest.raises(StructuredOutputError) as exc:
        await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES)

    assert len(calls) == 2, "one attempt plus exactly one repair"
    assert exc.value.raw == "still not json"
    assert "_Plan" in str(exc.value)


@pytest.mark.asyncio
async def test_a_schema_violation_is_repaired_not_just_a_parse_error() -> None:
    """Valid JSON that violates the schema (budget=0 against ge=1) must also trigger repair."""
    calls: list[int] = []

    async def fn(**kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            return _FakeResponse('{"neighborhoods": [], "budget": 0}', kwargs["model"])
        return _FakeResponse('{"neighborhoods": [], "budget": 1}', kwargs["model"])

    plan = await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES)
    assert plan.budget == 1
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_allow_repair_false_fails_immediately() -> None:
    calls: list[int] = []

    async def fn(**kwargs: Any) -> Any:
        calls.append(1)
        return _FakeResponse("nope", kwargs["model"])

    with pytest.raises(StructuredOutputError):
        await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES, allow_repair=False)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_dead_ladder_surfaces_as_structured_output_error_not_all_models_failed() -> None:
    """Callers degrade on one exception type. Leaking two makes every call site handle both."""

    async def fn(**kwargs: Any) -> Any:
        raise RuntimeError("down")

    with pytest.raises(StructuredOutputError):
        await complete_structured(_router(fn), Step.PLANNER, _Plan, MESSAGES)


# ---------------------------------------------------------------------------
# Tool-call wire shape
#
# Regression suite. The researcher's tool loop appended `raw_tool_calls` straight into the
# assistant message it replayed to the provider. That shape is flattened for our own code and
# is not the wire format, so the message went out with no `type` on each call and no `function`
# nesting. Groq rejected it:
#
#   'messages.2' : for 'role:assistant' ... ('messages.2.tool_calls.0.type' : property 'type'
#   is missing)
#
# and the researcher node degraded out after 103 seconds of real tool work. Every
# OpenAI-compatible provider should reject that message; Groq was the one strict enough to.
# ---------------------------------------------------------------------------


def _tool_response(calls: list[dict[str, Any]], *, text: str = "") -> Any:
    """A litellm-shaped response carrying tool calls, as objects rather than dicts."""
    wrapped = [
        type(
            "Call",
            (),
            {
                "id": c.get("id"),
                "type": "function",
                "function": type("Fn", (), {"name": c["name"], "arguments": c["arguments"]})(),
            },
        )()
        for c in calls
    ]
    response = _FakeResponse(text, "groq/llama-3.3-70b-versatile")
    response.choices[0].message.tool_calls = wrapped  # type: ignore[attr-defined]
    return response


def _result_with(calls: tuple[dict[str, Any], ...], text: str = "") -> ModelResult:
    return ModelResult(
        text=text, model="groq/x", step=Step.RESEARCHER, tier=Tier.MID, raw_tool_calls=calls
    )


class TestAssistantTurnWireShape:
    def test_every_tool_call_carries_type_function(self) -> None:
        """The exact field Groq named. Without it the next turn is rejected outright."""
        turn = _result_with(
            ({"id": "call_abc", "name": "web_search", "arguments": '{"query": "halal bayview"}'},)
        ).assistant_turn()
        assert [c["type"] for c in turn["tool_calls"]] == ["function"]

    def test_name_and_arguments_are_nested_under_function(self) -> None:
        turn = _result_with(
            ({"id": "call_abc", "name": "web_search", "arguments": '{"query": "x"}'},)
        ).assistant_turn()
        call = turn["tool_calls"][0]
        assert call["function"] == {"name": "web_search", "arguments": '{"query": "x"}'}
        assert "name" not in call, "the flattened key must not leak onto the wire object"

    def test_arguments_are_a_json_string_even_when_given_a_dict(self) -> None:
        """A provider sends a JSON string; a fake often sends a dict. The wire needs a string
        either way, and `json.loads` on the far side must get back what we meant."""
        turn = _result_with(
            ({"id": "c1", "name": "web_fetch", "arguments": {"url": "https://example.invalid"}},)
        ).assistant_turn()
        arguments = turn["tool_calls"][0]["function"]["arguments"]
        assert isinstance(arguments, str)
        assert json.loads(arguments) == {"url": "https://example.invalid"}

    def test_missing_arguments_become_an_empty_object_not_the_string_none(self) -> None:
        turn = _result_with(
            ({"id": "c1", "name": "web_search", "arguments": None},)
        ).assistant_turn()
        assert json.loads(turn["tool_calls"][0]["function"]["arguments"]) == {}

    def test_a_result_with_no_tool_calls_has_no_tool_calls_key(self) -> None:
        """An assistant message carrying `tool_calls: []` is not the same as one carrying none;
        some providers reject the empty array."""
        turn = _result_with((), text="here are the findings").assistant_turn()
        assert "tool_calls" not in turn
        assert turn == {"role": "assistant", "content": "here are the findings"}

    def test_content_is_a_string_even_when_the_model_sent_nothing(self) -> None:
        assert (
            _result_with(({"id": "c1", "name": "web_search", "arguments": "{}"},)).assistant_turn()[
                "content"
            ]
            == ""
        )

    def test_the_turn_round_trips_through_json(self) -> None:
        """What actually goes over the wire. A non-serialisable value here fails at the HTTP
        layer, which is far from the code that caused it."""
        turn = _result_with(
            ({"id": "c1", "name": "web_search", "arguments": '{"query": "x"}'},)
        ).assistant_turn()
        assert json.loads(json.dumps(turn)) == turn


class TestToolCallIngestion:
    @pytest.mark.asyncio
    async def test_a_providers_tool_call_survives_the_round_trip_to_the_wire(self) -> None:
        """End to end through the router: provider response in, wire-shaped message out."""

        async def fn(**kwargs: Any) -> Any:
            return _tool_response(
                [{"id": "call_xyz", "name": "web_search", "arguments": '{"query": "halal"}'}]
            )

        result = await _router(fn).complete(Step.RESEARCHER, MESSAGES)
        assert result.raw_tool_calls == (
            {"id": "call_xyz", "name": "web_search", "arguments": '{"query": "halal"}'},
        )
        assert result.assistant_turn()["tool_calls"] == [
            {
                "id": "call_xyz",
                "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "halal"}'},
            }
        ]

    @pytest.mark.asyncio
    async def test_an_omitted_id_is_synthesised_so_the_tool_result_can_reference_it(self) -> None:
        """The id ties a `tool` message back to the call it answers. An empty one breaks the
        loop one turn later, which is a much harder failure to read. Assigning it at ingestion
        makes the id the caller reads and the id on the wire the same string by construction."""

        async def fn(**kwargs: Any) -> Any:
            return _tool_response(
                [
                    {"id": None, "name": "web_search", "arguments": "{}"},
                    {"id": None, "name": "web_fetch", "arguments": "{}"},
                ]
            )

        result = await _router(fn).complete(Step.RESEARCHER, MESSAGES)
        ids = [c["id"] for c in result.raw_tool_calls]
        assert ids == ["call_0", "call_1"], "distinct, so two results cannot collide"
        assert [c["id"] for c in result.assistant_turn()["tool_calls"]] == ids


# ---------------------------------------------------------------------------
# Rate limits
#
# A 429 is "slow down", not "down". Both halves of that were wrong on the first live run: the
# fixed 1.5s/3.0s backoff retried three times inside a Groq TPM window that needed tens of
# seconds, and each 429 was recorded as a breaker failure, so three of them opened the breaker
# and excluded a perfectly healthy model from every later step in the run.
# ---------------------------------------------------------------------------


class _ProviderError(Exception):
    """Shaped like a provider error. Named so that the *name* carries no signal - detection
    must come from the status code here, not from the class."""

    def __init__(self, message: str, *, status_code: int = 429, retry_after: Any = None):
        super().__init__(message)
        self.status_code = status_code
        if retry_after is not None:
            self.retry_after = retry_after


class _RateLimitError(_ProviderError):
    """Name carries "RateLimit", which is the other half of the detection."""


# The verbatim shape Groq returns for a tokens-per-minute limit.
GROQ_TPM_MESSAGE = (
    "litellm.RateLimitError: RateLimitError: GroqException - {'error': {'message': "
    "'Rate limit reached for model `llama-3.3-70b-versatile` in organization `org_x` on "
    "tokens per minute (TPM): Limit 8000, Used 7891, Requested 3855. "
    "Please try again in 7.216s.', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}"
)


class TestRateLimitDetection:
    @pytest.mark.parametrize(
        "exc",
        [
            _RateLimitError("throttled"),
            _ProviderError("throttled", status_code=429),
            _ProviderError(GROQ_TPM_MESSAGE),
        ],
    )
    def test_a_throttle_is_recognised(self, exc: Exception) -> None:
        assert _is_rate_limit(exc)

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("connection reset"),
            _ProviderError("server error", status_code=500),
            TimeoutError("timed out"),
        ],
    )
    def test_an_ordinary_failure_is_not_mistaken_for_one(self, exc: Exception) -> None:
        assert not _is_rate_limit(exc)

    def test_the_groq_message_is_parsed_for_the_wait(self) -> None:
        """The only source Groq populates for a TPM limit. Parsing prose is a last resort, and
        the alternative was a fixed backoff that was measurably too short."""
        assert _retry_after_seconds(_ProviderError(GROQ_TPM_MESSAGE)) == pytest.approx(7.216)

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Please try again in 1m2.5s", 62.5),
            ("please try again in 500ms", 0.5),
            ("Try again in 30s.", 30.0),
        ],
    )
    def test_other_wait_shapes_parse(self, message: str, expected: float) -> None:
        assert _retry_after_seconds(_ProviderError(message)) == pytest.approx(expected)

    def test_an_explicit_attribute_wins_over_the_message(self) -> None:
        exc = _ProviderError("Please try again in 7.216s", retry_after=2.0)
        assert _retry_after_seconds(exc) == 2.0

    def test_a_header_is_read_when_there_is_no_attribute(self) -> None:
        exc = _ProviderError("throttled")
        exc.response = type("R", (), {"headers": {"retry-after": "12"}})()  # type: ignore[attr-defined]
        assert _retry_after_seconds(exc) == 12.0

    def test_an_http_date_header_falls_through_rather_than_crashing(self) -> None:
        """`Retry-After` is allowed to be a date. We do not parse those; we must not raise."""
        exc = _ProviderError("throttled")
        exc.response = type(  # type: ignore[attr-defined]
            "R", (), {"headers": {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}}
        )()
        assert _retry_after_seconds(exc) is None

    def test_a_silent_throttle_reports_nothing_rather_than_zero(self) -> None:
        """None means "it did not say" and gets the normal backoff. Zero would mean "retry
        immediately", which against a throttle is the one thing guaranteed to fail again."""
        assert _retry_after_seconds(_RateLimitError("slow down")) is None


class TestRateLimitBehaviour:
    @pytest.mark.asyncio
    async def test_a_throttle_does_not_open_the_breaker(self) -> None:
        """The bug that cost the live run: three 429s on the writer opened the breaker and
        every later step lost the model, although nothing was actually down.

        Every attempt throttles and the call is allowed to fail, so the breaker state is read
        while it is still at its worst. The first version of this test let a later attempt
        succeed, and `record_success` reset the counter - so the assertion held whether or not
        429s were being counted. A mutation check caught that, and it is why the test is
        shaped this way.
        """

        async def fn(**kwargs: Any) -> Any:
            raise _RateLimitError(GROQ_TPM_MESSAGE)

        router = _router(fn, defaults=Defaults(timeout_s=10, max_retries=3, retry_backoff_s=0.0))
        with pytest.raises(AllModelsFailed):
            await router.complete(Step.WRITER, MESSAGES)
        assert router.breaker.snapshot() == {}, "a throttled model is not a failing model"

    @pytest.mark.asyncio
    async def test_a_throttled_model_is_still_available_to_the_next_step(self) -> None:
        """What the breaker bug actually cost: the model was excluded from every *later* step
        in the run, so one throttle on the writer degraded everything after it."""
        throttle = [True]

        async def fn(**kwargs: Any) -> Any:
            if throttle[0]:
                raise _RateLimitError(GROQ_TPM_MESSAGE)
            return _FakeResponse("ok", kwargs["model"])

        router = _router(fn, defaults=Defaults(timeout_s=10, max_retries=3, retry_backoff_s=0.0))
        with pytest.raises(AllModelsFailed):
            await router.complete(Step.WRITER, MESSAGES)

        throttle[0] = False
        result = await router.complete(Step.WRITER, MESSAGES)
        assert result.fallback_from is None, "the primary model was still reachable"

    @pytest.mark.asyncio
    async def test_an_ordinary_failure_still_opens_the_breaker(self) -> None:
        """Mutation guard. If every exception stopped counting, the breaker would never trip
        and a dead provider would add its timeout to every call for the rest of the run."""

        async def fn(**kwargs: Any) -> Any:
            raise RuntimeError("down")

        router = _router(fn)
        with pytest.raises(AllModelsFailed):
            await router.complete(Step.WRITER, MESSAGES)
        assert router.breaker.snapshot(), "a real failure must still be counted"

    @pytest.mark.asyncio
    async def test_the_providers_own_wait_is_honoured_not_the_fixed_backoff(self) -> None:
        slept: list[float] = []

        async def fn(**kwargs: Any) -> Any:
            if not slept:
                raise _RateLimitError(GROQ_TPM_MESSAGE)
            return _FakeResponse("ok", kwargs["model"])

        router = LLMRouter(
            _config(defaults=Defaults(timeout_s=10, max_retries=1, retry_backoff_s=1.5)),
            _settings(),
            completion_fn=fn,
            sleeper=lambda s: slept.append(s) or asyncio.sleep(0),  # type: ignore[func-returns-value]
            profile_override="groq",
        )
        await router.complete(Step.WRITER, MESSAGES)
        assert slept == [pytest.approx(7.466)], (
            "7.216s as the provider asked, plus the boundary margin - not the 1.5s backoff"
        )

    @pytest.mark.asyncio
    async def test_a_wait_longer_than_the_cap_falls_to_the_next_model_instead(self) -> None:
        """Waiting 60s is slower than a fallback on a different provider, and the user is
        waiting for dinner. The ladder is the faster answer."""
        models: list[str] = []
        slept: list[float] = []

        async def fn(**kwargs: Any) -> Any:
            models.append(kwargs["model"])
            if len(models) == 1:
                raise _RateLimitError("Rate limit reached. Please try again in 60s.")
            return _FakeResponse("ok", kwargs["model"])

        router = LLMRouter(
            _config(defaults=Defaults(timeout_s=10, max_retries=2, retry_backoff_s=0.0)),
            _settings(),
            completion_fn=fn,
            sleeper=lambda s: slept.append(s) or asyncio.sleep(0),  # type: ignore[func-returns-value]
            profile_override="groq",
        )
        result = await router.complete(Step.WRITER, MESSAGES)
        assert len(models) == 2, "abandoned the throttled model after one attempt"
        assert models[0] != models[1], "and moved down the ladder rather than retrying"
        assert slept == [], "no time spent waiting for a window we refused to wait for"
        assert result.fallback_from == models[0]


# ---------------------------------------------------------------------------
# The cross-provider last rung
# ---------------------------------------------------------------------------


_TWO_PROFILES: dict[str, Any] = {
    "groq": {
        Tier.SMALL: "groq/small-model",
        Tier.MID: "groq/mid-model",
        Tier.LARGE: "groq/mid-model",  # as on the real account: mid and large collapse
    },
    "gemini": {
        Tier.SMALL: "gemini/small-model",
        Tier.MID: "gemini/mid-model",
        Tier.LARGE: "gemini/large-model",
    },
}


def _cross_router(completion_fn: Any, *, gemini_key: str | None = "AI_test") -> LLMRouter:
    return LLMRouter(
        _config(profiles=_TWO_PROFILES, cross_provider_fallback="gemini"),
        Settings(_env_file=None, groq_api_key="gsk_test", gemini_api_key=gemini_key),
        completion_fn=completion_fn,
        clock=lambda: 0.0,
        sleeper=lambda _s: asyncio.sleep(0),
        profile_override="groq",
    )


class TestTheCrossProviderFallback:
    """A ladder confined to one account is not a fallback ladder.

    The real failure: a per-organisation 8,000 TPM limit on the Groq account took out every
    tier simultaneously, and because `mid` and `large` are the same id there, the in-profile
    ladder had one real rung. The trace recorded a fallback that never had an independent
    chance of succeeding, which is the kind of resilience that reads as present and is not.
    """

    def test_the_other_vendor_is_the_last_rung_not_the_first(self) -> None:
        """Order matters: Gemini measured 4-34s against Groq's 0.3-1.2s, so promoting it
        would pay that latency on every call to insure against a rare one."""
        plan = _cross_router(lambda **_k: None).plan_for(Step.WRITER)
        assert [a.model for a in plan] == [
            "groq/mid-model",
            "groq/small-model",
            "gemini/mid-model",
            "gemini/small-model",
        ]

    def test_it_asks_the_other_vendor_for_the_primary_tier_first(self) -> None:
        """The first provider being unavailable says nothing about how hard the task is, so
        the *first* rung over there is the step's own tier, not the bottom of the ladder."""
        plan = _cross_router(lambda **_k: None).plan_for(Step.VERIFIER)
        gemini = [a.model for a in plan if a.model.startswith("gemini/")]
        assert gemini[0] == "gemini/large-model"

    def test_it_walks_the_other_vendors_tiers_rather_than_stopping_at_one(self) -> None:
        """The single-rung version could not reach a working model.

        On 17 December Gemini's `mid` was returning 429 on every call while its `small`
        answered normally and handled tool calls correctly, and Groq had spent its hundred
        requests for the day. The only working model in the whole configuration sat on the one
        tier this ladder did not try, and twelve eval cases needing a live researcher stayed
        unmeasured because of it. An outage justifies asking for the same tier; a per-model
        quota does not, and quota is what actually happens.
        """
        plan = _cross_router(lambda **_k: None).plan_for(Step.WRITER)
        gemini = [a.model for a in plan if a.model.startswith("gemini/")]
        assert gemini == ["gemini/mid-model", "gemini/small-model"]
        assert all(a.is_fallback for a in plan if a.model.startswith("gemini/"))

    def test_the_committed_config_can_actually_reach_the_working_gemini_model(self) -> None:
        """Against `config/models.yaml` rather than a fixture, because the claim that matters
        is about the shipped configuration. The researcher is the step that was stuck: its
        ladder has to arrive at `gemini-3.5-flash-lite`, the one id on that account answering
        on 17 December, or the twelve live-web eval cases cannot run at all."""
        committed = load_routing_config()
        assert committed.cross_provider_fallback == "gemini"
        reachable = [
            committed.resolve("gemini", tier) for tier in committed.ladder(Step.RESEARCHER)
        ]
        assert "gemini/gemini-3.5-flash-lite" in reachable, (
            f"the researcher's cross-provider ladder reaches only {reachable}"
        )

    def test_a_repeated_id_is_not_a_repeated_rung(self) -> None:
        """Groq's `mid` and `large` resolve to the same model, and a duplicate rung is a
        second wait for the same refusal."""
        plan = _cross_router(lambda **_k: None).plan_for(Step.WRITER)
        models = [a.model for a in plan]
        assert len(models) == len(set(models))

    def test_it_is_skipped_when_no_key_for_the_other_vendor_is_configured(self) -> None:
        """A rung that can only fail with an auth error is worse than no rung: it costs a
        timeout and writes a degradation into the trace that misdescribes what happened."""
        plan = _cross_router(lambda **_k: None, gemini_key=None).plan_for(Step.WRITER)
        assert [a.model for a in plan] == ["groq/mid-model", "groq/small-model"]

    def test_it_is_marked_as_a_fallback_so_the_trace_says_so(self) -> None:
        plan = _cross_router(lambda **_k: None).plan_for(Step.RESEARCHER)
        assert plan[-1].model == "gemini/mid-model"
        assert plan[-1].is_fallback is True

    @pytest.mark.asyncio
    async def test_a_rate_limit_on_every_groq_model_is_answered_by_gemini(self) -> None:
        """The end-to-end property, and the one that actually unblocked the eval run."""
        seen: list[str] = []

        async def _completion(**kwargs: Any) -> Any:
            model = kwargs["model"]
            seen.append(model)
            if model.startswith("groq/"):
                raise _RateLimitError("Limit 8000, Used 7488, Requested 3904")
            return _FakeResponse('{"ok": true}', model)

        router = _cross_router(_completion)
        result = await router.complete(Step.WRITER, MESSAGES)
        assert result.model == "gemini/mid-model"
        assert seen == ["groq/mid-model", "groq/small-model", "gemini/mid-model"]

    def test_a_fallback_profile_that_does_not_exist_is_refused_at_load(self) -> None:
        with pytest.raises(ValidationError, match="not among"):
            _config(cross_provider_fallback="does-not-exist")

    def test_falling_back_to_the_same_account_is_refused_at_load(self) -> None:
        """The whole point is an independent quota. A self-referential fallback would read as
        resilience in the config file while providing none."""
        with pytest.raises(ValidationError, match="not a fallback"):
            _config(cross_provider_fallback="groq")

    def test_the_committed_config_names_a_different_vendor(self) -> None:
        """`config/models.yaml` is the thing that actually runs, and a test on a hand-built
        config says nothing about it."""
        committed = load_routing_config()
        assert committed.cross_provider_fallback is not None
        assert committed.cross_provider_fallback != committed.active_profile


class TestADailyCapCountsAsDown:
    """A 429 is normally "slow down". A daily cap is not, and telling them apart matters.

    Found by a real eval run. Groq's `gpt-oss-120b` hit its requests-per-day limit - "try again
    in 14m24s", 100 of 100 used - and because that still arrives as a 429, the breaker stayed
    shut. Every later call re-probed a model that was finished until midnight, paying three
    futile attempts before falling to the next rung, on every step of every case.

    The fix must not undo the earlier one in the other direction: an ordinary short throttle
    still has to leave the breaker closed, or three slow moments blacklist a healthy model for
    the rest of the run. Both halves are asserted here.
    """

    @pytest.mark.asyncio
    async def test_a_short_throttle_leaves_the_breaker_closed(self) -> None:
        async def _completion(**kwargs: Any) -> Any:
            if kwargs["model"] == "groq/mid-model":
                raise _RateLimitError("slow down. Please try again in 2s.")
            return _FakeResponse('{"ok": true}', kwargs["model"])

        router = _router(_completion)
        await router.complete(Step.WRITER, MESSAGES)
        assert not router.breaker.is_open("groq/mid-model"), (
            "a two-second throttle is slowness, not an outage"
        )

    @pytest.mark.asyncio
    async def test_a_daily_cap_opens_the_breaker(self) -> None:
        """One failure per call, not per attempt: an over-cap throttle abandons the model
        immediately rather than retrying it, which is right. So the breaker opens after
        `consecutive_failures` *calls* - two under this test config, three in production.
        Before the fix it never opened at all, however many calls were made."""

        async def _completion(**kwargs: Any) -> Any:
            if kwargs["model"] == "groq/mid-model":
                raise _RateLimitError(
                    "Rate limit reached on requests per day (RPD): Limit 100, Used 100, "
                    "Requested 1. Please try again in 14m24s."
                )
            return _FakeResponse('{"ok": true}', kwargs["model"])

        router = _router(_completion)
        threshold = router._config.circuit_breaker.consecutive_failures
        for _ in range(threshold):
            await router.complete(Step.WRITER, MESSAGES)
        assert router.breaker.is_open("groq/mid-model")

    @pytest.mark.asyncio
    async def test_a_later_call_skips_the_capped_model_entirely(self) -> None:
        """The point of the fix: once learned, the capped model stops being re-probed.

        Measured in wasted round trips, which is what the real run was paying - one futile
        request to a model finished until midnight, on every step of every case.
        """
        seen: list[str] = []

        async def _completion(**kwargs: Any) -> Any:
            seen.append(kwargs["model"])
            if kwargs["model"] == "groq/mid-model":
                raise _RateLimitError("requests per day (RPD). Please try again in 14m24s.")
            return _FakeResponse('{"ok": true}', kwargs["model"])

        router = _router(_completion)
        for _ in range(router._config.circuit_breaker.consecutive_failures):
            await router.complete(Step.WRITER, MESSAGES)
        settled = len(seen)
        await router.complete(Step.WRITER, MESSAGES)
        assert seen[settled:] == ["groq/small-model"], (
            "the capped model was probed again after the breaker had opened"
        )

    def test_a_throttle_with_no_stated_duration_is_not_treated_as_an_outage(self) -> None:
        """Guessing that an undated throttle is long would blacklist a model on no evidence."""
        router = _router(lambda **_k: None)
        assert not router._throttled_beyond_the_run(_RateLimitError("throttled"))

    def test_the_threshold_is_the_same_number_used_to_abandon_the_model(self) -> None:
        """Two different notions of "too long to wait" would eventually disagree, and the
        disagreement would be a model that is abandoned but still probed."""
        router = _router(lambda **_k: None)
        cap = router._config.defaults.rate_limit_max_wait_s
        assert not router._throttled_beyond_the_run(_RateLimitError(f"try again in {cap - 1:.0f}s"))
        assert router._throttled_beyond_the_run(_RateLimitError(f"try again in {cap + 1:.0f}s"))


class TestTheRungThatCouldOnlyFail:
    """The cross-provider fallback was unreachable in practice, and the eval run proved it.

    Groq's `gpt-oss-120b` hit its hundred-request daily cap partway through the 46-case run.
    Every call that fell through to the Gemini rung behind it then raised
    `UnsupportedParamsError: gemini does not support parameters: ['temperature']`, so the
    researcher node died outright on classes C and D - nine cases recorded "no web_search
    call in the trace" and `calls_web_search` scored 2/11. A fallback that cannot succeed is
    worse than no fallback: it buys a timeout and writes a misleading degradation.

    Gemini 3.x flash pins its own sampling temperature because it is a thinking model. That
    is a fact about the provider, not a LiteLLM quirk, and the test below asserts it against
    LiteLLM's own capability table rather than against a hardcoded expectation.
    """

    def test_the_configured_gemini_model_really_does_refuse_temperature(self) -> None:
        """Anchors every test in this class to reality. If Google starts accepting the
        parameter, this fails and the rest of the class is revealed as testing nothing."""
        import litellm

        supported = litellm.get_supported_openai_params("gemini/gemini-3.6-flash")
        assert supported is not None
        assert "temperature" not in supported
        assert "response_format" in supported, "structured output must still be available"

    def test_temperature_is_dropped_for_a_model_that_refuses_it(self) -> None:
        sent = _without_unsupported_params(
            {
                "model": "gemini/gemini-3.6-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.0,
                "timeout": 30,
            }
        )
        assert "temperature" not in sent

    def test_litellm_level_parameters_are_never_dropped(self) -> None:
        """The filter is deny-by-default, so these have to be listed explicitly. Silently
        dropping `messages` would be a spectacular bug and this is the test that catches it."""
        kwargs = {
            "model": "gemini/gemini-3.6-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "timeout": 30,
            "metadata": {"dinewise_step": "researcher"},
        }
        assert _without_unsupported_params(dict(kwargs)) == kwargs

    def test_structured_output_and_tools_are_never_dropped(self) -> None:
        """The reason this is not `litellm.drop_params = True`.

        That global would strip `response_format` from any model that did not advertise it,
        turning a loud structured-output failure into unstructured prose that
        `llm/structured.py` would then try to repair - a clear failure converted into a quiet
        wrong answer. Here the call fails instead and the ladder moves to the next model.
        """
        import litellm

        # Two different models, because the first draft of this test used one that supports
        # both parameters and so passed no matter what the filter did - a mutant that made
        # the load-bearing set droppable survived it. The guards below are what stop that
        # happening again if LiteLLM's capability table moves.
        no_schema = "cohere/command"
        no_tools = "perplexity/sonar"
        assert "response_format" not in (litellm.get_supported_openai_params(no_schema) or [])
        assert "tools" not in (litellm.get_supported_openai_params(no_tools) or [])

        sent = _without_unsupported_params(
            {
                "model": no_schema,
                "messages": [{"role": "user", "content": "hi"}],
                "response_format": {"type": "json_object"},
            }
        )
        assert sent["response_format"] == {"type": "json_object"}

        sent = _without_unsupported_params(
            {
                "model": no_tools,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function"}],
            }
        )
        assert sent["tools"] == [{"type": "function"}]

    def test_nothing_is_dropped_for_a_model_that_accepts_everything(self) -> None:
        """The failing half. A filter that stripped temperature everywhere would make every
        run non-reproducible, which is worse than the bug it fixes."""
        kwargs = {
            "model": "groq/openai/gpt-oss-120b",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.0,
            "max_tokens": 100,
        }
        assert _without_unsupported_params(dict(kwargs)) == kwargs

    def test_an_unrecognised_model_is_sent_everything(self) -> None:
        """No capability table means no authority to drop. The provider decides, which is
        what happened before this function existed."""
        kwargs = {
            "model": "some-vendor/not-a-real-model",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.0,
        }
        assert _without_unsupported_params(dict(kwargs)) == kwargs

    async def test_the_filter_sits_between_the_router_and_the_wire(self) -> None:
        """The wiring test, and the one that caught the gap in this class's first draft.

        Asserting the filter's behaviour in isolation proves nothing about whether `_invoke`
        calls it - a mutant that reverted the wire call to the unfiltered kwargs survived
        every other test here. So this drives a real `complete()` through a profile whose
        models refuse `temperature` and inspects what the fake actually received.

        It also pins the seam: `call_kwargs` keeps describing what the step asked for, and
        only the wire call is filtered. Collapsing the two would lose the intent that belongs
        in the trace.
        """
        seen: list[dict[str, Any]] = []

        async def _completion(**kwargs: Any) -> Any:
            seen.append(kwargs)
            return _FakeResponse('{"ok": true}', kwargs["model"])

        gemini = "gemini/gemini-3.6-flash"
        router = LLMRouter(
            _config(
                active_profile="gemini",
                profiles={
                    "gemini": {Tier.SMALL: gemini, Tier.MID: gemini, Tier.LARGE: gemini},
                },
            ),
            _settings(),
            completion_fn=_completion,
            sleeper=lambda _s: asyncio.sleep(0),
            profile_override="gemini",
        )
        await router.complete(Step.WRITER, MESSAGES)

        assert len(seen) == 1
        assert "temperature" not in seen[0], "the unsupported parameter reached the wire"
        assert seen[0]["messages"] == MESSAGES, "the filter ate the messages"
        assert "temperature" in router.call_kwargs(Step.WRITER, Tier.MID), (
            "the step's intent should survive in the public description of the call"
        )


class TestTheProviderTimeoutFloor:
    """A step timeout tuned for a sub-second model is wrong for the rung behind it.

    Found mid-run. Groq's 200,000 tokens-per-day cap was reached partway through the full
    47-case suite, every call fell through to the Gemini rung, and the writer - whose step
    timeout is 45s - began timing out at 45s and retrying. The probe table at the top of
    `config/models.yaml` had already recorded `gemini-3.6-flash OK 24.8s` **on a trivial
    prompt**; nobody had derived the timeout from it. So the fallback built to survive an
    outage became a slower way to fail the same run.
    """

    def test_the_floor_raises_a_timeout_that_is_too_tight(self) -> None:
        router = _router(None, provider_timeout_floor_s={"gemini": 150})
        assert router._timeout_for("gemini/gemini-3.6-flash", 45.0) == 150.0

    def test_a_provider_with_no_floor_is_untouched(self) -> None:
        """The fast path must stay fast. A global increase would hide a genuinely hung Groq
        call behind two and a half minutes of patience."""
        router = _router(None, provider_timeout_floor_s={"gemini": 150})
        assert router._timeout_for("groq/openai/gpt-oss-120b", 45.0) == 45.0

    def test_it_is_a_floor_and_not_an_override(self) -> None:
        """The researcher deliberately allows 90s for its multi-turn tool loop, and the
        researcher knows more about its own needs than the floor does. A floor only
        guarantees nobody gets *less* time than measured; an override would have quietly
        shortened the one step that needs the most."""
        router = _router(None, provider_timeout_floor_s={"gemini": 60})
        assert router._timeout_for("gemini/gemini-3.6-flash", 90.0) == 90.0

    def test_no_floors_configured_changes_nothing(self) -> None:
        router = _router(None)
        assert router._timeout_for("gemini/gemini-3.6-flash", 45.0) == 45.0

    def test_the_floor_reaches_the_wire(self) -> None:
        """The wiring, not just the arithmetic - the same gap that let a mutant through on
        the parameter filter."""
        gemini = "gemini/gemini-3.6-flash"
        router = LLMRouter(
            _config(
                active_profile="gemini",
                profiles={"gemini": {Tier.SMALL: gemini, Tier.MID: gemini, Tier.LARGE: gemini}},
                provider_timeout_floor_s={"gemini": 150},
            ),
            _settings(),
            completion_fn=lambda **_k: None,
            profile_override="gemini",
        )
        assert router.call_kwargs(Step.WRITER, Tier.MID)["timeout"] == 150.0

    def test_the_shipped_config_gives_gemini_more_than_its_measured_latency(self) -> None:
        """Binds the test to the real file. The probe says 24.8s on a trivial prompt, so a
        floor at or below that would be no floor at all."""
        config = load_routing_config()
        assert config.provider_timeout_floor_s.get("gemini", 0) > 24.8


class TestTheProviderTemperaturePin:
    """A parameter can be supported and still reject the value you send.

    Found by probing the real Bedrock endpoint through this gateway rather than through curl,
    which is the only reason it was found before an eval run rather than during one. Every
    Claude 5 model accepts `temperature=1` and nothing else, so the planner at 0.0 and the
    writer at 0.3 both failed - and failed *client-side*, before the request was sent, so all
    three Bedrock rungs died instantly and the ladder fell through to Gemini for a reason that
    had nothing to do with Bedrock being unavailable. A trace of that run would have read as a
    Bedrock outage.

    `_without_unsupported_params` cannot catch this and is not broken for failing to: it asks
    LiteLLM whether the model supports `temperature`, and the honest answer for Claude 5 is
    yes. Supported-but-value-constrained is a third state, and it needed its own declaration.
    """

    def test_the_pin_overrides_the_step_temperature(self) -> None:
        router = _router(None, provider_fixed_temperature={"bedrock": 1.0})
        assert router._temperature_for("bedrock/us.anthropic.claude-haiku-5-5", 0.0) == 1.0

    def test_it_overrides_rather_than_floors(self) -> None:
        """The deliberate opposite of `_timeout_for`. More time is never wrong, so a timeout
        negotiates; Claude 5 accepts exactly one value, so there is nothing to negotiate. The
        writer asks for 0.3 and must still be given 1.0, where a floor would have left 0.3 in
        place and failed the call."""
        router = _router(None, provider_fixed_temperature={"bedrock": 1.0})
        assert router._temperature_for("bedrock/us.anthropic.claude-opus-5-5", 0.3) == 1.0

    def test_a_provider_without_a_pin_keeps_its_temperature(self) -> None:
        """Determinism is still the default everywhere it is actually available. The pin must
        not become a global surrender of temperature control."""
        router = _router(None, provider_fixed_temperature={"bedrock": 1.0})
        assert router._temperature_for("groq/openai/gpt-oss-120b", 0.0) == 0.0

    def test_no_pins_configured_changes_nothing(self) -> None:
        router = _router(None)
        assert router._temperature_for("bedrock/us.anthropic.claude-haiku-5-5", 0.0) == 0.0

    def test_the_pin_reaches_the_wire(self) -> None:
        """The arithmetic being right is not the same claim as the value reaching LiteLLM -
        the exact gap that let a mutant survive on the parameter filter."""
        haiku = "bedrock/us.anthropic.claude-haiku-5-5"
        router = LLMRouter(
            _config(
                active_profile="bedrock",
                profiles={"bedrock": {Tier.SMALL: haiku, Tier.MID: haiku, Tier.LARGE: haiku}},
                provider_fixed_temperature={"bedrock": 1.0},
            ),
            _settings(),
            completion_fn=lambda **_k: None,
            profile_override="bedrock",
        )
        # The writer is the sharp case: it is the one step that deliberately asks for a
        # non-zero temperature, so it would fail even if the defaults were left alone.
        assert router.call_kwargs(Step.WRITER, Tier.MID)["temperature"] == 1.0

    def test_the_shipped_config_pins_the_value_bedrock_actually_accepts(self) -> None:
        """Binds the test to the real file, and to the measurement. `1.0` is not a tuning
        choice - it is the only value the probe accepted, so any other value here is a bug
        rather than a preference."""
        config = load_routing_config()
        assert config.provider_fixed_temperature.get("bedrock") == 1.0


class TestTheRoutingTableIsReadOncePerProcess:
    """The same outage happened twice, and the second time the guard against it was already in.

    `api/main.py` validates this file at boot and refuses to start if it will not load. That
    was added after `provider_timeout_floor_s` went into the YAML while a uvicorn predating it
    was still serving: the live process held a `RoutingConfig` that forbade the new key, so
    every request died on `Extra inputs are not permitted` for a file that was valid on disk.

    It happened again on 2026-12-16 with `provider_fixed_temperature`, boot check and all,
    because `LLMRouter.__init__` re-read the file on every router construction. Validating at
    boot something that is re-read per request proves only that it loaded at boot. These tests
    pin the property the boot check actually depends on.
    """

    def test_the_file_is_not_re_read_after_the_first_load(self, tmp_path: Any) -> None:
        """The decisive one: edit the file under a running process and nothing changes until
        something clears the cache. That is what makes the boot check authoritative."""
        path = tmp_path / "models.yaml"
        source = pathlib.Path(DEFAULT_CONFIG_PATH).read_text(encoding="utf-8")
        path.write_text(source, encoding="utf-8")

        load_routing_config.cache_clear()
        first = load_routing_config(path)

        # The shape of the real incident: a key the in-process schema does not know.
        path.write_text(source + "\na_key_this_code_has_never_heard_of: 1\n", encoding="utf-8")
        second = load_routing_config(path)

        assert second is first, "a mid-life edit reached a running process"

    def test_clearing_the_cache_is_how_a_re_read_happens(self, tmp_path: Any) -> None:
        """Explicit rather than incidental: a restart re-reads, and so does a test that asks."""
        path = tmp_path / "models.yaml"
        path.write_text(
            pathlib.Path(DEFAULT_CONFIG_PATH).read_text(encoding="utf-8"), encoding="utf-8"
        )
        load_routing_config.cache_clear()
        first = load_routing_config(path)
        load_routing_config.cache_clear()
        assert load_routing_config(path) is not first

    def test_a_router_built_without_a_config_uses_the_cached_one(self) -> None:
        """The call site that caused the incident. `LLMRouter(None, ...)` is what every node
        constructs, so if anything re-reads per request it is this path."""
        load_routing_config.cache_clear()
        expected = load_routing_config()
        one = LLMRouter(None, _settings(), completion_fn=lambda **_k: None)
        two = LLMRouter(None, _settings(), completion_fn=lambda **_k: None)
        assert one._config is expected
        assert two._config is expected

    def test_distinct_paths_do_not_evict_each_other(self) -> None:
        """Tests load alternative tables by path; a maxsize of 1 would make each load evict
        the committed one and quietly restore the per-request re-read it replaced."""
        load_routing_config.cache_clear()
        committed = load_routing_config()
        assert load_routing_config() is committed


def _scripted_clock(*values: float) -> Any:
    """A clock that returns `values` in order and then repeats the last one.

    Repeating rather than raising on exhaustion is deliberate: the assertions below are about
    two specific intervals, not about how many times the router happens to read its clock, and
    a `StopIteration` would turn an internal refactor into a failing timing test.
    """
    remaining = list(values)

    def _clock() -> float:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return _clock


class TestTheTraceAccountsForTimeSpentWaiting:
    """Eval run 8's slowest case reported 369 s, of which 158 s was inside recorded steps.
    211 s sat between two consecutive events with no event and no log line naming it, so the
    trace - which the brief asks to record every step, tool call and model call - could not
    explain the number the latency target is graded against.

    `latency_ms` was only ever the provider call. Everything before it - ladder construction,
    linear backoff, a 429's Retry-After - was invisible. `queued_ms` is that interval, kept
    separate because the two have different causes and different fixes: a slow provider is
    someone else's problem, and a long wait is ours.
    """

    @pytest.mark.asyncio
    async def test_a_first_attempt_that_succeeds_reports_no_queue(self, tmp_path: Any) -> None:
        async def _completion(**kwargs: Any) -> Any:
            return _FakeResponse('{"ok": true}', kwargs["model"])

        router = _router(_completion, clock=_scripted_clock(0.0, 0.0, 1.5))
        rec = recorder(tmp_path)
        await router.complete(Step.PLANNER, MESSAGES, recorder=rec)

        calls = [e for e in rec.events if e.kind is EventKind.MODEL_CALL]
        assert len(calls) == 1
        assert calls[0].latency_ms == 1500
        assert calls[0].queued_ms == 0, "nothing was waited for; the trace must not invent one"

    @pytest.mark.asyncio
    async def test_a_retry_puts_its_backoff_in_the_queue_not_the_latency(
        self, tmp_path: Any
    ) -> None:
        """The number that explains a slow request. Before this, a call that failed, slept and
        then succeeded reported only the successful attempt's duration, so the failed attempt
        and the sleep between them vanished from a trace that claims to record every step."""
        attempts: list[int] = []

        async def _completion(**kwargs: Any) -> Any:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("provider is unwell")
            return _FakeResponse('{"ok": true}', kwargs["model"])

        # asked_at=0.0, attempt 1 starts 0.0 and fails at 0.5, backoff, attempt 2 starts at
        # 9.5 and returns at 10.0.
        router = _router(
            _completion,
            clock=_scripted_clock(0.0, 0.0, 0.5, 9.5, 10.0),
            defaults=Defaults(timeout_s=10, max_retries=1, retry_backoff_s=1.5),
        )
        rec = recorder(tmp_path)
        await router.complete(Step.PLANNER, MESSAGES, recorder=rec)

        calls = [e for e in rec.events if e.kind is EventKind.MODEL_CALL]
        assert calls, "the successful retry must still be recorded"
        assert calls[-1].latency_ms == 500, "the successful attempt alone"
        assert calls[-1].queued_ms == 9500, (
            "the failed attempt and the backoff before the retry are what made this request "
            f"slow, and the trace reported {calls[-1].queued_ms}ms of it"
        )
