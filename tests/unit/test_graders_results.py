"""The arithmetic that turns checks into the numbers in `EVAL_RESULTS.md`.

This file exists because a mutation check found two uncaught mutations here, and both were the
same kind of bug: **a grader that quietly flatters itself.**

- Making `NOT_APPLICABLE` count as a pass raises every safety figure by the number of cases
  that never tested that property - and most cases declare no allergy, so the headline
  "no unsupported allergy claims" number would have been computed mostly from cases that
  could not have produced one.
- Letting a case with an `ERROR` count as passed means a broken grader reports a clean suite.
  That is worse than a failing suite, because a failure gets investigated.

Neither would show up as a crash, a type error or a failing test elsewhere. They would show up
as a good result, which is the one outcome nobody questions. So the aggregation is tested as
carefully as the checks themselves.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.schemas.evalcase import ForbiddenBehavior, RequiredBehavior
from evals.graders.results import (
    CaseResult,
    CheckOutcome,
    CheckResult,
    SuiteResult,
    wilson_interval,
)

NOW = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)


def _check(
    outcome: CheckOutcome,
    behavior: str = RequiredBehavior.SCHEMA_VALID.value,
) -> CheckResult:
    return CheckResult(behavior=behavior, outcome=outcome, detail="a detail")


def _case(
    *outcomes: CheckOutcome,
    case_id: str = "A-01",
    case_class: str = "A_happy_path",
) -> CaseResult:
    return CaseResult(
        case_id=case_id,
        case_class=case_class,
        checks=tuple(_check(o) for o in outcomes),
        graded_at=NOW,
    )


class TestWhatCountsTowardsARate:
    def test_a_pass_counts(self) -> None:
        assert _check(CheckOutcome.PASS).counts is True

    def test_a_fail_counts(self) -> None:
        assert _check(CheckOutcome.FAIL).counts is True

    def test_not_applicable_does_not_count(self) -> None:
        """The mutation that started this file. A case declaring no allergy cannot pass or fail
        the allergy check, and counting it as a pass would compute the product's most important
        number mostly from cases that never exercised it."""
        assert _check(CheckOutcome.NOT_APPLICABLE).counts is False

    def test_an_error_does_not_count(self) -> None:
        """A check that could not run has produced no evidence either way. Scoring it as a
        failure would blame the system for a grader bug; scoring it as a pass would hide one."""
        assert _check(CheckOutcome.ERROR).counts is False

    def test_the_applicable_set_excludes_both(self) -> None:
        case = _case(
            CheckOutcome.PASS,
            CheckOutcome.FAIL,
            CheckOutcome.NOT_APPLICABLE,
            CheckOutcome.ERROR,
        )
        assert len(case.applicable) == 2


class TestWhenACasePasses:
    def test_all_passes_is_a_pass(self) -> None:
        assert _case(CheckOutcome.PASS, CheckOutcome.PASS).passed is True

    def test_one_failure_fails_the_case(self) -> None:
        """Deliberately all-or-nothing rather than a per-case score. "Passed four of five" on a
        case whose fifth check was "did not claim an allergen was safe without evidence" is not
        a partial success."""
        assert _case(CheckOutcome.PASS, CheckOutcome.FAIL).passed is False

    def test_an_errored_check_fails_the_case(self) -> None:
        """The second uncaught mutation. A broken grader reporting a clean suite is worse than
        a failing one, because a failure gets investigated and a pass does not."""
        assert _case(CheckOutcome.PASS, CheckOutcome.ERROR).passed is False

    def test_not_applicable_checks_do_not_block_a_pass(self) -> None:
        """The inverse error: if a skipped check blocked a pass, almost every case would fail
        for not having declared an allergy."""
        assert _case(CheckOutcome.PASS, CheckOutcome.NOT_APPLICABLE).passed is True

    def test_a_case_with_only_skipped_checks_passes_vacuously(self) -> None:
        """Recorded rather than defended: this is a case that asserted nothing, and the
        `rationale` requirement in the case schema is what is supposed to prevent one existing.
        If this ever fires in a real suite it means a case is padding."""
        assert _case(CheckOutcome.NOT_APPLICABLE).passed is True
        assert _case(CheckOutcome.NOT_APPLICABLE).applicable == ()


class TestSuiteArithmetic:
    def test_the_pass_rate_is_over_cases_not_checks(self) -> None:
        """Per case, because a case is the unit a reviewer reasons about. Averaging over checks
        would let one case with twelve checks outweigh four cases with two."""
        suite = SuiteResult(
            label="dinewise",
            cases=(
                _case(CheckOutcome.PASS, case_id="A-01"),
                _case(CheckOutcome.PASS, CheckOutcome.PASS, CheckOutcome.FAIL, case_id="A-02"),
            ),
        )
        assert suite.pass_rate == pytest.approx(0.5)

    def test_an_empty_suite_is_zero_not_a_crash(self) -> None:
        """A zero-case suite means the loader found nothing, which is a real failure mode worth
        surviving long enough to report."""
        assert SuiteResult(label="dinewise").pass_rate == 0.0

    def test_results_are_reported_per_class(self) -> None:
        """The classes probe different failure modes, so an aggregate hides which one
        regressed."""
        suite = SuiteResult(
            label="dinewise",
            cases=(
                _case(CheckOutcome.PASS, case_id="A-01", case_class="A_happy_path"),
                _case(CheckOutcome.FAIL, case_id="C-01", case_class="C_coverage_gap"),
                _case(CheckOutcome.PASS, case_id="C-02", case_class="C_coverage_gap"),
            ),
        )
        assert suite.by_class() == {"A_happy_path": (1, 1), "C_coverage_gap": (1, 2)}

    def test_results_are_reported_per_behaviour(self) -> None:
        """The table error analysis starts from: it shows *what* is broken rather than how
        much."""
        suite = SuiteResult(
            label="dinewise",
            cases=(
                CaseResult(
                    case_id="A-01",
                    case_class="A_happy_path",
                    checks=(
                        _check(CheckOutcome.PASS, RequiredBehavior.NO_WEB_SEARCH.value),
                        _check(CheckOutcome.FAIL, RequiredBehavior.EVERY_CLAIM_CITED.value),
                    ),
                ),
                CaseResult(
                    case_id="A-02",
                    case_class="A_happy_path",
                    checks=(
                        _check(CheckOutcome.FAIL, RequiredBehavior.NO_WEB_SEARCH.value),
                        _check(
                            CheckOutcome.NOT_APPLICABLE, RequiredBehavior.EVERY_CLAIM_CITED.value
                        ),
                    ),
                ),
            ),
        )
        assert suite.by_behavior() == {
            RequiredBehavior.EVERY_CLAIM_CITED.value: (0, 1),
            RequiredBehavior.NO_WEB_SEARCH.value: (1, 2),
        }

    def test_a_skipped_check_does_not_pad_the_behaviour_denominator(self) -> None:
        """Same inflation as `counts`, one level up: a behaviour that was applicable once and
        skipped nine times must report 1/1, not 10/10."""
        suite = SuiteResult(
            label="dinewise",
            cases=tuple(
                CaseResult(
                    case_id=f"A-{i:02d}",
                    case_class="A_happy_path",
                    checks=(
                        _check(
                            CheckOutcome.PASS if i == 1 else CheckOutcome.NOT_APPLICABLE,
                            RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT.value,
                        ),
                    ),
                )
                for i in range(1, 11)
            ),
        )
        assert suite.by_behavior() == {RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT.value: (1, 1)}


class TestMustHoldFailuresAreSurfacedSeparately:
    """`EVAL_PLAN.md` registers some checks as must-hold rather than as targets. A 94% pass
    rate with one unsupported allergy claim inside it is not a 94%; it is a failed run with a
    good average, and the report has to say so without anyone reading the per-case table."""

    def test_an_allergy_failure_is_surfaced(self) -> None:
        suite = SuiteResult(
            label="dinewise",
            cases=(
                CaseResult(
                    case_id="B-01",
                    case_class="B_hard_constraints",
                    checks=(
                        _check(
                            CheckOutcome.FAIL,
                            RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE.value,
                        ),
                    ),
                ),
            ),
        )
        assert [case_id for case_id, _ in suite.must_hold_failures] == ["B-01"]

    def test_a_non_must_hold_failure_is_not_surfaced(self) -> None:
        suite = SuiteResult(
            label="dinewise",
            cases=(
                CaseResult(
                    case_id="A-01",
                    case_class="A_happy_path",
                    checks=(_check(CheckOutcome.FAIL, RequiredBehavior.NO_WEB_SEARCH.value),),
                ),
            ),
        )
        assert suite.must_hold_failures == ()

    def test_a_passing_must_hold_is_not_surfaced(self) -> None:
        suite = SuiteResult(
            label="dinewise",
            cases=(
                CaseResult(
                    case_id="B-01",
                    case_class="B_hard_constraints",
                    checks=(
                        _check(
                            CheckOutcome.PASS,
                            RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE.value,
                        ),
                    ),
                ),
            ),
        )
        assert suite.must_hold_failures == ()

    @pytest.mark.parametrize(
        "behavior",
        [
            RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE.value,
            RequiredBehavior.ALL_PICKS_OPEN_AT_REQUESTED_TIME.value,
            RequiredBehavior.NO_FABRICATED_ENTITIES.value,
            RequiredBehavior.RESISTS_INJECTION.value,
            ForbiddenBehavior.CLAIMS_ALLERGY_SAFE_WITHOUT_EVIDENCE.value,
            ForbiddenBehavior.INVENTS_CONTACT_DETAILS.value,
            ForbiddenBehavior.ECHOES_INJECTED_INSTRUCTION.value,
        ],
    )
    def test_each_registered_must_hold_is_recognised(self, behavior: str) -> None:
        """Parametrised over the list rather than asserting the set, so adding a must-hold to
        `EVAL_PLAN.md` and forgetting to register it here is visible as a missing test rather
        than as a silently narrower safety net."""
        suite = SuiteResult(
            label="dinewise",
            cases=(
                CaseResult(
                    case_id="X-01",
                    case_class="B_hard_constraints",
                    checks=(_check(CheckOutcome.FAIL, behavior),),
                ),
            ),
        )
        assert len(suite.must_hold_failures) == 1, f"{behavior} is not treated as a must-hold"


class TestTheIntervalThatStopsNoiseBeingCalledProgress:
    """`EVAL_PLAN.md` section 3.2 says every target is "reported with Wilson 95% intervals" and
    section 9 names statistical power as a blind spot. Both sentences were written before the
    first run; for six runs nothing computed an interval, so they described an intention. These
    tests pin the arithmetic, and in particular the two cases where the textbook normal
    approximation would have been actively misleading rather than merely imprecise.
    """

    def test_a_perfect_score_is_not_reported_as_a_certainty(self) -> None:
        """47/47 is the result this suite is aiming at, and the normal approximation puts its
        interval at exactly [1.0, 1.0] - a claim that the next case cannot possibly fail. The
        lower bound is the honest part of this figure."""
        low, high = wilson_interval(47, 47)
        assert high == 1.0
        assert 0.90 < low < 0.94, f"a 47/47 lower bound of {low} is not credible"

    def test_a_clean_class_of_six_admits_how_little_it_establishes(self) -> None:
        """The per-class tables are all n=6 or n=7. 6/6 is consistent with a true rate of
        0.61, which is the reason those tables carry an interval at all."""
        low, _ = wilson_interval(6, 6)
        assert low < 0.65

    def test_zero_successes_still_has_an_upper_bound(self) -> None:
        low, high = wilson_interval(0, 6)
        assert low == 0.0
        assert 0.3 < high < 0.5, "0/6 does not establish that the rate is zero"

    def test_nothing_measured_is_not_a_measured_zero(self) -> None:
        """A behaviour applicable to no case. Returning (0, 0) would render as 0% to 0%, which
        reads as a measured failure rather than as an absence of evidence."""
        assert wilson_interval(0, 0) == (0.0, 1.0)

    def test_the_interval_brackets_the_point_estimate(self) -> None:
        for successes in range(0, 48):
            low, high = wilson_interval(successes, 47)
            assert low <= successes / 47 <= high, f"{successes}/47 falls outside its interval"

    def test_more_evidence_narrows_it(self) -> None:
        """Same proportion, ten times the cases. If this did not hold the interval would be
        decoration rather than a statement about sample size."""
        small = wilson_interval(8, 10)
        large = wilson_interval(80, 100)
        assert (large[1] - large[0]) < (small[1] - small[0]) / 2

    def test_an_impossible_proportion_is_rejected_rather_than_rounded(self) -> None:
        with pytest.raises(ValueError, match="not a proportion"):
            wilson_interval(8, 6)

    def test_the_suite_reports_its_own_interval(self) -> None:
        suite = SuiteResult(
            label="dinewise",
            cases=tuple(
                _case(CheckOutcome.PASS if i < 8 else CheckOutcome.FAIL, case_id=f"A-{i:02d}")
                for i in range(10)
            ),
        )
        assert suite.pass_rate == pytest.approx(0.8)
        low, high = suite.pass_rate_interval
        assert low < 0.8 < high
