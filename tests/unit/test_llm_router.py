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
from typing import Any

import pytest
from pydantic import BaseModel, Field

from dinewise.config import Settings
from dinewise.llm.router import (
    AllModelsFailed,
    BreakerConfig,
    CircuitBreaker,
    Defaults,
    LLMRouter,
    RoutingConfig,
    Step,
    StepConfig,
    Tier,
    router_health,
)
from dinewise.llm.structured import (
    StructuredOutputError,
    complete_structured,
    extract_json,
    response_format_for,
)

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
