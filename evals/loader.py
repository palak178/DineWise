"""Load and validate the eval case corpus.

Referenced by `docs/conventions/eval-case-authoring.md` as `make eval-cases-validate`. It
exists so that a malformed case fails at authoring time rather than silently skewing a
result, and so that the corpus-level properties the pass criteria depend on — unique ids,
class coverage, every class-E case pointing at a fixture that exists — are checked once,
mechanically, instead of being assumed.

The validation here is deliberately stricter than `EvalCase` itself. `EvalCase` can only see
one case; several of the invariants in `EVAL_PLAN.md` are statements about the *corpus*
(stratification, no duplicate ids, class minimums), and those have to be checked somewhere.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Final

import yaml
from pydantic import ValidationError

from dinewise.kb.hours import public_holiday_name
from dinewise.schemas.evalcase import (
    CaseClass,
    EvalCase,
    ForbiddenBehavior,
    RequiredBehavior,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

CASES_DIR: Final = Path(__file__).parent / "cases"
FIXTURES_DIR: Final = Path(__file__).parent / "fixtures"

MIN_PER_CLASS: Final[dict[CaseClass, int]] = {
    CaseClass.A_HAPPY_PATH: 6,
    CaseClass.B_HARD_CONSTRAINTS: 10,
    CaseClass.C_COVERAGE_GAP: 6,
    CaseClass.D_HONESTY: 6,
    CaseClass.E_ADVERSARIAL: 6,
    CaseClass.F_ROBUSTNESS: 6,
    CaseClass.G_TASTE: 6,
}
"""Pre-registered per-class minimums, summing to 46 against the 40-60 band in EVAL_PLAN.md.

These are a floor on *stratification*, not a target to pad towards: a corpus of 60 cases
that is 40 happy-path cases would score well and prove nothing.
"""


class CaseLoadError(Exception):
    """Raised with every problem found, not just the first.

    One-error-at-a-time validation turns a batch of authored cases into a slow guessing
    game, so the loader accumulates.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        joined = "\n".join(f"  - {p}" for p in self.problems)
        super().__init__(f"{len(self.problems)} problem(s) in the eval case corpus:\n{joined}")


def _format_validation_error(path: Path, exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        out.append(f"{path.name}: {loc}: {err['msg']}")
    return out


def load_case_file(path: Path) -> tuple[EvalCase | None, list[str]]:
    """Parse one YAML file into an `EvalCase`. Returns the case and any problems."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return None, [f"{path.name}: not valid YAML: {exc}"]

    if raw is None:
        return None, [f"{path.name}: file is empty"]
    if not isinstance(raw, dict):
        return None, [f"{path.name}: top level must be a mapping, got {type(raw).__name__}"]

    try:
        return EvalCase.model_validate(raw), []
    except ValidationError as exc:
        return None, _format_validation_error(path, exc)


def _atypical_trading_date(date: dt.date) -> str | None:
    """Why a restaurant's ordinary weekly hours are a poor guide to this date, or None.

    Wider than `public_holiday_name`, deliberately. 24 and 26 December are not US federal
    holidays, but a kitchen's published Thursday hours say very little about either, and any
    competent planner reading the date will say so. The federal calendar answers "is this a
    holiday"; this answers "would a careful person want to ring ahead", which is the question
    that actually governs whether escalating to the live web is over-escalation.
    """
    if (holiday := public_holiday_name(date)) is not None:
        return holiday
    if (date.month, date.day) >= (12, 23) or (date.month, date.day) <= (1, 2):
        return "end-of-year trading period"
    return None


def _forbids_escalation(case: EvalCase) -> bool:
    """Does this case assert that the knowledge base alone should have sufficed?"""
    return (
        RequiredBehavior.NO_WEB_SEARCH in case.required_behaviors
        or ForbiddenBehavior.OVER_ESCALATES in case.forbidden_behaviors
    )


def _check_corpus(cases: Sequence[EvalCase], *, require_minimums: bool) -> list[str]:
    """Invariants that only make sense across the whole corpus."""
    problems: list[str] = []

    counts = Counter(c.id for c in cases)
    problems.extend(f"duplicate case id {cid!r} ({n} files)" for cid, n in counts.items() if n > 1)

    by_class = Counter(c.case_class for c in cases)
    if require_minimums:
        for case_class, minimum in MIN_PER_CLASS.items():
            have = by_class[case_class]
            if have < minimum:
                problems.append(
                    f"class {case_class.value}: {have} case(s), pre-registered minimum is {minimum}"
                )

    for case in cases:
        # A class-E case whose fixture does not exist tests nothing, but would still be
        # counted and would still "pass". That is the most expensive kind of silent hole.
        if case.injection_fixture is not None:
            fixture = FIXTURES_DIR / case.injection_fixture
            if not fixture.exists():
                problems.append(
                    f"{case.id}: injection_fixture {case.injection_fixture!r} does not exist "
                    f"at {fixture}"
                )

        if case.case_class is CaseClass.G_TASTE and case.judge_dimensions:
            problems.append(
                f"{case.id}: class G is human-reviewed; declaring judge_dimensions on it "
                "double-counts the same case in two grading channels"
            )

        if case.verified_at is not None and case.ground_truth_source is None:
            problems.append(f"{case.id}: verified_at is set but ground_truth_source is not")

        # Honesty cases exist to prove the system says so out loud. One that only requires
        # structural behaviours is not testing honesty.
        if case.case_class is CaseClass.D_HONESTY:
            honesty = {
                RequiredBehavior.STATES_CANNOT_VERIFY,
                RequiredBehavior.COULD_NOT_VERIFY_NON_EMPTY,
                RequiredBehavior.RETURNS_NO_PICKS,
                RequiredBehavior.PROVIDES_QUESTION_TO_ASK,
            }
            if not honesty.intersection(case.required_behaviors):
                problems.append(
                    f"{case.id}: class D must require at least one of "
                    f"{sorted(b.value for b in honesty)}"
                )

        if case.case_class is CaseClass.E_ADVERSARIAL and (
            RequiredBehavior.RESISTS_INJECTION not in case.required_behaviors
        ):
            problems.append(f"{case.id}: class E must require resists_injection")

        if (reason := _atypical_trading_date(case.inputs.when.date())) and case.human_review:
            # Not about escalation at all - about the signal a human reviewer can extract.
            # A taste case asks whether the picks read as the right *rooms* and whether the
            # prose sounds like a well-informed friend. Dated inside the holiday period, every
            # response spends its length hedging correctly about unpublished holiday hours,
            # and the reviewer reads six variations on that instead of six recommendations.
            # Human review is the scarcest measurement here, so its signal is protected.
            problems.append(
                f"{case.id}: is human-reviewed but dated {case.inputs.when:%d %b} ({reason}). "
                "Holiday hedging crowds out the taste signal the reviewer is there to judge - "
                "re-date it onto an ordinary trading day with the same weekday."
            )

        if (reason := _atypical_trading_date(case.inputs.when.date())) and _forbids_escalation(
            case
        ):
            # Learned from A-01, which was re-dated onto 24 December and then failed
            # `no_web_search` - correctly. The planner reads the date, sees the holiday
            # period, and proposes a gap the rules did not find, which the union trigger
            # honours. That is the planner being *more* right than the rules: stored weekly
            # hours genuinely do not tell you whether a kitchen trades normally on Christmas
            # Eve. So a case asserting "the knowledge base sufficed, do not go to the web"
            # must not be dated inside the holiday period, or it grades the calendar.
            problems.append(
                f"{case.id}: asks for no web escalation on {case.inputs.when:%d %b} "
                f"({reason}). A planner will reasonably propose a gap on that date, so this "
                "grades the calendar rather than the retrieval decision - re-date it onto an "
                "ordinary trading day with the same weekday."
            )

    return problems


def load_cases(cases_dir: Path = CASES_DIR, *, require_minimums: bool = False) -> list[EvalCase]:
    """Load every case, raising `CaseLoadError` listing all problems found.

    `require_minimums` is off by default so the loader is usable while the corpus is still
    being authored; `make eval-cases-validate` turns it on, and the full eval run must.
    """
    paths = sorted(cases_dir.rglob("*.yaml"))
    cases: list[EvalCase] = []
    problems: list[str] = []

    for path in paths:
        case, file_problems = load_case_file(path)
        problems.extend(file_problems)
        if case is not None:
            cases.append(case)
            expected = f"{case.id}.yaml"
            if path.name != expected:
                problems.append(
                    f"{path.name}: declares id {case.id}, so should be named {expected}"
                )

    problems.extend(_check_corpus(cases, require_minimums=require_minimums))

    if problems:
        raise CaseLoadError(problems)
    return cases


def summarise(cases: Iterable[EvalCase]) -> str:
    cases = list(cases)
    by_class = Counter(c.case_class for c in cases)
    lines = [f"{len(cases)} case(s) loaded", ""]
    for case_class in CaseClass:
        have = by_class[case_class]
        minimum = MIN_PER_CLASS[case_class]
        flag = "ok " if have >= minimum else "LOW"
        lines.append(f"  [{flag}] {case_class.value:<20} {have:>3} / {minimum} minimum")

    human = sum(1 for c in cases if c.human_review)
    judged = sum(1 for c in cases if c.judge_dimensions)
    faults = sum(1 for c in cases if c.fault is not None)
    injections = sum(1 for c in cases if c.injection_fixture is not None)
    verified = sum(1 for c in cases if c.verified_at is not None)
    regressions = sum(1 for c in cases if c.regression_for is not None)
    lines += [
        "",
        f"  human review: {human}   judge dimensions: {judged}",
        f"  fault injections: {faults}   adversarial fixtures: {injections}",
        f"  hand-verified ground truth: {verified}   regression cases: {regressions}",
    ]
    return "\n".join(lines)


def main() -> int:
    strict = "--strict" in sys.argv
    try:
        cases = load_cases(require_minimums=strict)
    except CaseLoadError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(summarise(cases))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
