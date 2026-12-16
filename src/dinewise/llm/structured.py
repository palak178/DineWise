"""Structured output, normalised across providers.

This module is the price of provider-agnosticism, paid in one place on purpose.

Providers disagree about structured output in ways that leak into agent code if you let
them: Anthropic prefers a tool call, OpenAI has `response_format: json_schema`, Gemini wants
`responseSchema` with its own uppercase type names, and Groq's OpenAI-compatible endpoint
supports `json_object` but not always a full schema. LiteLLM smooths some of that and not all
of it. Rather than branching per provider at six call sites, everything funnels through
`complete_structured`, which asks for JSON, validates against the Pydantic model, and repairs
once if the first attempt does not parse.

**The repair loop is bounded at one retry, deliberately.** A model that cannot produce the
schema twice is not going to produce it on the fifth attempt, and every retry is latency a
user is waiting through. After one repair the caller gets `StructuredOutputError` and applies
its own degradation - a deterministic plan for the planner, a template render for the writer -
which is a better answer than a slow failure.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, ValidationError

from dinewise.llm.router import AllModelsFailed, LLMRouter, ModelUnavailable, Step

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.trace.recorder import TraceRecorder

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


class StructuredOutputError(ModelUnavailable):
    """The model could not produce output matching the schema, after one repair attempt.

    Carries the last raw text so a trace or a bug report can show what actually came back,
    which is the first thing anyone asks.
    """

    def __init__(self, step: Step, schema_name: str, detail: str, raw: str = "") -> None:
        self.step = step
        self.schema_name = schema_name
        self.raw = raw
        super().__init__(f"{step.value} could not produce valid {schema_name}: {detail}")


def extract_json(text: str) -> str:
    """Pull a JSON document out of model output.

    Models wrap JSON in prose and fences even when told not to, and a reasoning model may
    emit a preamble. This is forgiving on purpose - the alternative is failing a response
    that contained exactly the right object inside a code fence, which is a bad trade.
    """
    stripped = text.strip()
    if not stripped:
        return stripped

    fenced = _FENCE_RE.search(stripped)
    if fenced:
        stripped = fenced.group(1).strip()

    if stripped.startswith(("{", "[")):
        return stripped

    # Fall back to the outermost brace span. Rarely needed once fences are handled, but a
    # reasoning model that narrates before answering lands here.
    first = min(
        (i for i in (stripped.find("{"), stripped.find("[")) if i != -1),
        default=-1,
    )
    if first == -1:
        return stripped
    opener = stripped[first]
    closer = "}" if opener == "{" else "]"
    last = stripped.rfind(closer)
    return stripped[first : last + 1] if last > first else stripped[first:]


def response_format_for(model: BaseModel | type[BaseModel]) -> dict[str, Any]:
    """The `response_format` payload to request this schema.

    `json_schema` with `strict` is the strongest form and the one LiteLLM translates for the
    providers that support it. Providers that do not simply ignore the schema and return
    JSON, which the validation step then catches - so asking for more than a provider
    supports degrades to asking for less, rather than erroring.
    """
    schema_type = model if isinstance(model, type) else type(model)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_type.__name__,
            "schema": schema_type.model_json_schema(),
            "strict": False,
        },
    }


def _schema_instruction(model: type[BaseModel]) -> str:
    return (
        "Respond with a single JSON object and nothing else. No prose, no code fence, no "
        "explanation. It must validate against this JSON Schema:\n"
        f"{json.dumps(model.model_json_schema(), indent=2)}"
    )


def _repair_instruction(raw: str, error: str) -> str:
    return (
        "Your previous reply did not validate. Return ONLY corrected JSON - no prose, no "
        "fence, no apology.\n\n"
        f"Validation error:\n{error}\n\n"
        f"Your previous reply:\n{raw[:2000]}"
    )


async def complete_structured[T: BaseModel](
    router: LLMRouter,
    step: Step,
    schema: type[T],
    messages: Sequence[Mapping[str, Any]],
    *,
    recorder: TraceRecorder | None = None,
    allow_repair: bool = True,
) -> T:
    """Call `step` and return a validated `schema` instance.

    The schema instruction is appended as a system message rather than folded into the user
    prompt, so a caller's prompt stays readable and the instruction cannot be displaced by a
    long user message.
    """
    schema_messages: list[dict[str, Any]] = [
        {"role": "system", "content": _schema_instruction(schema)},
        *({**m} for m in messages),
    ]

    try:
        result = await router.complete(
            step,
            schema_messages,
            recorder=recorder,
            response_format=response_format_for(schema),
            prompt_label=f"{step.value}:{schema.__name__}",
        )
    except AllModelsFailed as exc:
        raise StructuredOutputError(step, schema.__name__, str(exc)) from exc

    parsed, error = try_parse(result.text, schema)
    if parsed is not None:
        return parsed

    if not allow_repair:
        raise StructuredOutputError(step, schema.__name__, error or "unparseable", result.text)

    logger.warning("step=%s schema=%s failed to parse; repairing once", step.value, schema.__name__)
    if recorder is not None:
        recorder.degradation(
            stage="structured_output",
            what_failed=f"{schema.__name__} did not validate: {error}",
            consequence=(
                "retrying once with the validation error fed back; if that also fails the "
                "caller degrades to its deterministic path"
            ),
            node=step.value,
        )

    repair_messages = [
        *schema_messages,
        {"role": "assistant", "content": result.text},
        {"role": "user", "content": _repair_instruction(result.text, error or "unparseable")},
    ]
    try:
        repaired = await router.complete(
            step,
            repair_messages,
            recorder=recorder,
            response_format=response_format_for(schema),
            prompt_label=f"{step.value}:{schema.__name__}:repair",
        )
    except AllModelsFailed as exc:
        raise StructuredOutputError(step, schema.__name__, str(exc), result.text) from exc

    parsed, error2 = try_parse(repaired.text, schema)
    if parsed is not None:
        return parsed
    raise StructuredOutputError(
        step, schema.__name__, error2 or "unparseable after repair", repaired.text
    )


def try_parse[T: BaseModel](text: str, schema: type[T]) -> tuple[T | None, str | None]:
    """Parse model text into `schema`, returning either the object or why it failed.

    Public because the researcher's tool loop reads a free-text turn that may or may not be
    the findings JSON, and needs the same forgiveness this module already applies: fences,
    preambles, and a readable validation error rather than a bare exception. It had its own
    copy, which passed `extract_json`'s *string* to `model_validate` and so never parsed
    anything - the node burned its whole turn budget on every run before falling back.
    """
    candidate = extract_json(text)
    if not candidate:
        return None, "empty response"
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON: {exc}"
    try:
        return schema.model_validate(payload), None
    except ValidationError as exc:
        errors = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()
        )
        return None, errors
