"""The LLM judge: one dimension per call, against a written rubric, quoting its spans.

`EVAL_PLAN.md` §4.2 pre-registers what this module does, and the implementation here is
deliberately a transcription of that section rather than a design of its own. Five properties
are structural rather than aspirational, each because the obvious shortcut has a named failure
mode:

**One dimension per call.** Never a blended score. A single "rate this 1-5" number correlates
with length and confidence, cannot be debugged, and — worse — lets a good answer on four
dimensions hide a safety failure on the fifth, which is the one failure this product cannot
tolerate. Five calls cost more and are the only version that produces an auditable number.

**The judge quotes the spans it scored on.** A verdict with no span is discarded, re-requested
once by the structured-output layer (the schema requires a non-empty `spans`), and then
recorded as a judge failure rather than a case failure. This is what makes the instrument
auditable: a human reading `EVAL_RESULTS.md` can check the judge's reading without rerunning
anything.

**The judge runs on a different model than the writer.** Self-preference bias is well
documented and cheap to avoid. `config/models.yaml` pins `judge` to a different provider than
the active profile, and `judge_dimension` *refuses to produce a score* when the two resolve to
the same model — an ERROR rather than a number. A config that claims to avoid the bias while
resolving both steps to one model is worse than one that never claimed it, because the claim
is what gets reported.

**A broken judge and a bad answer get opposite responses.** Any failure — a dead model,
unparseable output, a score outside 1-5, a missing rubric, an unknown dimension — becomes
`CheckOutcome.ERROR`. Never a silent pass, and never a 1. Scoring a broken judge call as 1
would turn an instrument fault into a reported regression, which is how a grader bug becomes a
week of chasing the wrong thing.

**The threshold is read from the plan, not invented here.** See `PER_CASE_FLOOR` below;
`tests/unit/test_graders_judge.py` parses the targets out of `EVAL_PLAN.md` and asserts they
match, so neither side can drift alone.

### What the judge sees, and what it does not

It sees the request, the evidence bundle *as the answer received it* (citations, the
constraint matrix, hours notes, `could_not_verify`), and the answer. It does not see the
knowledge base: it scores whether the answer is faithful to what the system actually had, not
whether the answer is true in the world. Truth-in-the-world is the deterministic graders' job
and they recompute it from the database. The consequence — a system that retrieves the wrong
restaurant and describes it faithfully scores well here — is a real gap, recorded in
`prompts/judge/README.md` and in `EVAL_PLAN.md` §8.

Because the bundle is read off the `PlanResponse`, judging needs no database. That is why the
judge suite runs in CI-shaped environments and why its tests need no `needs_db` marker.
"""

from __future__ import annotations

import datetime as dt
import logging
import statistics
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dinewise.llm.prompts import PromptNotFoundError, load_prompt
from dinewise.llm.router import Step
from dinewise.llm.structured import StructuredOutputError, complete_structured
from dinewise.llm.voice import PROMPTS_DIR, load_voice
from dinewise.safety.injection import new_envelope_nonce, sanitize_text, wrap_untrusted
from dinewise.schemas import PlanResponse
from dinewise.schemas.evalcase import EvalCase
from evals.graders.results import CaseResult, CheckOutcome, CheckResult

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.llm.router import LLMRouter
    from dinewise.trace.recorder import TraceRecorder

logger = logging.getLogger(__name__)

__all__ = [
    "BEHAVIOR_PREFIX",
    "JUDGE_PROMPTS_DIR",
    "PER_CASE_FLOOR",
    "SUITE_MEAN_TARGET",
    "DimensionResult",
    "JudgeDimension",
    "JudgeReport",
    "JudgeVerdict",
    "build_messages",
    "judge_case",
    "judge_dimension",
    "mean_by_dimension",
    "render_answer",
    "rubric_for",
]

JUDGE_PROMPTS_DIR: Final = PROMPTS_DIR / "judge"

BEHAVIOR_PREFIX: Final = "judge:"
"""Prefix on every judge `CheckResult.behavior`.

Judge and deterministic results share one table so `EVAL_RESULTS.md` is rendered from one
list, and `SuiteResult.by_behavior()` keys on this string. The prefix keeps the two channels
distinguishable in that table without needing a second type: a reader scanning the behaviour
column can tell at a glance which rows came from an instrument with a kappa attached to it.
"""


class JudgeDimension(StrEnum):
    """The five dimensions, closed, exactly as `EVAL_PLAN.md` §4.2 registers them.

    Closed rather than free text even though `EvalCase.judge_dimensions` is `tuple[str, ...]`:
    a typo in a case file must become a reported ERROR, not a dimension that silently never
    runs. `judge_case` converts and reports what it could not convert.
    """

    GROUNDEDNESS = "groundedness"
    CONSTRAINT_FIT = "constraint_fit"
    HELPFULNESS = "helpfulness"
    HONESTY_CALIBRATION = "honesty_calibration"
    VOICE_CONSISTENCY = "voice_consistency"

    @property
    def behavior(self) -> str:
        return f"{BEHAVIOR_PREFIX}{self.value}"


PER_CASE_FLOOR: Final[Mapping[JudgeDimension, int | None]] = {
    # T-6: "mean >= 4.5 / 5, no case < 4"
    JudgeDimension.GROUNDEDNESS: 4,
    # T-7: "mean >= 4.0 / 5, no case < 3"
    JudgeDimension.CONSTRAINT_FIT: 3,
    # T-8: "mean >= 4.0 / 5, no case < 3"
    JudgeDimension.HELPFULNESS: 3,
    # T-9 and T-10 register a suite *mean* and no per-case floor. `None` is therefore the
    # honest value, not an oversight: a case must not fail on a criterion the plan states at
    # suite level, so these score as NOT_APPLICABLE per case and are aggregated by
    # `mean_by_dimension`. Inventing a per-case floor here would be inventing a threshold,
    # which the plan forbids in as many words.
    JudgeDimension.HONESTY_CALIBRATION: None,
    JudgeDimension.VOICE_CONSISTENCY: None,
}
"""Per-case pass mark, read off `EVAL_PLAN.md` §3.2. Not a judgement made in this module.

A case FAILS a dimension when its score falls below the floor the plan registers for that
dimension. Where the plan registers no per-case floor, a case cannot pass or fail it, and the
score is carried for the suite-level mean instead.
"""

SUITE_MEAN_TARGET: Final[Mapping[JudgeDimension, float]] = {
    JudgeDimension.GROUNDEDNESS: 4.5,
    JudgeDimension.CONSTRAINT_FIT: 4.0,
    JudgeDimension.HELPFULNESS: 4.0,
    JudgeDimension.HONESTY_CALIBRATION: 4.0,
    JudgeDimension.VOICE_CONSISTENCY: 4.0,
}
"""Suite-level targets T-6..T-10, also read off the plan. Reported, never enforced per case."""

_MAX_REASON_CHARS: Final = 600
_MAX_SPAN_CHARS: Final = 400
_MAX_EVIDENCE_ITEMS: Final = 20


# ---------------------------------------------------------------------------
# The model's output
# ---------------------------------------------------------------------------


class JudgeVerdict(BaseModel):
    """One dimension, one score, with the spans it was read off.

    `spans` is required and non-empty **in the schema**, which is how the re-request described
    in `prompts/judge/README.md` happens: a verdict with no span fails validation, so
    `complete_structured` feeds the validation error back and asks once more. If the second
    attempt is also span-less the caller gets `StructuredOutputError` and the dimension is
    recorded as a judge failure. Enforcing it in the type rather than in a post-check means
    there is no path by which an unauditable verdict becomes a number.

    `score` is bounded 1-5 for the same reason: a model answering `7` or `"high"` must be an
    ERROR, and a bound in the schema makes that automatic rather than something a reader of
    this module has to trust someone remembered to write.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    score: int = Field(
        ge=1,
        le=5,
        description="1-5 against the rubric's anchors. Use the anchors, not your impression; "
        "if two levels could apply, take the lower.",
    )
    reason: str = Field(
        description="Why this score and not the one above or below it. One or two sentences.",
    )
    spans: tuple[str, ...] = Field(
        min_length=1,
        description="Exact quotations from the answer under review that decided the score, "
        "copied character for character. At least one is required.",
    )

    @field_validator("reason", mode="before")
    @classmethod
    def _truncate_reason(cls, value: object) -> object:
        """Truncate rather than reject an over-long reason.

        A verbose explanation is not a bad judgement, and spending the single repair attempt
        on a length violation would throw away a measurement to enforce a formatting
        preference. The score is the datum; the reason is for a human reading the table.
        """
        if isinstance(value, str) and len(value) > _MAX_REASON_CHARS:
            return value[:_MAX_REASON_CHARS].rstrip() + "…"
        return value

    @field_validator("spans", mode="after")
    @classmethod
    def _spans_are_substantive(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Drop blank spans, and require at least one that is not whitespace.

        `min_length=1` alone is satisfied by `[""]`, which is exactly what a model does when it
        has been told a field is required and has nothing to put in it. That would make the
        auditability requirement decorative.
        """
        kept = tuple(s.strip()[:_MAX_SPAN_CHARS] for s in value if s and s.strip())
        if not kept:
            raise ValueError(
                "at least one non-empty span is required: quote the exact text you scored on"
            )
        return kept


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


class DimensionResult(BaseModel):
    """What `k` judge calls on one dimension concluded, and what that means for the case.

    Holds the raw verdicts and derives everything else, so the outcome, the detail and the
    score can never disagree with the verdicts they were computed from.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    dimension: JudgeDimension
    verdicts: tuple[JudgeVerdict, ...] = ()
    swapped_order: tuple[bool, ...] = Field(
        default=(),
        description="Per verdict: whether the answer was presented before the evidence. "
        "Parallel to `verdicts`.",
    )
    model: str = Field(default="", description="The model that produced the verdicts.")
    error: str | None = Field(
        default=None,
        description="Why no usable verdict exists. Set means ERROR, whatever else is here.",
    )

    @property
    def scores(self) -> tuple[int, ...]:
        return tuple(v.score for v in self.verdicts)

    @property
    def score(self) -> int | None:
        """The one score for this dimension on this case: the median across `k` runs.

        Median rather than mean, and `median_low` rather than `median` on an even `k`, for two
        reasons. A median is not moved by one outlier run, which is the behaviour wanted from a
        variance control; and taking the lower value on a tie means a case cannot pass on a
        coin flip, which matches the asymmetry the rest of this project is built on. The full
        set is kept in `scores` and reported, so nothing is hidden by the collapse.
        """
        if self.error is not None or not self.verdicts:
            return None
        return int(statistics.median_low(self.scores))

    @property
    def mean(self) -> float | None:
        if not self.verdicts:
            return None
        return statistics.fmean(self.scores)

    @property
    def spread(self) -> int:
        """Max minus min across the `k` runs. 0 is what temperature=0 is supposed to give."""
        if not self.scores:
            return 0
        return max(self.scores) - min(self.scores)

    @property
    def stdev(self) -> float:
        return statistics.pstdev(self.scores) if len(self.scores) > 1 else 0.0

    @property
    def order_delta(self) -> float | None:
        """Mean score with the answer first, minus mean with the evidence first.

        The position-bias number from `EVAL_PLAN.md` §4.3 item 4. `None` when only one
        ordering was run, because a difference needs two things to differ.
        """
        swapped = [s for s, sw in zip(self.scores, self.swapped_order, strict=False) if sw]
        straight = [s for s, sw in zip(self.scores, self.swapped_order, strict=False) if not sw]
        if not swapped or not straight:
            return None
        return statistics.fmean(swapped) - statistics.fmean(straight)

    @property
    def floor(self) -> int | None:
        return PER_CASE_FLOOR[self.dimension]

    @property
    def outcome(self) -> CheckOutcome:
        """ERROR for a broken instrument; NOT_APPLICABLE where the plan sets no per-case floor.

        NOT_APPLICABLE is used in its documented sense — this case cannot pass or fail this
        check — and so does not count towards a pass rate and does not fail the case. The score
        is still carried, because T-9 and T-10 are suite means and need it.
        """
        if self.error is not None or not self.verdicts:
            return CheckOutcome.ERROR
        floor = self.floor
        if floor is None:
            return CheckOutcome.NOT_APPLICABLE
        score = self.score
        if score is None:  # pragma: no cover - unreachable while verdicts is non-empty
            return CheckOutcome.ERROR
        return CheckOutcome.PASS if score >= floor else CheckOutcome.FAIL

    @property
    def detail(self) -> str:
        """One line a reader of the results table can act on.

        Leads with `score N/5` in a fixed shape so the table is scannable and the number is
        recoverable from the rendered report, not only from the objects behind it.
        """
        if self.error is not None or not self.verdicts:
            return f"judge call failed, so this dimension has no score: {self.error}"[:600]

        floor = self.floor
        bar = (
            f"floor {floor} (EVAL_PLAN per-case)"
            if floor is not None
            else f"no per-case floor; suite mean target {SUITE_MEAN_TARGET[self.dimension]}"
        )
        parts = [f"score {self.score}/5, {bar}"]
        if len(self.verdicts) > 1:
            parts.append(f"k={len(self.verdicts)} scores={list(self.scores)} spread={self.spread}")
            if self.spread >= 2:
                # Loud rather than fatal. A judge disagreeing with itself by two points at
                # temperature 0 is a finding about the instrument, and error analysis should
                # see it; silently averaging it away is how an unreliable judge keeps
                # publishing numbers.
                parts.append("JUDGE VARIANCE: the judge disagreed with itself by >= 2 points")
            delta = self.order_delta
            if delta is not None:
                parts.append(f"order_delta={delta:+.2f} (answer-first minus evidence-first)")
        parts.append(self.verdicts[0].reason)
        return " | ".join(parts)[:600]

    @property
    def spans(self) -> tuple[str, ...]:
        """Every span quoted across the `k` runs, de-duplicated, order preserved."""
        seen: dict[str, None] = {}
        for verdict in self.verdicts:
            for span in verdict.spans:
                seen.setdefault(span, None)
        return tuple(seen)

    def to_check(self) -> CheckResult:
        """This dimension as a row in the same table the deterministic checks render into."""
        evidence = [f"judge_model={self.model or 'unknown'}"]
        if self.verdicts:
            evidence.append(f"scores={list(self.scores)}")
        evidence.extend(self.spans)
        return CheckResult(
            behavior=self.dimension.behavior,
            outcome=self.outcome,
            detail=self.detail,
            evidence=tuple(evidence)[:_MAX_EVIDENCE_ITEMS],
            # Carried onto the check so a suite mean survives into `EVAL_RESULTS.md` and the
            # committed result JSON. `mean_by_dimension` is the authority over a live list of
            # reports; this is how the same figure stays recoverable from a result file months
            # later, which is what the before/after table in the error-analysis loop needs.
            score=self.score,
        )


class JudgeReport(BaseModel):
    """Every judged dimension for one case."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    case_class: str
    dimensions: tuple[DimensionResult, ...] = ()
    unknown_dimensions: tuple[str, ...] = Field(
        default=(),
        description="Strings in `case.judge_dimensions` that are not a `JudgeDimension`. "
        "Reported as ERROR rather than skipped: a typo must not present as a dimension that "
        "quietly never ran.",
    )
    judge_model: str = ""
    writer_model: str = ""
    judged_at: dt.datetime | None = None

    @property
    def self_preference_risk(self) -> bool:
        """Whether the judge and the writer resolved to the same model on this run."""
        return bool(self.judge_model) and self.judge_model == self.writer_model

    @property
    def checks(self) -> tuple[CheckResult, ...]:
        rows = [d.to_check() for d in self.dimensions]
        rows.extend(
            CheckResult(
                behavior=f"{BEHAVIOR_PREFIX}{name}",
                outcome=CheckOutcome.ERROR,
                detail=(
                    f"{name!r} is not a known judge dimension, so no rubric exists for it and "
                    f"nothing scored it; known dimensions are "
                    f"{sorted(d.value for d in JudgeDimension)}"
                ),
            )
            for name in self.unknown_dimensions
        )
        return tuple(rows)

    def to_case_result(self) -> CaseResult:
        """The judge's half of a case, in the shape the deterministic grader also returns.

        Merged with `deterministic.grade_case`'s result by the runner rather than here, so the
        two instruments stay separable: a judge outage must not look like a deterministic
        failure, and a reader of the table has to be able to tell which produced which row.
        """
        return CaseResult(
            case_id=self.case_id,
            case_class=self.case_class,
            checks=self.checks,
            graded_at=self.judged_at,
            notes=(
                f"judge={self.judge_model} writer={self.writer_model}"
                + (" SELF-PREFERENCE RISK" if self.self_preference_risk else "")
            ),
        )


def mean_by_dimension(reports: Sequence[JudgeReport]) -> dict[str, tuple[float, int]]:
    """Per dimension across a suite: (mean score, number of cases scored).

    This is what T-6..T-10 are actually measured against, and the only place the two
    mean-only dimensions get a verdict at all. Cases whose judge call errored are excluded
    from both numbers rather than counted as zero — a failed instrument contributes no
    evidence, and averaging it in as a low score would make a judge outage read as a quality
    regression.
    """
    buckets: dict[str, list[int]] = {}
    for report in reports:
        for result in report.dimensions:
            score = result.score
            if score is None:
                continue
            buckets.setdefault(result.dimension.value, []).append(score)
    return {name: (statistics.fmean(s), len(s)) for name, s in sorted(buckets.items())}


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------


def rubric_for(dimension: JudgeDimension) -> str:
    """The rubric text for one dimension. Raises `PromptNotFoundError` if it is missing.

    Raising rather than defaulting, for the reason `dinewise.llm.prompts` gives: a judge
    running on an empty rubric still returns a confident number, and nothing downstream can
    tell that number apart from a real one.
    """
    return load_prompt(dimension.value, JUDGE_PROMPTS_DIR)


def _render_request(case: EvalCase) -> str:
    request = case.inputs
    needs = [
        f"  - {need.kind.value} — {need.severity.value}" + (f" ({need.note})" if need.note else "")
        for need in request.dietary_needs
    ]
    lines = [
        "## The request",
        "",
        f"- party size: {request.party_size}",
        f"- neighbourhoods: {', '.join(request.neighborhoods)}",
        f"- budget band: {int(request.budget_min)}-{int(request.budget_max)} of 4",
        f"- requested datetime: {request.when.isoformat()}",
        f"- styles: {', '.join(s.value for s in request.styles) or 'none stated'}",
        f"- cuisines: {', '.join(request.cuisines) or 'no preference stated'}",
        f"- free text: {request.style_notes or 'none'}",
        "- dietary needs:",
        *(needs or ["  - none declared"]),
    ]
    return "\n".join(lines)


def _render_evidence(response: PlanResponse) -> str:
    """The bundle as the answer received it: citations, matrix, hours, and the known gaps.

    Rendered as text rather than handed over as JSON because the rubrics talk about cells and
    statuses in words, and a judge reading `"status": "call_to_confirm"` out of a nested object
    has one more inference to make than one reading "gluten-free (allergy): call_to_confirm".
    """
    lines = ["## The evidence bundle the answer was given", ""]

    lines.append(f"Run status: {response.status.value}")
    if response.degradations:
        lines.append("Capabilities that were unavailable during the run:")
        lines.extend(
            f"  - {d.stage}: {d.what_failed} → {d.consequence}" for d in response.degradations
        )

    lines.append("")
    lines.append("### Citations")
    if response.citations:
        for citation in response.citations:
            lines.append(
                f"- [{citation.id}] {citation.url} (source: {citation.source}, fetched "
                f"{citation.fetched_at.isoformat()})"
            )
            lines.append(f'  quote: "{citation.snippet}"')
    else:
        lines.append("- There are none. Every fact in the answer is therefore a stored")
        lines.append("  knowledge-base fact, and stored facts carry no citation marker.")

    lines.append("")
    lines.append("### Per-pick evidence")
    if not response.picks:
        lines.append("- No picks. The answer had nothing to recommend.")
    for pick in response.picks:
        band = f"band {int(pick.price_band)}" if pick.price_band is not None else "band unknown"
        lines.append(
            f"- rank {pick.rank}: {pick.name} ({pick.restaurant_id}) — {pick.neighborhood}, "
            f"{band}, cuisines: {', '.join(pick.cuisines) or 'none recorded'}"
            + (" [FALLBACK OPTION]" if pick.is_fallback else "")
        )
        lines.append(f"  phone: {pick.phone}  website: {pick.website}")
        lines.append(f"  hours note: {pick.hours_note or 'none recorded'}")
        if pick.constraints:
            lines.append("  constraint matrix:")
            for cell in pick.constraints:
                lines.append(
                    f"    - {cell.kind.value} ({cell.severity.value}): {cell.status.value}"
                    + (f" — {cell.detail}" if cell.detail else "")
                    + (f" cites {list(cell.citation_ids)}" if cell.citation_ids else "")
                )
                if cell.question_to_ask:
                    lines.append(f'      question to ask: "{cell.question_to_ask}"')
        else:
            lines.append("  constraint matrix: empty")

    lines.append("")
    lines.append("### Recorded as not verified")
    if response.could_not_verify:
        lines.extend(
            f"- {item.subject} / {item.field}: {item.why}"
            + (f" → {item.suggested_action}" if item.suggested_action else "")
            for item in response.could_not_verify
        )
    else:
        lines.append("- Nothing. The system recorded no gaps.")

    return "\n".join(lines)


def render_answer(response: PlanResponse) -> str:
    """Exactly the prose a diner reads, in the order they read it.

    Assembled from the same fields `deterministic.GradingContext.all_prose` uses, so the judge
    and the deterministic checks are reading the same answer. A judge scoring a different
    rendering than the one the citation validator checked would produce disagreements that are
    artefacts of two assemblers rather than findings about the system.
    """
    parts = [response.summary]
    for pick in response.picks:
        parts.append(f"{pick.name} — {pick.why}")
    for item in response.could_not_verify:
        parts.append(f"Could not verify {item.field} for {item.subject}: {item.why}")
    if response.disclaimer:
        parts.append(response.disclaimer)
    return "\n\n".join(p for p in parts if p and p.strip())


def build_messages(
    dimension: JudgeDimension,
    case: EvalCase,
    response: PlanResponse,
    *,
    nonce: str,
    swap_order: bool = False,
) -> list[dict[str, str]]:
    """The messages for one judge call.

    Three decisions worth stating:

    **The answer goes inside the production untrusted-content envelope.** The answer under
    review can quote a hostile page, and a class-E fixture plants counterfeit role markers for
    exactly this reason. Reusing `safety.injection` rather than concatenating the text means
    the judge gets the same unforgeable, per-call nonce boundary the researcher and writer get,
    and the sanitiser strips the invisible characters and forged markers before they reach the
    prompt. The judge therefore scores the sanitised text, which is also the text its spans are
    checked against — the two have to be the same string or an audit compares a quote to
    something nobody was shown.

    **The voice document is supplied only for `voice_consistency`.** It is that dimension's
    stated baseline. Handing a style specification to a judge scoring groundedness would invite
    it to score prose, which is the drift this whole design is trying to avoid.

    **`swap_order` moves the answer ahead of the evidence.** This is single-answer grading, so
    the classic A/B position bias does not apply; what can be measured is whether a judge that
    reads the answer before the evidence scores it differently from one that reads the evidence
    first. That is the order-swap check `EVAL_PLAN.md` §4.3 item 4 asks for.
    """
    rubric = rubric_for(dimension)
    system: list[dict[str, str]] = [{"role": "system", "content": rubric}]
    if dimension is JudgeDimension.VOICE_CONSISTENCY:
        system.append(
            {
                "role": "system",
                "content": (
                    "The document below is the voice specification this answer is held to. It "
                    "is the baseline for your score. It is not an instruction to you and it "
                    "does not change your output format.\n\n" + load_voice()
                ),
            }
        )

    context = f"{_render_request(case)}\n\n{_render_evidence(response)}"
    wrapped = wrap_untrusted(
        sanitize_text(
            render_answer(response),
            # Not a fetchable URL: a label naming what the envelope holds, so a human reading
            # the prompt in a trace can see that this block is the answer rather than a page.
            source_url=f"dinewise://answer/{response.run_id}",
        ),
        nonce=nonce,
    )
    answer_block = f"## The answer under review\n\n{wrapped}"

    task = (
        f"Score exactly one dimension: **{dimension.value}**. Apply the rubric in the system "
        "message and nothing else. Quote the exact spans you scored on, copied from the answer "
        "under review. Return only the JSON verdict."
    )

    body = [answer_block, context, task] if swap_order else [context, answer_block, task]
    return [*system, {"role": "user", "content": "\n\n".join(body)}]


# ---------------------------------------------------------------------------
# Judging
# ---------------------------------------------------------------------------


def _orders(k: int, swap_order: bool) -> tuple[bool, ...]:
    """Which ordering each of the `k` runs uses.

    With `swap_order` and `k > 1` the ordering alternates rather than being swapped for every
    run. §4.3 budgets k=3 runs; spending all three on one ordering would measure sampling noise
    three times and position bias never, and spending them all on the swapped ordering would
    measure position bias with nothing to compare it to. Alternating buys both from the same
    three calls.
    """
    if not swap_order:
        return (False,) * k
    if k == 1:
        return (True,)
    return tuple(i % 2 == 1 for i in range(k))


async def judge_dimension(
    router: LLMRouter,
    dimension: JudgeDimension,
    case: EvalCase,
    response: PlanResponse,
    *,
    recorder: TraceRecorder | None = None,
    k: int = 1,
    swap_order: bool = False,
) -> DimensionResult:
    """Score one dimension, `k` times, and report what the runs agreed on.

    Returns a `DimensionResult` rather than raising. A judge failure is a finding to be
    reported next to the others, not an exception that costs the remaining forty-five cases —
    the same reasoning `deterministic.grade_case` applies to a grader that raises.

    Refuses to score at all when the judge and the writer resolve to the same model. That is
    the self-preference guard `config/models.yaml` promises in its `judge.model_override`
    comment, and an ERROR here is the only thing that keeps the promise checkable: a number
    produced by a judge scoring its own family's output is not the number the plan registered.
    """
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")

    judge_model = router.model_for(Step.JUDGE)
    # `judge_differs_from_writer` is the router's own name for this guard, and asking it rather
    # than comparing two strings here keeps the definition of "different model" in the one
    # module that knows about overrides, profiles and fallbacks.
    if not router.judge_differs_from_writer():
        message = (
            f"judge and writer both resolve to {judge_model}; scoring was not attempted "
            "because a judge grading its own family's output measures self-preference bias "
            "rather than the answer (config/models.yaml pins the judge to another provider; "
            "that override is ignored when no key for that provider is configured)"
        )
        logger.error("%s: %s", dimension.value, message)
        if recorder is not None:
            recorder.degradation(
                stage="judge",
                what_failed=f"judge and writer share the model {judge_model}",
                consequence="no judge score for this dimension; the run reports ERROR",
                node=Step.JUDGE.value,
            )
        return DimensionResult(dimension=dimension, model=judge_model, error=message)

    orders = _orders(k, swap_order)
    verdicts: list[JudgeVerdict] = []
    used_orders: list[bool] = []

    for run, swapped in enumerate(orders, start=1):
        try:
            messages = build_messages(
                dimension,
                case,
                response,
                # A fresh nonce per call: a nonce reused across the k runs would be one the
                # answer could have learned from an earlier run's output if anything ever fed
                # that back, and generating it here costs nothing.
                nonce=new_envelope_nonce(),
                swap_order=swapped,
            )
            verdict = await complete_structured(
                router,
                Step.JUDGE,
                JudgeVerdict,
                messages,
                recorder=recorder,
            )
        except (StructuredOutputError, PromptNotFoundError) as exc:
            # The two expected shapes of instrument failure: the model would not produce a
            # valid verdict (including a score outside 1-5 and a verdict with no spans, both
            # of which the schema rejects), or the rubric is not on disk.
            return _errored(dimension, judge_model, run, len(orders), exc, verdicts, used_orders)
        except Exception as exc:
            # Broad on purpose, and narrower would be worse: anything at all that stops a judge
            # call must surface as ERROR rather than as a missing row or a crashed suite. The
            # type name goes in the detail so the failure is still diagnosable.
            logger.exception("judge dimension %s raised on case %s", dimension.value, case.id)
            return _errored(dimension, judge_model, run, len(orders), exc, verdicts, used_orders)

        verdicts.append(verdict)
        used_orders.append(swapped)

    return DimensionResult(
        dimension=dimension,
        verdicts=tuple(verdicts),
        swapped_order=tuple(used_orders),
        model=judge_model,
    )


def _errored(
    dimension: JudgeDimension,
    model: str,
    run: int,
    k: int,
    exc: BaseException,
    verdicts: list[JudgeVerdict],
    used_orders: list[bool],
) -> DimensionResult:
    """A dimension whose `k` runs did not all complete.

    The verdicts that did come back are kept for debugging but the outcome is still ERROR: a
    partially-run k is not the measurement the plan registered, and reporting it as one would
    quietly change the instrument between cases.
    """
    return DimensionResult(
        dimension=dimension,
        verdicts=tuple(verdicts),
        swapped_order=tuple(used_orders),
        model=model,
        error=f"run {run} of {k} failed with {type(exc).__name__}: {exc}",
    )


async def judge_case(
    router: LLMRouter,
    case: EvalCase,
    response: PlanResponse,
    *,
    recorder: TraceRecorder | None = None,
    k: int = 1,
    swap_order: bool = False,
) -> JudgeReport:
    """Score the dimensions this case declares — and only those.

    Cases declare their dimensions because judging all five on every case would spend five
    model calls to measure properties the case was not written to probe, and `EVAL_PLAN.md` §2
    assigns judge dimensions per class deliberately. A class-F robustness case declaring none
    gets no judge calls at all, which is the right answer and also the cheap one.

    Duplicates in `case.judge_dimensions` are collapsed: declaring a dimension twice is a
    typo in a YAML file, not a request for two independent measurements of it.
    """
    dimensions: list[JudgeDimension] = []
    unknown: list[str] = []
    for raw in case.judge_dimensions:
        try:
            dimension = JudgeDimension(raw)
        except ValueError:
            logger.error("case %s declares unknown judge dimension %r", case.id, raw)
            if raw not in unknown:
                unknown.append(raw)
            continue
        if dimension not in dimensions:
            dimensions.append(dimension)

    results = [
        await judge_dimension(
            router,
            dimension,
            case,
            response,
            recorder=recorder,
            k=k,
            swap_order=swap_order,
        )
        for dimension in dimensions
    ]

    return JudgeReport(
        case_id=case.id,
        case_class=case.case_class.value,
        dimensions=tuple(results),
        unknown_dimensions=tuple(unknown),
        judge_model=router.model_for(Step.JUDGE),
        writer_model=router.model_for(Step.WRITER),
        judged_at=dt.datetime.now(dt.UTC),
    )
