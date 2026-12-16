"""Provider-agnostic model routing.

The brief asks us to own "which model handles which step, and what happens when a model is
slow, down or wrong". That is three separate questions and they get three separate answers:

- **Which model** - `config/models.yaml` maps step to capability *tier* to concrete model.
  Switching the whole system to another provider is one line, because no step names a vendor.
- **Slow** - per-step timeouts, because a 20-second planner budget and a 90-second
  tool-looping researcher budget are not the same number.
- **Down** - a fallback ladder down the tiers, plus a circuit breaker so one dead provider
  stops adding its timeout to every later call in the run.
- **Wrong** - deliberately NOT handled here. Schema-invalid output is `structured.py`'s
  problem, and factually wrong output is the verifier's. A router that also tried to judge
  correctness would be the wrong place for either.

Every attempt, every fallback and every breaker trip is written to the trace, because
"the model fell back" is exactly the kind of thing that silently changes an eval result.
"""

from __future__ import annotations

import os

# MUST precede the litellm import. Without it, litellm fetches its model-cost map from
# raw.githubusercontent.com at import time - a network call on import, which would make the
# offline eval suite depend on GitHub being reachable and would fail inside a sandbox or a
# locked-down CI runner. The bundled map carries ~7,000 models, which is every model we could
# plausibly route to. Found by watching an import get blocked by the sandbox's egress filter.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import asyncio
import functools
import json
import logging
import pathlib
import re
import time

# Imported at runtime, not under TYPE_CHECKING: Pydantic resolves field annotations when the
# class is constructed, so deferring these leaves RoutingConfig "not fully defined" and it
# fails on first use rather than at import. Same trap as dinewise/neighborhoods.py.
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dinewise.config import Settings, get_settings

if TYPE_CHECKING:
    from dinewise.trace.recorder import TraceRecorder

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH: Final = pathlib.Path(__file__).resolve().parents[3] / "config" / "models.yaml"


class Tier(StrEnum):
    SMALL = "small"
    MID = "mid"
    LARGE = "large"


class Step(StrEnum):
    """The steps that make model calls. Closed, so a typo is a load-time error."""

    PLANNER = "planner"
    RESEARCHER = "researcher"
    VERIFIER = "verifier"
    WRITER = "writer"
    JUDGE = "judge"
    EXTRACTOR = "extractor"


class StepConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tier: Tier
    fallback_tiers: tuple[Tier, ...] = ()
    timeout_s: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    model_override: str | None = Field(
        default=None,
        description="Pin this step to a concrete model regardless of the active profile. "
        "Used only for the judge, which must not share a model family with the writer; "
        "honoured only when a key for that provider is configured.",
    )
    why: str = ""


class EmbeddingConfig(BaseModel):
    """Declared here only so `extra="forbid"` can be meaningful on `RoutingConfig`.

    The retrieval layer reads these values; routing does not. But an undeclared key in the
    file that drives model selection is exactly the kind of typo that should fail at load
    rather than silently take a default.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = "fastembed"
    model: str = "BAAI/bge-small-en-v1.5"
    dim: int = Field(default=384, gt=0)
    why: str = ""


class Defaults(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    temperature: float = Field(default=0.0, ge=0, le=2)
    timeout_s: float = Field(default=60, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_backoff_s: float = Field(default=1.5, ge=0)
    rate_limit_max_wait_s: float = Field(
        default=20.0,
        ge=0,
        description="Longest we will sit waiting out a 429 before trying the next model on "
        "the ladder instead. A provider that says 'try again in 60s' is slower than a "
        "fallback on a different provider, and the user is waiting for dinner.",
    )


class BreakerConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    consecutive_failures: int = Field(default=3, ge=1)
    reset_after_s: float = Field(default=120, gt=0)


class RoutingConfig(BaseModel):
    """`config/models.yaml`, validated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = 1
    active_profile: str
    cross_provider_fallback: str | None = Field(
        default=None,
        description="A profile from another vendor, tried after every model in the active "
        "profile's ladder has failed. Earns its place because a ladder confined to one "
        "account answers 'what happens when a model is down' badly: a per-organisation rate "
        "limit or an outage takes out every tier at once, and on this Groq account `mid` and "
        "`large` are the same model, so the in-profile ladder has one real step. Skipped when "
        "no key for the other provider is configured.",
    )
    profiles: Mapping[str, Mapping[Tier, str]]
    provider_timeout_floor_s: Mapping[str, float] = Field(
        default_factory=dict,
        description="Per-provider lower bound on a step's timeout. A step timeout is tuned "
        "for the model that normally answers it, and on this account that is a Groq model "
        "answering in under a second - which makes the same number far too tight for the "
        "cross-provider rung behind it. Gemini 3.6-flash is a thinking model and was "
        "measured at 24.8s on a *trivial* prompt, against a 45s writer timeout: it then times "
        "out on real work, the attempt is retried, and the fallback that exists to survive "
        "an outage becomes a slower way to fail. The floor raises the timeout for that "
        "provider only, so the fast path stays fast.",
    )
    provider_fixed_temperature: Mapping[str, float] = Field(
        default_factory=dict,
        description="Providers whose models pin their own sampling temperature, and the one "
        "value they accept. Distinct from the parameter-dropping in "
        "`_without_unsupported_params`, and the distinction is the whole reason this field "
        "exists: that function asks LiteLLM whether a model supports `temperature` at all, and "
        "for Claude 5 on Bedrock the honest answer is yes - "
        "`get_supported_openai_params` lists it. What the model rejects is every *value* "
        "except 1. A supported-but-value-constrained parameter is invisible to a "
        "supported-parameter check, so it needs its own declaration. Keyed by provider rather "
        "than by model id because the whole `bedrock` profile is Claude 5; a non-Claude model "
        "added to that profile would need this revisited.",
    )
    defaults: Defaults = Field(default_factory=Defaults)
    circuit_breaker: BreakerConfig = Field(default_factory=BreakerConfig)
    steps: Mapping[Step, StepConfig]
    embeddings: EmbeddingConfig = Field(default_factory=EmbeddingConfig)

    @model_validator(mode="after")
    def _coherent(self) -> RoutingConfig:
        if self.active_profile not in self.profiles:
            raise ValueError(
                f"active_profile {self.active_profile!r} is not among {sorted(self.profiles)}"
            )
        if self.cross_provider_fallback is not None:
            if self.cross_provider_fallback not in self.profiles:
                raise ValueError(
                    f"cross_provider_fallback {self.cross_provider_fallback!r} is not among "
                    f"{sorted(self.profiles)}"
                )
            if self.cross_provider_fallback == self.active_profile:
                raise ValueError(
                    "cross_provider_fallback must name a different profile than "
                    "active_profile; falling back to the same account is not a fallback"
                )
        for name, profile in self.profiles.items():
            missing = set(Tier) - set(profile)
            if missing:
                raise ValueError(
                    f"profile {name!r} is missing tiers {sorted(t.value for t in missing)}; "
                    "every tier must resolve or a fallback ladder can dead-end"
                )
        for step in Step:
            if step not in self.steps:
                raise ValueError(f"no routing configured for step {step.value!r}")
        return self

    def resolve(self, profile: str, tier: Tier) -> str:
        return self.profiles[profile][tier]

    def ladder(self, step: Step) -> tuple[Tier, ...]:
        """Primary tier first, then fallbacks, de-duplicated and order-preserving."""
        cfg = self.steps[step]
        return tuple(dict.fromkeys((cfg.tier, *cfg.fallback_tiers)))

    def cross_provider_tier(self, step: Step) -> Tier:
        """Which tier to ask the other provider for, when this one will not answer.

        The primary tier, not the lowest: the fallback exists because the first provider is
        unavailable, which says nothing about how hard the task is.
        """
        return self.steps[step].tier


@functools.lru_cache(maxsize=4)
def load_routing_config(path: pathlib.Path | str = DEFAULT_CONFIG_PATH) -> RoutingConfig:
    """Read and validate the routing table. Cached per path, for the life of the process.

    THE CACHE IS THE FIX FOR A REAL OUTAGE, TWICE OVER, and it is worth saying why a cache is
    a correctness measure here rather than a performance one.

    `api/main.py` validates this file at boot and refuses to start if it does not load. That
    check was added after `provider_timeout_floor_s` was introduced into the YAML while a
    uvicorn from before it was still serving: the running process held a `RoutingConfig` class
    that forbade the new key, so every request died with `Extra inputs are not permitted` and
    the API returned a 500 for a config file that was perfectly valid on disk.

    The boot check did not prevent the same thing happening again with
    `provider_fixed_temperature` on 2026-12-16, and could not have, because
    `LLMRouter.__init__` called this function on **every** router construction - so the file
    was re-read per request while the code validating it stayed frozen at whatever was
    imported. Boot-time validation of a file that is re-read later is false assurance: it
    proves the config was loadable at boot and says nothing about the request that is failing.

    Reading once per process closes the gap. The config a request uses is now by construction
    the config the boot check approved, a YAML edit takes effect on restart rather than
    silently mid-flight, and that is both the behaviour `get_settings()` already has and the
    only behaviour under which the boot check means anything.

    `maxsize=4` rather than 1 because tests load alternative tables by path; `cache_clear()`
    is the way to force a re-read, and the one test that needs it says so.
    """
    raw = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    return RoutingConfig.model_validate(raw)


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


@dataclass
class _BreakerState:
    consecutive_failures: int = 0
    opened_at: float | None = None


class CircuitBreaker:
    """Per-model, in-process.

    Deliberately not shared across replicas. A cross-process breaker needs coordinated state
    and would be the wrong complexity here; the cost of each replica learning independently
    that a provider is down is a handful of timeouts, once.
    """

    def __init__(self, config: BreakerConfig, *, clock: Callable[[], float] = time.monotonic):
        self._config = config
        self._clock = clock
        self._state: dict[str, _BreakerState] = {}

    def is_open(self, model: str) -> bool:
        state = self._state.get(model)
        if state is None or state.opened_at is None:
            return False
        if self._clock() - state.opened_at >= self._config.reset_after_s:
            # Half-open: let one call through rather than waiting for a probe mechanism.
            self._state[model] = _BreakerState()
            return False
        return True

    def record_success(self, model: str) -> None:
        self._state[model] = _BreakerState()

    def record_failure(self, model: str) -> None:
        state = self._state.setdefault(model, _BreakerState())
        state.consecutive_failures += 1
        if state.consecutive_failures >= self._config.consecutive_failures:
            state.opened_at = self._clock()
            logger.warning(
                "circuit breaker opened for %s after %d consecutive failures",
                model,
                state.consecutive_failures,
            )

    def snapshot(self) -> dict[str, int]:
        return {m: s.consecutive_failures for m, s in self._state.items() if s.consecutive_failures}


# ---------------------------------------------------------------------------
# Results and errors
# ---------------------------------------------------------------------------


class ModelResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    model: str
    step: Step
    tier: Tier
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    attempts: int = 1
    fallback_from: str | None = Field(
        default=None,
        description="The model originally routed to, when a fallback answered instead. "
        "Surfaced in the UI, because a silent substitution changes the answer.",
    )
    raw_tool_calls: tuple[dict[str, Any], ...] = Field(
        default=(),
        description="Tool calls flattened to {id, name, arguments} for our own code to read. "
        "This is NOT the wire shape - use `assistant_turn()` to echo them back.",
    )

    def assistant_turn(self) -> dict[str, Any]:
        """This result as the assistant message to append before the tool results.

        A tool loop has to replay the assistant's own turn back to the provider, and the wire
        format for that is not the flattened shape above: each entry needs `type: "function"`
        and its name and arguments nested under `function`. Appending `raw_tool_calls`
        directly produced a message every OpenAI-compatible provider should reject - Groq was
        simply the one strict enough to say so, with

            'messages.2' : for 'role:assistant' ... ('messages.2.tool_calls.0.type' :
            property 'type' is missing)

        which killed the researcher node after 103 seconds of real work. Rendering the message
        here rather than at the call site keeps wire shape in the one module whose job is wire
        shape; a caller that hand-builds this dict is a caller that can get it wrong again.
        """
        message: dict[str, Any] = {"role": "assistant", "content": self.text or ""}
        if self.raw_tool_calls:
            message["tool_calls"] = [_to_wire_tool_call(c) for c in self.raw_tool_calls]
        return message


def _to_wire_tool_call(call: Mapping[str, Any]) -> dict[str, Any]:
    """One flattened tool call, rendered back into the OpenAI wire shape."""
    arguments = call.get("arguments")
    if not isinstance(arguments, str):
        # Providers normally send a JSON string. A dict means either a provider that nests
        # differently or a fake in a test; either way it has to go out as a string.
        arguments = json.dumps(arguments if arguments is not None else {})
    return {
        "id": str(call.get("id") or ""),
        "type": "function",
        "function": {"name": str(call.get("name") or ""), "arguments": arguments},
    }


@dataclass
class AttemptFailure:
    model: str
    tier: Tier
    error: str
    elapsed_ms: int


class ModelUnavailable(Exception):
    """The model layer could not deliver usable output for a step.

    `AllModelsFailed` and `StructuredOutputError` are different events here - nobody answered,
    versus somebody answered with the wrong shape - and the nodes do not need to tell them
    apart, because `llm/structured.py` already translates the first into the second at every
    call site. So this base class is **not** there to widen a node's `except`.

    It is there so that one question has one answer: *was this failure the model layer's?*
    `api/runs.py:failure_response` has to ask it, to decide between telling a user "every
    language model we can reach refused" and "the run stopped partway through" - two different
    true statements, and saying the wrong one is worse than saying nothing. The alternative is
    a tuple of exception types at that call site, which is a list that goes stale the first
    time this module grows a third failure mode.
    """


class AllModelsFailed(ModelUnavailable):
    """Every model on the ladder failed. Carries each attempt, so the trace and the
    degradation message can say what was actually tried rather than 'the model failed'."""

    def __init__(self, step: Step, failures: Sequence[AttemptFailure]):
        self.step = step
        self.failures = list(failures)
        detail = "; ".join(f"{f.model} ({f.error})" for f in self.failures) or "no attempts"
        super().__init__(f"all models failed for step {step.value}: {detail}")


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


@dataclass
class _Attempt:
    model: str
    tier: Tier
    is_fallback: bool


class LLMRouter:
    """Routes a step to a model, with retries, fallbacks and a breaker.

    `completion_fn` is injected so the whole failure matrix is unit-testable without a
    provider: the tests drive timeouts, 500s and malformed output through a fake, which is
    the only way class F's fault injection can be reproducible.
    """

    def __init__(
        self,
        config: RoutingConfig | None = None,
        settings: Settings | None = None,
        *,
        completion_fn: Callable[..., Any] | None = None,
        breaker: CircuitBreaker | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Any] | None = None,
        profile_override: str | None = None,
    ) -> None:
        self._config = config or load_routing_config()
        self._settings = settings or get_settings()
        self._completion_fn = completion_fn
        self._clock = clock
        self._sleep = sleeper or asyncio.sleep
        self.breaker = breaker or CircuitBreaker(self._config.circuit_breaker, clock=clock)
        self._profile = profile_override or self._choose_profile()

    @property
    def profile(self) -> str:
        return self._profile

    @property
    def config(self) -> RoutingConfig:
        return self._config

    def _choose_profile(self) -> str:
        """Prefer the configured profile; fall back to one we actually hold a key for.

        A checkout whose `active_profile` is `anthropic` but whose only key is Groq would
        otherwise fail at the first call with an opaque auth error. Degrading to a usable
        provider and saying so in the log is strictly more useful, and the substitution is
        visible rather than silent.
        """
        configured = os.environ.get("MODEL_PROFILE") or self._config.active_profile
        available = self._settings.configured_providers
        if configured in self._config.profiles and (not available or configured in available):
            return configured
        for candidate in available:
            if candidate in self._config.profiles:
                logger.warning(
                    "active_profile %r has no API key configured; using %r, which does",
                    configured,
                    candidate,
                )
                return candidate
        return configured

    def _provider_of(self, model: str) -> str:
        return model.split("/", 1)[0]

    def override_for(self, step: Step) -> str | None:
        """A step's pinned model, if one is configured and we hold a key for its provider.

        Honoured conditionally rather than unconditionally: pinning the judge to Gemini is
        pointless in a checkout that has no Gemini key, and failing every judge call with an
        auth error would be a worse outcome than falling back to the profile and reporting
        that the judge and writer now share a family.
        """
        override = self._config.steps[step].model_override
        if override is None:
            return None
        provider = self._provider_of(override)
        if provider and provider not in self._settings.configured_providers:
            logger.warning(
                "step %s is pinned to %s but no %s key is configured; falling back to profile %r",
                step.value,
                override,
                provider,
                self._profile,
            )
            return None
        return override

    def model_for(self, step: Step, tier: Tier | None = None) -> str:
        if tier is None:
            override = self.override_for(step)
            if override is not None:
                return override
        return self._config.resolve(self._profile, tier or self._config.steps[step].tier)

    def judge_differs_from_writer(self) -> bool:
        """Whether the self-preference-bias protection is actually in force right now.

        `evals/graders/judge.py` checks this before publishing numbers. A judge scoring its
        own family's output is a documented bias, and a config that *claims* to avoid it
        while resolving both steps to one model is worse than one that never claimed it.
        """
        return self.model_for(Step.JUDGE) != self.model_for(Step.WRITER)

    def plan_for(self, step: Step) -> tuple[_Attempt, ...]:
        """The ordered attempt list for a step, breaker-filtered.

        When the breaker has opened on every model in the ladder, the ladder is returned
        unfiltered rather than empty: a half-open probe beats refusing to try at all, and the
        alternative is a step that fails without having made a single call.
        """
        tiers = self._config.ladder(step)
        override = self.override_for(step)
        attempts = [
            _Attempt(
                model=(
                    override
                    if (override is not None and i == 0)
                    else self._config.resolve(self._profile, t)
                ),
                tier=t,
                is_fallback=i > 0,
            )
            for i, t in enumerate(tiers)
        ]
        attempts.extend(self._cross_provider_attempts(step))
        # De-duplicate: on a profile whose tiers collapse to one model (Groq's mid and large
        # are the same id), the ladder would otherwise retry the identical model and call it
        # a fallback, which is a misleading thing to write into a trace.
        seen: set[str] = set()
        deduped: list[_Attempt] = []
        for a in attempts:
            if a.model in seen:
                continue
            seen.add(a.model)
            deduped.append(a)
        attempts = deduped
        usable = [a for a in attempts if not self.breaker.is_open(a.model)]
        if not usable:
            logger.warning(
                "every model for step %s has an open circuit; probing %s anyway",
                step.value,
                attempts[0].model,
            )
            return tuple(attempts)
        return tuple(usable)

    def _cross_provider_attempts(self, step: Step) -> list[_Attempt]:
        """The other vendor's model for this step, as a final rung. Empty when unavailable.

        Measured need, not defensive decoration: a 46-case eval run against this Groq account
        failed repeatedly on a per-organisation 8,000 tokens-per-minute limit. That limit is
        shared by every model on the account, so `mid` failing guaranteed `small` would fail
        too and the trace recorded a "fallback" that never had a chance. A rung on a different
        vendor's quota is the only rung that is actually independent of the first.

        Skipped silently when no key is configured for the other vendor: a rung that would
        fail with an auth error is worse than no rung, because it costs a timeout and writes
        a misleading degradation into the trace.

        **It walks the other provider's tiers, not just its primary one.** This used to be a
        single rung, on the argument - still in `cross_provider_tier` - that an unavailable
        provider says nothing about how hard the task is, so the fallback should ask for the
        same tier rather than a weaker model. That argument is right about an *outage* and
        wrong about a *quota*, and quota is what actually happens: on 17 December, Gemini's
        `mid` (`gemini-3.6-flash`) was returning 429 on every call while its `small`
        (`gemini-3.5-flash-lite`) answered normally and handled tool calls correctly. Groq had
        spent its hundred requests for the day. So the one working model in the whole
        configuration was the one tier this ladder could not reach, and twelve eval cases that
        need a live researcher stayed unmeasured because of a single `return [...]`.

        Primary tier first, so the original preference is preserved and a healthy provider
        still answers at full strength; the step's own declared fallback tiers after it. Ids
        are de-duplicated, which matters because Groq's `mid` and `large` resolve to the same
        model and a repeated rung is a repeated wait for the same refusal.
        """
        other = self._config.cross_provider_fallback
        if other is None:
            return []
        attempts: list[_Attempt] = []
        seen: set[str] = set()
        for tier in self._config.ladder(step):
            model = self._config.resolve(other, tier)
            if model in seen:
                continue
            seen.add(model)
            provider = self._provider_of(model)
            if provider and provider not in self._settings.configured_providers:
                return []
            attempts.append(_Attempt(model=model, tier=tier, is_fallback=True))
        return attempts

    def call_kwargs(self, step: Step, tier: Tier, model: str | None = None) -> dict[str, Any]:
        cfg = self._config.steps[step]
        defaults = self._config.defaults
        resolved = model or self._config.resolve(self._profile, tier)
        wanted = cfg.temperature if cfg.temperature is not None else defaults.temperature
        kwargs: dict[str, Any] = {
            "model": resolved,
            "temperature": self._temperature_for(resolved, wanted),
            "timeout": self._timeout_for(resolved, cfg.timeout_s or defaults.timeout_s),
        }
        if cfg.max_tokens:
            kwargs["max_tokens"] = cfg.max_tokens
        return kwargs

    def _temperature_for(self, model: str, step_temperature: float) -> float:
        """The step's temperature, or the single value this provider's models allow.

        An *override* rather than a floor, which is the opposite of `_timeout_for` and is
        deliberate: a timeout floor still honours a step that asks for longer, because more
        time is never wrong. Here there is no range to negotiate. Claude 5 accepts exactly
        `1`, so there is one correct value and the step's preference is not a preference the
        provider can satisfy.

        MEASURED 2026-12-17 against `bedrock/us.anthropic.claude-haiku-5-5`:
        `temperature=1` OK - `temperature=1.0` OK - omitted OK - `temperature=0`
        `UnsupportedParamsError`. The failure is raised by LiteLLM before the request leaves
        the process, so every rung of the Bedrock ladder failed identically and instantly, and
        the run fell through to Gemini for a reason that had nothing to do with Bedrock being
        unavailable.

        THE COST, which belongs in the write-up rather than only here: `config/models.yaml`
        says `temperature: 0.0  # determinism first; evals depend on it`, and on this profile
        that is no longer true. Runs are not sampling-deterministic. The other two legs of
        reproducibility are untouched - `reference_now` is pinned per eval case and the HTTP
        cassettes replay search and fetch byte-for-byte - so what varies is the models' own
        sampling, not the inputs or the retrieved evidence. The practical consequence is that
        a single eval case's pass/fail is noisier than it was on Groq, which is an argument for
        reading the suite rather than individual cases, and for the Wilson intervals
        EVAL_RESULTS.md already commits to reporting.
        """
        fixed = self._config.provider_fixed_temperature.get(self._provider_of(model))
        return step_temperature if fixed is None else fixed

    def _timeout_for(self, model: str, step_timeout_s: float) -> float:
        """A step's timeout, raised to the provider's floor if it has one.

        A *floor* rather than an override, so a step that deliberately allows longer - the
        researcher's multi-turn tool loop at 90s - keeps its own number. The point is only
        that no provider is given less time than it has been measured to need.
        """
        floor = self._config.provider_timeout_floor_s.get(self._provider_of(model))
        return max(step_timeout_s, floor) if floor is not None else step_timeout_s

    def _throttled_beyond_the_run(self, exc: BaseException) -> bool:
        """Is this throttle long enough that the model is effectively down, not merely slow?

        The test is the same number `_wait_before_retry` uses to abandon the model: if the
        provider is asking for longer than we will ever wait, there is no useful difference
        between that and an outage for as long as this process runs.

        A throttle with no stated duration returns False. It might be brief, and guessing that
        it is not would blacklist a model on no evidence.
        """
        asked = _retry_after_seconds(exc)
        return asked is not None and asked > self._config.defaults.rate_limit_max_wait_s

    def _wait_before_retry(
        self, exc: BaseException, retry: int, *, rate_limited: bool
    ) -> float | None:
        """Seconds to wait before retrying this model, or None to abandon it for the next one.

        A plain failure gets linear backoff. A 429 gets whatever the provider asked for, which
        is the only number that actually works: the fixed 1.5s/3.0s ladder retried three times
        inside a window that needed tens of seconds and burned the whole writer budget without
        ever being allowed through. Where the provider asks for longer than the cap, waiting is
        worse than falling to the next model, so we do that instead.
        """
        backoff = self._config.defaults.retry_backoff_s * (retry + 1)
        if not rate_limited:
            return backoff
        asked = _retry_after_seconds(exc)
        if asked is None:
            return backoff
        if asked > self._config.defaults.rate_limit_max_wait_s:
            return None
        # A hair more than asked: landing exactly on the boundary gets refused again.
        return max(backoff, asked + 0.25)

    async def complete(
        self,
        step: Step,
        messages: Sequence[Mapping[str, Any]],
        *,
        recorder: TraceRecorder | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        prompt_label: str | None = None,
    ) -> ModelResult:
        """Call `step`'s model, walking the ladder on failure.

        Raises `AllModelsFailed` only when every model on the ladder has failed. The caller
        decides what to do about that, because the right degradation differs by step: a dead
        planner gets a deterministic plan from the form, a dead writer gets a template render
        of the evidence bundle, and both are better than an error page.
        """
        # Wall clock from the moment the caller asked, so the gap between "we were asked" and
        # "the provider call started" is reported rather than disappearing. Backoff and
        # rate-limit waits live in that gap, and in run 8 so did 211 unexplained seconds.
        asked_at = self._clock()
        failures: list[AttemptFailure] = []
        attempts = self.plan_for(step)
        # Honours the override, so a judge fallback reports what it actually fell back FROM.
        primary_model = self.model_for(step)
        total_attempts = 0

        for attempt in attempts:
            for retry in range(self._config.defaults.max_retries + 1):
                total_attempts += 1
                started = self._clock()
                try:
                    raw = await self._invoke(
                        attempt,
                        step,
                        messages,
                        tools=tools,
                        response_format=response_format,
                    )
                except Exception as exc:
                    elapsed_ms = int((self._clock() - started) * 1000)
                    rate_limited = _is_rate_limit(exc)
                    if not rate_limited or self._throttled_beyond_the_run(exc):
                        # A 429 is usually "slow down", not "down". Counting an ordinary one as
                        # a breaker failure blacklists a perfectly healthy model for the rest of
                        # the run: on the first live canonical run three rate limits on the
                        # writer opened the breaker and every later step lost that model. The
                        # breaker exists to stop a *dead* provider adding its timeout to every
                        # subsequent call, which a throttled provider is not doing.
                        #
                        # A throttle asking for longer than we will ever wait is the exception,
                        # and it took a real eval run to find. Groq's 120b model hit its
                        # **requests-per-day** cap - "try again in 14m24s", 100 of 100 used - and
                        # because that still presented as a 429, the breaker stayed shut and
                        # every single later call re-probed a model that was finished for the
                        # day, paying three futile attempts before falling to the next rung. For
                        # the length of one run a daily cap *is* "down", so it opens the breaker.
                        self.breaker.record_failure(attempt.model)
                    failures.append(
                        AttemptFailure(
                            model=attempt.model,
                            tier=attempt.tier,
                            error=f"{type(exc).__name__}: {exc}"[:200],
                            elapsed_ms=elapsed_ms,
                        )
                    )
                    logger.warning(
                        "step=%s model=%s attempt=%d failed: %s",
                        step.value,
                        attempt.model,
                        total_attempts,
                        exc,
                    )
                    if recorder is not None:
                        recorder.error(
                            where=f"llm.router.{step.value}",
                            error_type=type(exc).__name__,
                            message=f"{attempt.model} failed: {exc}",
                            # Recovery is not known yet: a later attempt on the ladder may
                            # still succeed. The degradation event below is what records
                            # that it did.
                            recovered=False,
                            node=step.value,
                        )
                    if retry < self._config.defaults.max_retries:
                        wait_s = self._wait_before_retry(exc, retry, rate_limited=rate_limited)
                        if wait_s is None:
                            # The provider asked for longer than we are prepared to wait.
                            # Abandon this model and let the ladder try the next one, which is
                            # usually a different provider and therefore not throttled.
                            logger.info(
                                "step=%s model=%s rate limited beyond the wait cap; "
                                "moving to the next model on the ladder",
                                step.value,
                                attempt.model,
                            )
                            break
                        await self._sleep(wait_s)
                    continue

                elapsed_ms = int((self._clock() - started) * 1000)
                queued_ms = max(0, int((started - asked_at) * 1000))
                self.breaker.record_success(attempt.model)
                result = _to_result(
                    raw,
                    step=step,
                    tier=attempt.tier,
                    model=attempt.model,
                    latency_ms=elapsed_ms,
                    attempts=total_attempts,
                    fallback_from=primary_model if attempt.is_fallback else None,
                )
                if recorder is not None:
                    recorder.model_call(
                        node=step.value,
                        model=result.model,
                        prompt=_prompt_text(messages),
                        tokens_in=result.tokens_in,
                        tokens_out=result.tokens_out,
                        cost_usd=result.cost_usd,
                        latency_ms=result.latency_ms,
                        queued_ms=queued_ms,
                        fallback_from=result.fallback_from,
                        purpose=prompt_label or step.value,
                    )
                if result.fallback_from and recorder is not None:
                    recorder.degradation(
                        stage="model_routing",
                        what_failed=f"{result.fallback_from} did not answer",
                        consequence=(
                            f"answered with {result.model} instead; quality may differ from "
                            "the model this step is configured for"
                        ),
                        node=step.value,
                    )
                return result

        raise AllModelsFailed(step, failures)

    async def _invoke(
        self,
        attempt: _Attempt,
        step: Step,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None,
        response_format: Mapping[str, Any] | None,
    ) -> Any:
        kwargs = self.call_kwargs(step, attempt.tier, model=attempt.model)
        kwargs["messages"] = list(messages)
        if tools:
            kwargs["tools"] = list(tools)
        if response_format:
            kwargs["response_format"] = dict(response_format)
        # LiteLLM's `metadata` is consumed by its logging layer and is not forwarded to the
        # provider, so this is free at the wire. It is set here rather than in `call_kwargs`
        # because it describes *this invocation*, and because `call_kwargs` is the public
        # description of the call's model parameters.
        #
        # It is also what makes `completion_fn` step-aware, which class F's fault injection
        # needs: a fake that must fail only the writer has no other way to tell which step is
        # calling it. Without it, `evals/harness.py` would have to override this private
        # method or shim a second, parallel seam - both worse than one labelled call.
        kwargs["metadata"] = {
            "dinewise_step": step.value,
            "dinewise_tier": attempt.tier.value,
        }

        fn = self._completion_fn
        if fn is None:
            import litellm

            fn = litellm.acompletion
        return await fn(**_without_unsupported_params(kwargs))


#: Keys LiteLLM consumes itself rather than forwarding to the provider, so no provider can
#: declare them unsupported. Listed explicitly because the filter below is deny-by-default:
#: a key that is neither here nor in the provider's supported set is dropped, and silently
#: dropping `messages` would be a spectacular bug.
_LITELLM_LEVEL_PARAMS: Final[frozenset[str]] = frozenset(
    {"model", "messages", "timeout", "metadata"}
)

#: Parameters whose removal changes what the answer *means*, not merely how it is sampled.
#: Dropping one of these is never acceptable - better a loud failure on this rung and a fall
#: through to the next model than a silent downgrade to unstructured prose.
_LOAD_BEARING_PARAMS: Final[frozenset[str]] = frozenset({"response_format", "tools"})


def _without_unsupported_params(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Drop sampling parameters the target model does not accept.

    This exists because the cross-provider fallback rung could only ever fail. Groq's
    `gpt-oss-120b` hit its hundred-request daily cap mid-eval-run and every call to the
    Gemini rung behind it then raised `UnsupportedParamsError: gemini does not support
    parameters: ['temperature']` - so the whole researcher node died on classes C and D, and
    nine cases recorded "no web_search call in the trace". A fallback that cannot succeed is
    worse than no fallback: it buys a timeout and a misleading trace.

    Gemini 3.x flash is a thinking model and pins its own sampling temperature, which is a
    real fact about the provider rather than a LiteLLM quirk - `get_supported_openai_params`
    genuinely does not list `temperature` for it.

    Deliberately **not** `litellm.drop_params = True`. That global drops anything unsupported
    anywhere, including `response_format` and `tools`, which would turn a structured-output
    failure into unstructured prose that `llm/structured.py` would then try to repair - a
    loud failure converted into a quiet wrong answer. Here the load-bearing parameters are
    never dropped; if a model cannot take them the call fails and the ladder moves on, which
    is the behaviour we want.

    The cost of this fix is honest and belongs in the write-up: **temperature cannot be
    pinned to 0 on the Gemini rung.** Runs that fall through to it are less reproducible than
    runs that do not, and a trace shows which happened.
    """
    import litellm

    model = str(kwargs.get("model", ""))
    try:
        supported = litellm.get_supported_openai_params(model)
    except Exception:
        # An unknown model is not a reason to fail the call. Send everything and let the
        # provider be the authority, which is what happened before this function existed.
        logger.debug("litellm could not describe the params for %s; sending them all", model)
        return kwargs

    if not supported:
        return kwargs

    allowed = set(supported) | _LITELLM_LEVEL_PARAMS | _LOAD_BEARING_PARAMS
    dropped = sorted(k for k in kwargs if k not in allowed)
    if not dropped:
        return kwargs
    logger.info("dropping %s for %s: the provider does not accept them", dropped, model)
    return {k: v for k, v in kwargs.items() if k not in set(dropped)}


def _prompt_text(messages: Sequence[Mapping[str, Any]]) -> str:
    """Flatten for hashing only. The recorder hashes this and never stores it."""
    return "\n".join(str(m.get("content", "")) for m in messages)


def _to_result(
    raw: Any,
    *,
    step: Step,
    tier: Tier,
    model: str,
    latency_ms: int,
    attempts: int,
    fallback_from: str | None,
) -> ModelResult:
    """Normalise a provider response.

    Written defensively against both object and dict shapes because LiteLLM returns its own
    model objects for most providers and plain dicts for some, and a fake in a test is a dict.
    One tolerant reader here beats provider branching at every call site - which is the actual
    cost of provider-agnosticism, and is paid in this function.
    """
    text, tool_calls = _extract_message(raw)
    usage = _get(raw, "usage") or {}
    tokens_in = int(_get(usage, "prompt_tokens") or 0)
    tokens_out = int(_get(usage, "completion_tokens") or 0)

    return ModelResult(
        text=text,
        model=str(_get(raw, "model") or model),
        step=step,
        tier=tier,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=_cost(raw),
        latency_ms=latency_ms,
        attempts=attempts,
        fallback_from=fallback_from,
        raw_tool_calls=tuple(tool_calls),
    )


def _get(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _is_rate_limit(exc: BaseException) -> bool:
    """Is this a 429 rather than a failure?

    Matched on type name and status code rather than on an imported exception class, because
    the whole point of the LiteLLM gateway is that we do not name a provider's SDK. Every
    provider's throttle error either carries `status_code == 429` or has "RateLimit" in its
    class name.
    """
    if "ratelimit" in type(exc).__name__.lower():
        return True
    status = _get(exc, "status_code") or _get(_get(exc, "response"), "status_code")
    return bool(status == 429)


#: "Please try again in 7.216s", "try again in 1m2.5s" - the shapes providers put in the
#: message body when they do not send a `retry-after` header. Groq sends the first.
_RETRY_AFTER_TEXT_RE: Final = re.compile(
    r"try again in\s+(?:(\d+)m)?\s*([\d.]+)\s*(ms|s)\b", re.IGNORECASE
)


def _retry_after_seconds(exc: BaseException) -> float | None:
    """How long the provider asked us to wait, if it said.

    Three sources in order of trust: an explicit attribute, the `retry-after` header, then the
    message text. The last is parsing prose and is a last resort, but it is the only one Groq
    populates for a TPM limit, and the alternative is guessing with a fixed backoff that was
    measurably too short - 1.5s and 3.0s against a limit that needed tens of seconds.
    """
    explicit = _get(exc, "retry_after")
    if isinstance(explicit, (int, float)) and explicit >= 0:
        return float(explicit)

    headers = _get(_get(exc, "response"), "headers") or _get(exc, "headers")
    if headers is not None:
        for key in ("retry-after", "Retry-After", "x-ratelimit-reset-tokens"):
            raw = headers.get(key) if hasattr(headers, "get") else None
            if raw is None:
                continue
            try:
                return max(0.0, float(str(raw).rstrip("s")))
            except ValueError:
                continue  # an HTTP-date rather than a delta; fall through to the text

    match = _RETRY_AFTER_TEXT_RE.search(str(exc))
    if match is not None:
        minutes = float(match.group(1) or 0)
        value = float(match.group(2))
        seconds = value / 1000 if match.group(3).lower() == "ms" else value
        return minutes * 60 + seconds
    return None


def _extract_message(raw: Any) -> tuple[str, list[dict[str, Any]]]:
    choices = _get(raw, "choices") or []
    if not choices:
        return "", []
    message = _get(choices[0], "message")
    content = _get(message, "content") or ""

    tool_calls: list[dict[str, Any]] = []
    for index, call in enumerate(_get(message, "tool_calls") or []):
        fn = _get(call, "function")
        tool_calls.append(
            {
                # Synthesised when the provider omits one. The id is what ties a `tool` result
                # message back to the call it answers, so an empty one breaks the loop at the
                # *next* turn rather than this one. Assigned here, at ingestion, so that the
                # id the caller reads and the id that goes back on the wire are the same
                # string by construction.
                "id": str(_get(call, "id") or f"call_{index}"),
                "name": _get(fn, "name"),
                "arguments": _get(fn, "arguments"),
            }
        )
    return str(content), tool_calls


def _cost(raw: Any) -> float:
    """Cost in USD, or 0.0 when it cannot be determined.

    Never raises. The brief asks for cost per request, but a pricing lookup failing is not a
    reason to fail a user's dinner recommendation, and a missing cost is visibly zero rather
    than a crash.
    """
    explicit = _get(raw, "_response_cost")
    if isinstance(explicit, (int, float)):
        return float(explicit)
    hidden = _get(raw, "_hidden_params") or {}
    candidate = _get(hidden, "response_cost")
    if isinstance(candidate, (int, float)):
        return float(candidate)
    try:
        import litellm

        return float(litellm.completion_cost(completion_response=raw))
    except Exception:
        return 0.0


@dataclass
class RouterHealth:
    profile: str
    models: dict[str, str] = field(default_factory=dict)
    open_breakers: dict[str, int] = field(default_factory=dict)


def router_health(router: LLMRouter) -> RouterHealth:
    """What `/api/health` reports: which model each step would use right now."""
    return RouterHealth(
        profile=router.profile,
        models={step.value: router.model_for(step) for step in Step},
        open_breakers=router.breaker.snapshot(),
    )
