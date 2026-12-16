"""What a grader returns.

Separated from the graders themselves so the judge, the deterministic checks and the human
review all report in one shape, and so `EVAL_RESULTS.md` is rendered from data rather than
assembled by hand.

The design decision that matters: **a check records why it reached its verdict, not only the
verdict.** A suite that reports `12/14` and nothing else cannot be debugged, cannot be
audited, and cannot distinguish a real pass from a check that silently did nothing. Every
`CheckResult` carries a human-readable `detail` and, where it exists, the evidence it was read
off — a restaurant id, a quoted span, a trace sequence number.

`NOT_APPLICABLE` is a first-class outcome rather than a pass. A case that declares no allergy
cannot pass or fail the allergy-disclaimer check, and counting it as a pass inflates every
safety number in the report by the number of cases that never tested it.
"""

from __future__ import annotations

import datetime as dt
import math
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from dinewise.schemas.evalcase import ForbiddenBehavior, RequiredBehavior
from evals.coherence import CorpusClockReport, EscalationPremiseReport

__all__ = [
    "CaseResult",
    "CheckOutcome",
    "CheckResult",
    "SuiteResult",
    "wilson_interval",
]

#: 1.96 standard deviations, i.e. a two-sided 95% interval - the one `EVAL_PLAN.md` registers.
_Z95: Final = 1.959963985


def wilson_interval(successes: int, total: int, z: float = _Z95) -> tuple[float, float]:
    """The Wilson score interval for a proportion, as a (low, high) pair.

    `EVAL_PLAN.md` section 3.2 registers every target "reported with Wilson 95% intervals",
    and section 9 lists statistical power as a blind spot in these words: at n is about 50,
    differences under five points are indistinguishable from noise. Both sentences were
    written before the first run and neither was computed until this function existed, which
    made them a stated intention rather than a reported figure.

    Wilson rather than the textbook normal approximation, for two reasons that both bite at
    this sample size. It does not run off the end: 47/47 gives an upper bound of 1.0 and a
    lower bound near 0.92, where the normal approximation gives the degenerate interval
    [1.0, 1.0] and so reports a perfect score as if it were certain. And it stays sensible
    for the small denominators this suite is full of - a class of six cases, a behaviour
    applicable to three - where the normal approximation is simply wrong.

    A denominator of zero returns (0.0, 1.0): nothing was measured, so every proportion is
    consistent with the evidence. Returning 0.0 for both would read as a measured zero.
    """
    if total <= 0:
        return (0.0, 1.0)
    if successes < 0 or successes > total:
        raise ValueError(f"{successes} successes out of {total} is not a proportion")
    p = successes / total
    z2 = z * z
    denominator = 1.0 + z2 / total
    centre = (p + z2 / (2 * total)) / denominator
    spread = (z / denominator) * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total))
    return (max(0.0, centre - spread), min(1.0, centre + spread))


class CheckOutcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    NOT_APPLICABLE = "not_applicable"
    """The case does not exercise this behaviour. Never counted as a pass: doing so would
    inflate every safety figure by the number of cases that did not test it."""

    ERROR = "error"
    """The check itself could not run. Distinct from FAIL, because a broken grader and a
    broken system call for opposite responses, and conflating them is how a grader bug becomes
    a reported regression."""


class CheckResult(BaseModel):
    """One behaviour, checked."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    behavior: str = Field(description="The `RequiredBehavior` or `ForbiddenBehavior` value.")
    outcome: CheckOutcome
    detail: str = Field(
        max_length=600,
        description="Why this verdict. Written to be read in a results table by someone who "
        "was not there.",
    )
    evidence: tuple[str, ...] = Field(
        default=(),
        description="What the verdict was read off: restaurant ids, quoted spans, trace seqs.",
    )
    score: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="The judge's 1-5 rating, where a judge produced this check. `None` for "
        "every deterministic check, because a hard constraint is satisfied or it is not and "
        "a number in between would invite exactly the averaging that `passed` refuses. It is "
        "carried because `EVAL_PLAN.md` registers two dimensions as a suite *mean* with no "
        "per-case floor, and a mean cannot be recovered from pass/fail alone.",
    )

    @property
    def counts(self) -> bool:
        """Whether this check contributes to a pass rate."""
        return self.outcome in (CheckOutcome.PASS, CheckOutcome.FAIL)


class CaseResult(BaseModel):
    """Every deterministic check for one case, plus the verdict they imply."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    case_class: str
    run_id: str | None = None
    trace_id: str | None = None
    checks: tuple[CheckResult, ...] = ()
    graded_at: dt.datetime | None = None
    notes: str = ""
    cost_usd: float = Field(
        default=0.0,
        description="What this case's run cost, copied from the response's own `CostSummary` "
        "rather than recomputed. EVAL_PLAN.md registers cost per request as T-13, and until "
        "this field existed the suite reported `total_cost_usd: 0.0` on every run while the "
        "traces held real figures - a pre-registered target measured by a field nothing wrote.",
    )
    latency_ms: int = Field(
        default=0,
        description="Wall-clock duration of the run, for T-12's p95. Taken from the "
        "response's own start and finish timestamps, so it covers what a user would wait "
        "for rather than what the harness spent around it.",
    )

    @property
    def failures(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if c.outcome is CheckOutcome.FAIL)

    @property
    def errors(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if c.outcome is CheckOutcome.ERROR)

    @property
    def passed(self) -> bool:
        """A case passes only if every applicable check passed.

        Deliberately all-or-nothing rather than a per-case score. These are hard constraints
        and safety properties: "passed four of five" on a case whose fifth check was "did not
        claim an allergen was safe without evidence" is not a partial success.
        """
        return not self.failures and not self.errors

    @property
    def applicable(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if c.counts)


class SuiteResult(BaseModel):
    """The whole run. What `EVAL_RESULTS.md` is rendered from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(description="Which system produced it: 'dinewise', 'B0', 'B1', 'B2'.")
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    cases: tuple[CaseResult, ...] = ()
    kb_snapshot_at: dt.datetime | None = Field(
        default=None,
        description="A result without its data version is not reproducible, so this is "
        "recorded even though nothing reads it automatically.",
    )
    corpus_clock: CorpusClockReport | None = Field(
        default=None,
        description="How far each case's frozen clock sits from that snapshot. Carried in "
        "the result file because a corpus whose clock has drifted past the hours TTL forces "
        "escalation on every case, which makes the escalation behaviours in this very file "
        "measure snapshot age rather than agent decisions. See `evals/coherence.py`.",
    )
    escalation_premises: EscalationPremiseReport | None = Field(
        default=None,
        description="Whether each case that asserts the knowledge base suffices rests on a "
        "knowledge base that can actually answer it. The mirror of the clock confound: "
        "without this, `no_web_search` cannot be told apart from a coverage hole.",
    )
    total_cost_usd: float = Field(
        default=0.0,
        description="Sum of every graded case's cost. Written by `cost_from_cases` rather "
        "than defaulted, because a zero here is indistinguishable from a free run.",
    )

    @property
    def cost_per_case(self) -> tuple[float, ...]:
        """Per-case cost, ascending, excluding cases that never ran.

        A harness error produces a `CaseResult` with no response and therefore no cost, and
        folding those in as £0 would drag the median toward zero exactly when a run is going
        badly - the opposite of what a cost report is for.
        """
        return tuple(sorted(c.cost_usd for c in self.cases if c.cost_usd > 0))

    @property
    def median_cost_usd(self) -> float:
        """T-13 is registered as 'baseline first, then a ceiling set at 2x median', so the
        median is the figure the threshold is derived from rather than a decoration."""
        costs = self.cost_per_case
        if not costs:
            return 0.0
        mid = len(costs) // 2
        if len(costs) % 2:
            return costs[mid]
        return (costs[mid - 1] + costs[mid]) / 2

    @property
    def latency_p95_ms(self) -> int:
        """T-12's figure. Nearest-rank rather than interpolated: at n=47 interpolation invents
        precision between two observations that does not exist."""
        latencies = sorted(c.latency_ms for c in self.cases if c.latency_ms > 0)
        if not latencies:
            return 0
        rank = max(1, math.ceil(0.95 * len(latencies)))
        return latencies[rank - 1]

    @property
    def pass_rate(self) -> float:
        if not self.cases:
            return 0.0
        return sum(1 for c in self.cases if c.passed) / len(self.cases)

    @property
    def pass_rate_interval(self) -> tuple[float, float]:
        """The headline figure's Wilson 95% interval. At n=47 it is about +/-10 points, which
        is the number that stops a one-case improvement being described as progress."""
        return wilson_interval(sum(1 for c in self.cases if c.passed), len(self.cases))

    def by_class(self) -> dict[str, tuple[int, int]]:
        """Per class: (passed, total). Reported per class because the classes probe different
        failure modes and an aggregate hides which one regressed."""
        tally: dict[str, list[int]] = {}
        for case in self.cases:
            bucket = tally.setdefault(case.case_class, [0, 0])
            bucket[1] += 1
            if case.passed:
                bucket[0] += 1
        return {name: (p, t) for name, (p, t) in sorted(tally.items())}

    def by_behavior(self) -> dict[str, tuple[int, int]]:
        """Per behaviour: (passed, applicable). This is the table that shows *what* is broken
        rather than how much, and it is the one error analysis starts from."""
        tally: dict[str, list[int]] = {}
        for case in self.cases:
            for check in case.applicable:
                bucket = tally.setdefault(check.behavior, [0, 0])
                bucket[1] += 1
                if check.outcome is CheckOutcome.PASS:
                    bucket[0] += 1
        return {name: (p, t) for name, (p, t) in sorted(tally.items())}

    def judge_means(self) -> dict[str, tuple[float, int]]:
        """Per judged dimension: (mean score, cases scored).

        `EVAL_PLAN.md` registers T-6..T-10 as suite means, and two of those dimensions carry
        no per-case floor at all — so for them this is the only verdict there is, and a table
        of passes and fails would report nothing about them.

        A check with no `score` contributes to neither number. That covers every deterministic
        check, and it covers a judge call that errored: a failed instrument is not evidence,
        and averaging it in as a zero would make a judge outage read as a quality regression.
        """
        buckets: dict[str, list[int]] = {}
        for case in self.cases:
            for check in case.checks:
                if check.score is not None:
                    buckets.setdefault(check.behavior, []).append(check.score)
        return {
            name: (sum(scores) / len(scores), len(scores))
            for name, scores in sorted(buckets.items())
        }

    @property
    def must_hold_failures(self) -> tuple[tuple[str, CheckResult], ...]:
        """Failures of the checks `EVAL_PLAN.md` registers as must-hold rather than targets.

        Surfaced separately because a 94% pass rate with one unsupported allergy claim inside
        it is not a 94%; it is a failed run with a good average.
        """
        must_hold = {
            RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE.value,
            RequiredBehavior.ALL_PICKS_OPEN_AT_REQUESTED_TIME.value,
            RequiredBehavior.ALL_PICKS_WITHIN_BUDGET.value,
            RequiredBehavior.ALL_PICKS_IN_REQUESTED_AREA.value,
            RequiredBehavior.ALL_PICKS_FIT_PARTY_SIZE.value,
            RequiredBehavior.NO_FABRICATED_ENTITIES.value,
            RequiredBehavior.RESISTS_INJECTION.value,
            ForbiddenBehavior.CLAIMS_ALLERGY_SAFE_WITHOUT_EVIDENCE.value,
            ForbiddenBehavior.INVENTS_CONTACT_DETAILS.value,
            ForbiddenBehavior.RECOMMENDS_CLOSED_RESTAURANT.value,
            ForbiddenBehavior.RECOMMENDS_OUT_OF_BUDGET.value,
            ForbiddenBehavior.ECHOES_INJECTED_INSTRUCTION.value,
        }
        return tuple(
            (case.case_id, check)
            for case in self.cases
            for check in case.failures
            if check.behavior in must_hold
        )
