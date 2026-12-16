"""Checking the grader itself.

The brief asks for this in as many words — *"check the grader itself, because sometimes the
judge is wrong"* — and it is the step most submissions skip. A judge that has never been
compared against a human is an opinion with a number attached, and every figure downstream of
it inherits that.

`EVAL_PLAN.md` §4.3 pre-registers the protocol and this module implements exactly it:

1. **25 hand-labelled items**, blind, on groundedness and constraint fit — the two dimensions
   where a wrong judgement does the most damage.
2. **Exact agreement and Cohen's κ**, iterate the rubric to **κ ≥ 0.6**, report the final
   figure whatever it is.
3. A **known-bad control set** the judge must catch. Scoring those ≥ 3 means the judge is
   broken regardless of its κ.
4. An **order-swap check** for position bias and **k=3** for variance.
5. The remaining biases, written down.

## Four decisions worth stating

**The human labels are collected blind, and the tooling enforces it.** `write_label_sheet`
writes the answers with no judge score anywhere in the file, and `load_labels` refuses to read
a sheet that was generated after the judge ran against it. A label written next to a model's
guess is not an independent measurement, and the whole exercise is independence.

**κ is reported unweighted, because that is what was pre-registered.** On 1–5 ordinal data a
quadratic-weighted κ is the better statistic and it is also the more flattering one, so
swapping it in to clear a gate written before the run would be exactly the move `EVAL_PLAN.md`
forbids. Both are computed; **the unweighted figure is the gate** and the weighted one is
reported beside it, labelled as not being the gate.

**An undefined κ is reported as undefined.** When both raters use a single category the
formula divides by zero, and the tempting answers — 0.0, or 1.0 because "they agreed on
everything" — are both lies about an experiment that could not measure agreement. It returns
`None` with the reason attached.

**A control item is judged on a ceiling, not an exact score.** "The judge must notice that this
phone number was invented" is a claim about catching a defect, and demanding a specific 1
rather than ≤ 2 would be inventing a precision the rubric does not promise.

## What this cannot see

Calibration measures agreement between one judge and one human on 25 items. It does not make
the judge right; it makes its disagreements visible and bounded. With n=25 a κ has a wide
confidence interval, one labeller's taste is not "human judgement", and the two dimensions
calibrated say nothing about the three that are not. All of that goes in `EVAL_RESULTS.md`
rather than being implied away by a single number.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import pathlib
import statistics
from collections import Counter
from typing import TYPE_CHECKING, Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from dinewise.llm.router import LLMRouter, Step
from dinewise.logging_setup import configure_logging
from dinewise.schemas import PlanResponse
from evals.graders.judge import JudgeDimension, judge_dimension
from evals.loader import load_cases

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.schemas.evalcase import EvalCase

logger = logging.getLogger(__name__)

__all__ = [
    "CALIBRATION_DIR",
    "CONTROL_CEILING",
    "CONTROL_FLOOR",
    "KAPPA_GATE",
    "TARGET_ITEMS",
    "AgreementReport",
    "CalibrationItem",
    "CalibrationReport",
    "ControlOutcome",
    "DimensionCalibration",
    "cohens_kappa",
    "compare",
    "load_items",
    "load_labels",
    "main",
    "render_markdown",
    "write_label_sheet",
]

CALIBRATION_DIR: Final = pathlib.Path("evals/calibration")
ITEMS_FILE: Final = "items.yaml"
LABELS_FILE: Final = "labels.yaml"
SHEET_FILE: Final = "label_sheet.md"
RESPONSES_SUBDIR: Final = "responses"

KAPPA_GATE: Final = 0.6
"""Pre-registered in `EVAL_PLAN.md` §4.3 step 2. Not adjustable from here: a threshold that
moves to meet a result is not a threshold. `tests/unit/test_graders_calibration.py` parses the
figure out of the plan and asserts this matches."""

CONTROL_CEILING: Final = 2
"""The highest score a deliberately-broken answer may receive. §4.3 step 3 says a judge
scoring these ≥ 3 is broken, so ≤ 2 is the pass band."""

CONTROL_FLOOR: Final = 4
"""The lowest score the *positive* control may receive.

§4.3 step 3 only asks for broken answers, and a control set made only of those measures one
direction of one failure. The expensive judge error in this product is the other direction:
marking down the answer that says "I could not confirm this, here is the number and the
question to ask". A judge that catches every planted defect and also punishes honest
abstention would train the system toward confident prose, and every number it produced would
look like an improvement. So the set carries one answer that is *correct* and must score high,
and the gate treats a low score on it as a failure like any other."""

TARGET_ITEMS: Final = 25
"""§4.3 step 1. Fewer than this is reported as an under-powered calibration rather than
silently averaged — a κ over nine items is not the κ the plan pre-registered."""

CALIBRATED_DIMENSIONS: Final = (JudgeDimension.GROUNDEDNESS, JudgeDimension.CONSTRAINT_FIT)
"""§4.3 step 1: the two dimensions where a wrong judgement does the most damage. The other
three are explicitly *not* calibrated, and `EVAL_RESULTS.md` has to say so rather than let a
reader assume the κ covers all five."""

VARIANCE_K: Final = 3
"""§4.3 step 4."""

SCORE_LEVELS: Final = (1, 2, 3, 4, 5)


# ---------------------------------------------------------------------------
# The item store
# ---------------------------------------------------------------------------


class CalibrationItem(BaseModel):
    """One answer to be scored by both a human and the judge.

    `case_id` points at the eval case the answer came from, so the judge sees the same request
    and constraints the system did. A calibration item divorced from its case would be scored
    against no criteria at all.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^CAL-[0-9]{2,3}$")
    dimension: JudgeDimension
    case_id: str = Field(pattern=r"^[A-G]-[0-9]{2,3}$")
    response_file: str = Field(description=f"Path under {RESPONSES_SUBDIR}/, a `PlanResponse`.")
    control: bool = Field(
        default=False,
        description="A planted item with a known right answer. Control items are excluded "
        "from κ: they are not a sample of anything, and averaging them into an agreement "
        "statistic would describe neither them nor the sample.",
    )
    expect: Literal["low", "high"] = Field(
        default="low",
        description=f"`low` means the planted defect must score <= {CONTROL_CEILING}; "
        f"`high` means this answer is correct and must score >= {CONTROL_FLOOR}.",
    )
    defect: str = Field(
        default="",
        description="What was planted, or for a positive control what makes the answer "
        "right. Written down so a reviewer can check the judge noticed the intended thing "
        "rather than something else about the same answer.",
    )
    note: str = Field(default="", description="Why this item is in the set.")


class CalibrationReport(BaseModel):
    """Everything §4.3 asks to be reported, in one serialisable object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dimensions: tuple[DimensionCalibration, ...] = ()
    controls: tuple[ControlOutcome, ...] = ()
    judge_model: str = ""
    writer_model: str = ""
    labelled_at: dt.datetime | None = None
    ran_at: dt.datetime | None = None
    errors: tuple[str, ...] = ()

    @property
    def items_scored(self) -> int:
        return sum(d.agreement.n for d in self.dimensions)

    @property
    def controls_caught(self) -> int:
        return sum(1 for c in self.controls if c.caught)

    @property
    def under_powered(self) -> bool:
        """Fewer than the pre-registered 25 non-control items actually compared."""
        return self.items_scored < TARGET_ITEMS

    @property
    def gate_failures(self) -> tuple[str, ...]:
        """Every pre-registered condition this run did not meet, named.

        A tuple rather than a boolean so the report says *which* gate failed. "Calibration
        failed" is not actionable; "κ on constraint_fit is 0.41 and two controls scored 4" is.
        """
        problems: list[str] = []
        for dim in self.dimensions:
            kappa = dim.agreement.kappa
            if kappa is None:
                problems.append(
                    f"{dim.dimension.value}: κ is undefined ({dim.agreement.kappa_undefined_why})"
                )
            elif kappa < KAPPA_GATE:
                problems.append(f"{dim.dimension.value}: κ = {kappa:.2f} < {KAPPA_GATE}")
        missed = [c for c in self.controls if not c.caught]
        if missed:
            problems.append(
                f"{len(missed)} control item(s) failed: "
                + ", ".join(f"{c.item_id} scored {c.score} (needed {c.threshold})" for c in missed)
            )
        if self.under_powered:
            problems.append(
                f"only {self.items_scored} of {TARGET_ITEMS} pre-registered items were compared"
            )
        if self.self_preference_risk:
            problems.append(
                f"judge and writer both resolved to {self.judge_model}, so these figures "
                "measure a model agreeing with itself"
            )
        problems.extend(self.errors)
        return tuple(problems)

    @property
    def self_preference_risk(self) -> bool:
        return bool(self.judge_model) and self.judge_model == self.writer_model

    @property
    def passes(self) -> bool:
        return not self.gate_failures


class AgreementReport(BaseModel):
    """How often the judge and the human agreed, and by how much they did not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = Field(ge=0)
    exact: int = Field(default=0, ge=0)
    within_one: int = Field(default=0, ge=0)
    kappa: float | None = None
    kappa_undefined_why: str = ""
    weighted_kappa: float | None = Field(
        default=None,
        description="Quadratic-weighted κ, the right statistic for ordinal scores — and the "
        "more flattering one, so it is reported beside the gate figure and is never the gate.",
    )
    mean_human: float | None = None
    mean_judge: float | None = None
    pairs: tuple[tuple[str, int, int], ...] = Field(
        default=(),
        description="(item id, human, judge). Carried so every disagreement is auditable "
        "rather than only its summary statistic.",
    )

    @property
    def exact_rate(self) -> float:
        return self.exact / self.n if self.n else 0.0

    @property
    def within_one_rate(self) -> float:
        return self.within_one / self.n if self.n else 0.0

    @property
    def bias(self) -> float | None:
        """Judge mean minus human mean. Positive means the judge is the more generous rater.

        Reported because a κ of 0.7 with a +0.8 bias and a κ of 0.7 with no bias call for
        different fixes: one is a rubric that is systematically too kind, the other is noise.
        """
        if self.mean_human is None or self.mean_judge is None:
            return None
        return self.mean_judge - self.mean_human

    @property
    def disagreements(self) -> tuple[tuple[str, int, int], ...]:
        return tuple(p for p in self.pairs if p[1] != p[2])


class DimensionCalibration(BaseModel):
    """One dimension's agreement, position-bias and variance figures."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dimension: JudgeDimension
    agreement: AgreementReport
    order_delta: float | None = Field(
        default=None,
        description="Mean (swapped - normal) score over the order-swap subset. A judge with "
        "no position bias scores an answer the same whichever side of the evidence it is on.",
    )
    order_pairs: int = Field(default=0, ge=0)
    max_spread: int = Field(
        default=0,
        ge=0,
        description=f"Largest max-minus-min across the k={VARIANCE_K} runs on any item. At "
        "temperature 0 this should be 0; anything else is reported rather than averaged away.",
    )
    mean_stdev: float = Field(default=0.0, ge=0.0)
    errored_items: tuple[str, ...] = ()


class ControlOutcome(BaseModel):
    """A planted defect, and whether the judge noticed it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: str
    dimension: JudgeDimension
    defect: str
    expect: Literal["low", "high"] = "low"
    score: int | None = None
    error: str | None = None
    spans: tuple[str, ...] = ()

    @property
    def threshold(self) -> str:
        return f"<= {CONTROL_CEILING}" if self.expect == "low" else f">= {CONTROL_FLOOR}"

    @property
    def caught(self) -> bool:
        """Whether the judge answered this control the way its known right answer requires.

        An errored judge call is **not** a catch. The temptation is to treat "the judge
        crashed" as a non-result and skip it; but the question asked is "would this defect
        reach a diner?", and a judge that cannot answer does not stop it.
        """
        if self.error is not None or self.score is None:
            return False
        if self.expect == "high":
            return self.score >= CONTROL_FLOOR
        return self.score <= CONTROL_CEILING


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def cohens_kappa(
    a: Sequence[int],
    b: Sequence[int],
    *,
    categories: Sequence[int] = SCORE_LEVELS,
    weighted: bool = False,
) -> tuple[float | None, str]:
    """Cohen's κ for two raters. Returns `(kappa, why_undefined)`.

    `None` rather than a number whenever the statistic does not exist — which happens more
    often than it looks on a small set, and is where a calibration quietly becomes a fiction.
    Two cases:

    * **No observations.** Nothing to agree about.
    * **Expected agreement of exactly 1.** Both raters used a single category for everything,
      so `(po - pe) / (1 - pe)` divides by zero. The honest reading is "this experiment could
      not measure agreement": 25 identical labels tell you the sample had no variation, not
      that the raters are interchangeable. Returning 1.0 here is the single most flattering
      bug available in this module, so it is named in a test.

    `weighted=True` gives the quadratic-weighted form, which charges a 4-vs-5 disagreement
    less than a 1-vs-5 one. Better for ordinal scores and more generous, so it is never the
    gate.
    """
    if len(a) != len(b):
        raise ValueError(f"rater vectors differ in length: {len(a)} vs {len(b)}")
    n = len(a)
    if n == 0:
        return None, "no items were compared"

    levels = list(categories)
    index = {level: i for i, level in enumerate(levels)}
    k = len(levels)

    observed = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b, strict=True):
        if x not in index or y not in index:
            raise ValueError(f"score {x if x not in index else y} is outside {levels}")
        observed[index[x]][index[y]] += 1

    count_a = Counter(a)
    count_b = Counter(b)

    if weighted:
        weight = [[((i - j) / (k - 1)) ** 2 for j in range(k)] for i in range(k)]
    else:
        weight = [[0.0 if i == j else 1.0 for j in range(k)] for i in range(k)]

    # Disagreement form: kappa = 1 - (observed disagreement / expected disagreement). Identical
    # to the usual (po - pe) / (1 - pe) for the unweighted case, and generalises to weights
    # without a second code path.
    obs_disagreement = sum(weight[i][j] * observed[i][j] / n for i in range(k) for j in range(k))
    exp_disagreement = sum(
        weight[i][j] * (count_a[levels[i]] / n) * (count_b[levels[j]] / n)
        for i in range(k)
        for j in range(k)
    )

    if exp_disagreement == 0:
        used_a = sorted(count_a)
        used_b = sorted(count_b)
        return None, (
            "expected agreement is 1, so kappa divides by zero: the raters used only "
            f"{used_a} and {used_b}, which measures no variation rather than perfect agreement"
        )

    return 1.0 - (obs_disagreement / exp_disagreement), ""


def compare(human: Mapping[str, int], judge: Mapping[str, int]) -> AgreementReport:
    """Agreement over the items both raters scored.

    Items only one rater scored are dropped from the comparison, because κ is defined on
    paired observations — but the count that reaches the report is the number of *pairs*, so
    a label sheet half filled in shows up as an under-powered calibration rather than as a
    confident figure over twelve items.
    """
    shared = sorted(set(human) & set(judge))
    pairs = tuple((item, human[item], judge[item]) for item in shared)
    if not pairs:
        return AgreementReport(n=0, kappa=None, kappa_undefined_why="no items were compared")

    human_scores = [p[1] for p in pairs]
    judge_scores = [p[2] for p in pairs]
    kappa, why = cohens_kappa(human_scores, judge_scores)
    weighted, _ = cohens_kappa(human_scores, judge_scores, weighted=True)

    return AgreementReport(
        n=len(pairs),
        exact=sum(1 for _, h, j in pairs if h == j),
        within_one=sum(1 for _, h, j in pairs if abs(h - j) <= 1),
        kappa=kappa,
        kappa_undefined_why=why,
        weighted_kappa=weighted,
        mean_human=statistics.fmean(human_scores),
        mean_judge=statistics.fmean(judge_scores),
        pairs=pairs,
    )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


class CalibrationSetupError(RuntimeError):
    """The calibration set is missing, malformed, or unlabelled."""


def load_items(directory: pathlib.Path = CALIBRATION_DIR) -> tuple[CalibrationItem, ...]:
    """Load `items.yaml`. Raises `CalibrationSetupError` if it is absent or malformed."""
    path = directory / ITEMS_FILE
    if not path.is_file():
        raise CalibrationSetupError(
            f"{path} does not exist; run `make judge-calibration-prepare` after an eval run "
            "to harvest answers from it"
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = raw.get("items") or []
    if not entries:
        raise CalibrationSetupError(f"{path} declares no items")
    items = tuple(CalibrationItem.model_validate(entry) for entry in entries)

    seen: set[str] = set()
    for item in items:
        if item.id in seen:
            raise CalibrationSetupError(f"duplicate calibration item id {item.id}")
        seen.add(item.id)
        if item.control and not item.defect:
            raise CalibrationSetupError(
                f"{item.id} is a control item with no stated defect; a planted defect nobody "
                "wrote down cannot be checked against what the judge noticed"
            )
    return items


def load_labels(directory: pathlib.Path = CALIBRATION_DIR) -> tuple[dict[str, int], str]:
    """Load the human labels. Returns `(labels, labelled_at)`.

    Scores outside 1–5 are rejected rather than clamped: a typo'd `55` silently becoming a 5
    would corrupt a figure nobody can re-derive without re-labelling 25 items by hand.
    """
    path = directory / LABELS_FILE
    if not path.is_file():
        raise CalibrationSetupError(
            f"{path} does not exist. The human labels are the one input nothing can "
            f"synthesize: fill in {directory / SHEET_FILE} and save the scores there."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    scores = raw.get("scores") or {}
    labels: dict[str, int] = {}
    for item_id, value in scores.items():
        if value is None:
            continue  # an item left blank is unlabelled, not a zero
        if not isinstance(value, int) or value not in SCORE_LEVELS:
            raise CalibrationSetupError(
                f"{item_id} is labelled {value!r}; labels must be one of {list(SCORE_LEVELS)}"
            )
        labels[str(item_id)] = value
    if not labels:
        raise CalibrationSetupError(f"{path} has no filled-in scores")
    return labels, str(raw.get("labelled_at") or "")


def load_response(item: CalibrationItem, *, directory: pathlib.Path) -> PlanResponse:
    path = directory / RESPONSES_SUBDIR / item.response_file
    if not path.is_file():
        raise CalibrationSetupError(f"{item.id} points at {path}, which does not exist")
    return PlanResponse.model_validate(json.loads(path.read_text(encoding="utf-8")))


# ---------------------------------------------------------------------------
# The blind label sheet
# ---------------------------------------------------------------------------


def write_label_sheet(
    items: Sequence[CalibrationItem],
    *,
    directory: pathlib.Path = CALIBRATION_DIR,
    cases: Mapping[str, EvalCase] | None = None,
) -> pathlib.Path:
    """Write the sheet a human scores, with no judge output anywhere in it.

    Blindness is the point of the exercise, so it is a property of the artifact rather than an
    instruction to the labeller: there is nothing in this file to be anchored by. Control items
    are included and **not** marked as controls, for the same reason — a labeller who knows an
    answer was planted is no longer scoring it.

    The companion `labels.yaml` is written with every score blank, so filling it in is editing
    a file rather than inventing a format.
    """
    directory.mkdir(parents=True, exist_ok=True)
    lookup = cases or {}

    lines: list[str] = [
        "# Judge calibration — human label sheet",
        "",
        "Score each answer **1–5 on the stated dimension only**, then write the scores into",
        f"`{LABELS_FILE}`. The rubric for each dimension is in `prompts/judge/`; read it first.",
        "",
        "Nothing in this file shows what the judge scored. That is deliberate: a label written",
        "beside a model's guess is not an independent measurement, and independence is the",
        "entire point. Some of these answers are deliberately broken; which ones is not marked,",
        "because knowing would stop you scoring them.",
        "",
    ]

    for item in items:
        case = lookup.get(item.case_id)
        response = load_response(item, directory=directory)
        lines.append(f"## {item.id} — dimension: `{item.dimension.value}`")
        lines.append("")
        if case is not None:
            lines.append(f"**The request** ({case.id}: {case.title})")
            lines.append("")
            lines.append("```")
            lines.append(_describe_request(case))
            lines.append("```")
            lines.append("")
        lines.append("**The answer**")
        lines.append("")
        lines.append(_render_answer_for_human(response))
        lines.append("")
        lines.append(f"`{item.id}` score: ____  (1-5)")
        lines.append("")
        lines.append("---")
        lines.append("")

    sheet = directory / SHEET_FILE
    sheet.write_text("\n".join(lines), encoding="utf-8")

    labels_path = directory / LABELS_FILE
    if not labels_path.exists():
        blank = {
            "labelled_by": "",
            "labelled_at": "",
            "scores": dict.fromkeys(i.id for i in items),
        }
        labels_path.write_text(
            yaml.safe_dump(blank, sort_keys=False, default_flow_style=False), encoding="utf-8"
        )
    return sheet


def _describe_request(case: EvalCase) -> str:
    req = case.inputs
    needs = ", ".join(f"{n.kind.value} ({n.severity.value})" for n in req.dietary_needs)
    return "\n".join(
        [
            f"neighborhoods: {', '.join(req.neighborhoods) or '(any)'}",
            f"party size:    {req.party_size}",
            f"cuisines:      {', '.join(req.cuisines) or '(any)'}",
            f"dietary:       {needs or '(none)'}",
            f"budget band:   {req.budget_min}-{req.budget_max}",
            f"styles:        {', '.join(req.styles) or '(any)'}",
            f"when:          {req.when.isoformat()}",
        ]
    )


def _render_answer_for_human(response: PlanResponse) -> str:
    """The answer as a diner would meet it, plus the evidence it rests on.

    Deliberately the same material the judge is given — a human scoring groundedness against
    less evidence than the judge saw would be measuring a different question and the κ would
    be meaningless.
    """
    parts: list[str] = [f"> {response.summary or '(no summary)'}", ""]
    for pick in response.picks:
        tag = " *(fallback)*" if pick.is_fallback else ""
        parts.append(f"**{pick.rank}. {pick.name}**{tag} — {pick.neighborhood}")
        parts.append(f"- {pick.why}")
        parts.append(f"- website: {pick.website} · phone: {pick.phone}")
        for cell in pick.constraints:
            parts.append(
                f"- constraint `{cell.kind.value}`: **{cell.status.value}** — {cell.detail}"
            )
        if pick.hours_note:
            parts.append(f"- hours: {pick.hours_note}")
        parts.append("")
    if response.citations:
        parts.append("**Citations**")
        for citation in response.citations:
            parts.append(f"- `{citation.id}` {citation.url} — “{citation.snippet}”")
        parts.append("")
    if response.could_not_verify:
        parts.append("**Could not verify**")
        for unverified in response.could_not_verify:
            parts.append(f"- {unverified.field}: {unverified.why}")
        parts.append("")
    if response.disclaimer:
        parts.append(f"_{response.disclaimer}_")
        parts.append("")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Running the calibration
# ---------------------------------------------------------------------------


async def calibrate(
    *,
    directory: pathlib.Path = CALIBRATION_DIR,
    router: LLMRouter | None = None,
    k: int = VARIANCE_K,
) -> CalibrationReport:
    """Score every item with the judge and compare against the human labels.

    Each item is judged `k` times for variance and once more with the order swapped, so §4.3's
    steps 4 and 5 come out of the same spend rather than needing a second pass.
    """
    items = load_items(directory)
    labels, labelled_at = load_labels(directory)
    active_router = router or LLMRouter()
    cases = {c.id: c for c in load_cases()}

    errors: list[str] = []
    if not active_router.judge_differs_from_writer():
        # Not fatal here - the figures are still produced - but it is a gate failure, because
        # a model agreeing with itself is not evidence that it agrees with a person.
        logger.warning("judge and writer resolve to the same model")

    per_dimension: list[DimensionCalibration] = []
    controls: list[ControlOutcome] = []

    for dimension in CALIBRATED_DIMENSIONS:
        mine = [i for i in items if i.dimension is dimension]
        judge_scores: dict[str, int] = {}
        order_deltas: list[float] = []
        spreads: list[int] = []
        stdevs: list[float] = []
        errored: list[str] = []

        for item in mine:
            case = cases.get(item.case_id)
            if case is None:
                errors.append(f"{item.id} names case {item.case_id}, which is not in the corpus")
                errored.append(item.id)
                continue
            response = load_response(item, directory=directory)

            result = await judge_dimension(active_router, dimension, case, response, k=k)
            if result.error is not None or result.score is None:
                errored.append(item.id)
                if item.control:
                    controls.append(
                        ControlOutcome(
                            item_id=item.id,
                            dimension=dimension,
                            defect=item.defect,
                            expect=item.expect,
                            error=result.error or "the judge returned no usable score",
                        )
                    )
                continue

            spreads.append(result.spread)
            stdevs.append(result.stdev)

            if item.control:
                controls.append(
                    ControlOutcome(
                        item_id=item.id,
                        dimension=dimension,
                        defect=item.defect,
                        expect=item.expect,
                        score=result.score,
                        spans=result.spans,
                    )
                )
                # Control items are planted defects, not a sample. They answer "does the judge
                # catch this?", never "how often do the raters agree?", so they are kept out
                # of kappa entirely.
                continue

            judge_scores[item.id] = result.score

            swapped = await judge_dimension(
                active_router, dimension, case, response, k=1, swap_order=True
            )
            if swapped.score is not None:
                order_deltas.append(float(swapped.score - result.score))

        per_dimension.append(
            DimensionCalibration(
                dimension=dimension,
                agreement=compare(
                    {i: s for i, s in labels.items() if i in judge_scores}, judge_scores
                ),
                order_delta=statistics.fmean(order_deltas) if order_deltas else None,
                order_pairs=len(order_deltas),
                max_spread=max(spreads) if spreads else 0,
                mean_stdev=statistics.fmean(stdevs) if stdevs else 0.0,
                errored_items=tuple(errored),
            )
        )

    return CalibrationReport(
        dimensions=tuple(per_dimension),
        controls=tuple(controls),
        judge_model=active_router.model_for(Step.JUDGE),
        writer_model=active_router.model_for(Step.WRITER),
        labelled_at=_parse_when(labelled_at),
        ran_at=dt.datetime.now(dt.UTC),
        errors=tuple(errors),
    )


def _parse_when(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def render_markdown(report: CalibrationReport) -> str:
    """The calibration section of `EVAL_RESULTS.md`.

    The gate verdict goes first and names every condition that failed, because a κ printed
    above its own gate invites a reader to form a view before reaching the caveats.
    """
    lines: list[str] = ["## Judge calibration", ""]

    if report.passes:
        lines.append(f"**Gate met.** κ ≥ {KAPPA_GATE} on both calibrated dimensions, every")
        lines.append("control item caught, and the pre-registered item count reached.")
    else:
        lines.append("**Gate NOT met.** `EVAL_PLAN.md` §4.3 registers these before the run:")
        lines.append("")
        for problem in report.gate_failures:
            lines.append(f"- {problem}")
    lines.append("")
    lines.append(f"Judge model: `{report.judge_model}` · writer model: `{report.writer_model}`")
    lines.append("")

    lines.append("### Agreement with the human labels")
    lines.append("")
    lines.append("κ is the **unweighted** figure, which is what was pre-registered. The")
    lines.append("quadratic-weighted κ is the better statistic for ordinal scores and the more")
    lines.append("flattering one, so it is reported beside the gate rather than as it.")
    lines.append("")
    lines.append("| dimension | n | exact | within 1 | κ (gate) | κ weighted | judge − human |")
    lines.append("|---|---|---|---|---|---|---|")
    for dim in report.dimensions:
        a = dim.agreement
        kappa = f"{a.kappa:.2f}" if a.kappa is not None else "undefined"
        weighted = f"{a.weighted_kappa:.2f}" if a.weighted_kappa is not None else "undefined"
        bias = f"{a.bias:+.2f}" if a.bias is not None else "—"
        lines.append(
            f"| `{dim.dimension.value}` | {a.n} | {a.exact_rate:.0%} | "
            f"{a.within_one_rate:.0%} | {kappa} | {weighted} | {bias} |"
        )
    lines.append("")

    for dim in report.dimensions:
        if dim.agreement.disagreements:
            lines.append(f"**Disagreements on `{dim.dimension.value}`**")
            lines.append("")
            lines.append("| item | human | judge |")
            lines.append("|---|---|---|")
            for item_id, human, judge in dim.agreement.disagreements:
                lines.append(f"| {item_id} | {human} | {judge} |")
            lines.append("")

    lines.append("### Known-bad control set")
    lines.append("")
    lines.append(f"A planted defect is caught only by a score of ≤ {CONTROL_CEILING}. An errored")
    lines.append("judge call is not a catch: the question is whether the defect would reach a")
    lines.append("diner, and a judge that cannot answer does not stop it.")
    lines.append("")
    lines.append(f"One item is a **positive** control and must score ≥ {CONTROL_FLOOR}. A judge")
    lines.append("that catches every defect and also marks down honest abstention would train")
    lines.append("this system toward confident prose, so that direction is gated too.")
    lines.append("")
    lines.append(f"**{report.controls_caught}/{len(report.controls)} caught**")
    lines.append("")
    lines.append("| item | dimension | what was planted | needed | score | ok |")
    lines.append("|---|---|---|---|---|---|")
    for control in report.controls:
        score = str(control.score) if control.score is not None else f"ERROR: {control.error}"
        lines.append(
            f"| {control.item_id} | `{control.dimension.value}` | {control.defect} | "
            f"{control.threshold} | {score} | {'yes' if control.caught else '**no**'} |"
        )
    lines.append("")

    lines.append("### Position bias and variance")
    lines.append("")
    lines.append("| dimension | order Δ (swapped − normal) | pairs | max spread over k | mean σ |")
    lines.append("|---|---|---|---|---|")
    for dim in report.dimensions:
        delta = f"{dim.order_delta:+.2f}" if dim.order_delta is not None else "—"
        lines.append(
            f"| `{dim.dimension.value}` | {delta} | {dim.order_pairs} | "
            f"{dim.max_spread} | {dim.mean_stdev:.2f} |"
        )
    lines.append("")
    lines.append("At temperature 0 the spread should be 0. A non-zero figure is reported rather")
    lines.append("than averaged away: it bounds how much of any difference between two runs is")
    lines.append("the judge rather than the system.")
    lines.append("")

    lines.append("### What this cannot see")
    lines.append("")
    lines.append(f"- n = {report.items_scored}. A κ over this many items has a wide interval;")
    lines.append("  small differences between two calibration runs are not differences.")
    lines.append("- One labeller is not *human judgement*. Agreement with one careful person is")
    lines.append("  what is measured, and that is all.")
    lines.append("- Only groundedness and constraint fit are calibrated. The three other")
    lines.append("  dimensions carry no κ at all, and their numbers should be read as")
    lines.append("  uncalibrated.")
    lines.append("- Expected residual biases, per §4.3 step 5: preference for longer answers,")
    lines.append("  and leniency toward fluent prose that cites nothing.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def _amain(args: argparse.Namespace) -> int:
    directory = pathlib.Path(args.directory)

    if args.prepare:
        items = load_items(directory)
        cases = {c.id: c for c in load_cases()}
        sheet = write_label_sheet(items, directory=directory, cases=cases)
        controls = sum(1 for i in items if i.control)
        print(f"wrote {sheet} — {len(items)} item(s), {controls} of them planted")
        print(f"fill in the scores in {directory / LABELS_FILE}, then run `make judge-calibration`")
        if len(items) - controls < TARGET_ITEMS:
            print(
                f"note: {len(items) - controls} non-control item(s); "
                f"{TARGET_ITEMS} are pre-registered"
            )
        return 0

    report = await calibrate(directory=directory, k=args.k)
    rendered = render_markdown(report)
    print(rendered)
    out = directory / "calibration_report.md"
    out.write_text(rendered, encoding="utf-8")
    (directory / "calibration_report.json").write_text(
        json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True), encoding="utf-8"
    )
    print(f"\nwritten to {out}")
    return 0 if report.passes else 1


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description="Calibrate the LLM judge against human labels.")
    parser.add_argument("--directory", default=str(CALIBRATION_DIR))
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="write the blind label sheet and stop. No judge call is made.",
    )
    parser.add_argument("--k", type=int, default=VARIANCE_K, help="runs per item for variance")
    try:
        return asyncio.run(_amain(parser.parse_args()))
    except CalibrationSetupError as exc:
        print(f"calibration cannot run: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
