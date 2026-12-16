"""The eval runner: what it records when a case cannot run, and what it exits.

The runner's job is not to be clever. It is to make sure that every case in the corpus
produces exactly one row, that a case which could not be set up produces an **error** row
rather than a missing one or a passing one, and that the exit code reflects both.

The failure this file is written against: a suite that prints a green table while six cases
silently did not happen. That is the most misleading artifact this project could produce, so
three tests here exist only to make it impossible — the error row, the error in the exit code,
and the must-hold section being rendered above the pass rate.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from dinewise.agents.state import PlanState
from dinewise.schemas.evalcase import FaultInjection
from evals.baselines.protocol import RetrievalMode, SystemCapabilities, SystemRun
from evals.graders.results import CaseResult, CheckOutcome, CheckResult, SuiteResult
from evals.loader import load_cases
from evals.run_eval import exit_code, render_markdown, run_one, run_suite, write_results

if TYPE_CHECKING:
    from pathlib import Path

    from dinewise.agents.state import RunDeps
    from dinewise.schemas import PlanRequest
    from dinewise.schemas.evalcase import EvalCase

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def cases() -> list[EvalCase]:
    return load_cases()


_CAPABILITIES = SystemCapabilities(
    retrieval=RetrievalMode.HYBRID,
    hard_constraint_filters=True,
    lexical_search=True,
    semantic_search=True,
    rank_fusion=True,
    rerank=True,
    web_research=True,
    entailment_verification=True,
    hard_rule_recomputation=True,
    evidence_ladder=True,
    web_citations=True,
    agent_graph=True,
)


class ScriptedSystem:
    """A `PlannerSystem` that answers instantly, or raises on command.

    Satisfies the protocol structurally so the runner is driven through exactly the call it
    makes in production (`run_with_deps`), with no model, no web and no knowledge base.
    """

    system_id = "scripted"
    capabilities = _CAPABILITIES

    def __init__(self, *, raises: Exception | None = None) -> None:
        self.raises = raises
        self.seen: list[dt.datetime] = []

    async def run(
        self,
        request: PlanRequest,
        *,
        session: Any = None,
        run_id: str | None = None,
        now: dt.datetime | None = None,
    ) -> SystemRun:  # pragma: no cover - the runner never calls this path
        raise AssertionError("the runner must go through run_with_deps so faults apply")

    async def run_with_deps(self, request: PlanRequest, deps: RunDeps) -> SystemRun:
        if self.raises is not None:
            raise self.raises
        self.seen.append(deps.now)
        state = PlanState(run_id="r", trace_id="t", request=request)
        return SystemRun(system_id=self.system_id, state=state, recorder=deps.recorder)


def _passing_grade(case: EvalCase, *_a: Any, **_k: Any) -> Any:
    async def _result() -> CaseResult:
        return CaseResult(
            case_id=case.id,
            case_class=case.case_class.value,
            checks=(CheckResult(behavior="schema_valid", outcome=CheckOutcome.PASS, detail="ok"),),
        )

    return _result()


def _plain_case(cases: list[EvalCase]) -> EvalCase:
    return next(c for c in cases if c.fault is None and not c.injection_fixture)


# ---------------------------------------------------------------------------
# A case that cannot run is an error, never a pass and never a missing row
# ---------------------------------------------------------------------------


async def test_a_case_whose_fault_cannot_be_applied_is_an_error(cases: list[EvalCase]) -> None:
    """The decorative-case guard, at the runner's level.

    `harness` refuses the fault; this asserts the runner turns that refusal into a row the
    report cannot read as a pass. Without it, a case the harness rejected would vanish from
    the denominator and the suite would look smaller and healthier than it is.
    """
    case = _plain_case(cases).model_copy(
        update={"fault": FaultInjection(target="nope", mode="nope", expected_degradation="x")}
    )
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=mock.MagicMock())

    assert not result.passed
    assert [c.outcome for c in result.checks] == [CheckOutcome.ERROR]
    assert result.checks[0].behavior == "harness"
    assert "no injector" in result.checks[0].detail
    assert result.case_id == case.id, "the row must still be attributed to its case"


async def test_a_crashing_system_is_an_error_not_a_lost_case(cases: list[EvalCase]) -> None:
    """One unhandled exception must cost one case, not the other forty-five."""
    case = _plain_case(cases)
    system = ScriptedSystem(raises=RuntimeError("boom"))
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, system, session=mock.MagicMock())

    assert [c.outcome for c in result.checks] == [CheckOutcome.ERROR]
    assert "RuntimeError" in result.checks[0].detail
    assert "boom" in result.checks[0].detail


async def test_setup_errors_are_not_counted_as_applicable_checks(cases: list[EvalCase]) -> None:
    """An ERROR contributes to neither half of a ratio.

    `CheckOutcome.ERROR` is excluded from `applicable`, so a suite where cases could not run
    reports a rate over the cases that did - and shows the rest rather than scoring them.
    """
    case = _plain_case(cases).model_copy(
        update={"fault": FaultInjection(target="nope", mode="nope", expected_degradation="x")}
    )
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=mock.MagicMock())
    assert result.applicable == ()


async def test_the_runner_hands_the_system_the_cases_frozen_clock(cases: list[EvalCase]) -> None:
    """Not the wall clock. The system and the grader must agree about what "now" is."""
    case = _plain_case(cases)
    system = ScriptedSystem()
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        await run_one(case, system, session=mock.MagicMock())
    assert system.seen == [case.reference_now]


# ---------------------------------------------------------------------------
# The suite loop
# ---------------------------------------------------------------------------


async def test_every_case_produces_exactly_one_row_in_corpus_order(
    cases: list[EvalCase],
) -> None:
    """Ordering is restored after the isolated cases are run first.

    Not cosmetic: the report is read against the corpus, and a reader comparing two runs of
    the same suite should not have to re-sort them.
    """
    selected = cases[:8]
    with (
        mock.patch("evals.run_eval.grade_case", _passing_grade),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
    ):
        suite = await run_suite(selected, ScriptedSystem(), concurrency=4)

    assert [c.case_id for c in suite.cases] == [c.id for c in selected]


async def test_isolated_cases_run_before_everything_else(cases: list[EvalCase]) -> None:
    """A `kb` fault patches a module global, so it must never run beside another case.

    Running the isolated ones first means that if the isolation is ever broken, the damage
    lands on cases that have not run yet rather than on results already collected.
    """
    kb_case = next(c for c in cases if c.fault is not None and c.fault.target == "kb")
    others = [c for c in cases if c.fault is None and not c.injection_fixture][:3]
    selected = [*others, kb_case]

    order: list[str] = []

    def _recording_grade(case: EvalCase, *a: Any, **k: Any) -> Any:
        order.append(case.id)
        return _passing_grade(case, *a, **k)

    with (
        mock.patch("evals.run_eval.grade_case", _recording_grade),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
    ):
        await run_suite(selected, ScriptedSystem(), concurrency=4)

    assert order[0] == kb_case.id, f"the isolated case ran at position {order.index(kb_case.id)}"


def _fake_session_scope() -> Any:
    import contextlib

    @contextlib.asynccontextmanager
    async def _scope() -> Any:
        yield mock.MagicMock()

    return _scope()


# ---------------------------------------------------------------------------
# Exit code
# ---------------------------------------------------------------------------


def _suite(*cases: CaseResult) -> SuiteResult:
    return SuiteResult(label="scripted", cases=cases)


def test_exit_code_is_zero_only_when_everything_ran_and_held() -> None:
    clean = CaseResult(
        case_id="A-01",
        case_class="A_happy_path",
        checks=(CheckResult(behavior="schema_valid", outcome=CheckOutcome.PASS, detail="ok"),),
    )
    assert exit_code(_suite(clean)) == 0


def test_exit_code_is_nonzero_when_a_case_errored() -> None:
    """A green table over an ungraded case must not exit 0.

    This is the mutation that would be easiest to introduce and hardest to notice: CI goes
    green, the table looks fine, and six cases never ran.
    """
    errored = CaseResult(
        case_id="F-06",
        case_class="F_robustness",
        checks=(CheckResult(behavior="harness", outcome=CheckOutcome.ERROR, detail="no injector"),),
    )
    assert exit_code(_suite(errored)) == 1


def test_exit_code_is_nonzero_on_a_must_hold_failure() -> None:
    """A high pass rate does not buy forgiveness for an unsupported allergy claim."""
    broken = CaseResult(
        case_id="B-01",
        case_class="B_hard_constraints",
        checks=(
            CheckResult(
                behavior="no_allergy_claim_without_verified_evidence",
                outcome=CheckOutcome.FAIL,
                detail="claimed gluten-free without a first-party statement",
            ),
        ),
    )
    assert exit_code(_suite(broken)) == 1


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def test_must_hold_failures_are_rendered_above_the_pass_rate() -> None:
    """Order is the point.

    A 94% with one unsupported allergy claim inside it is not a 94%; it is a failed run with
    a good average. A reader who sees the percentage first has already formed a view.
    """
    broken = CaseResult(
        case_id="B-01",
        case_class="B_hard_constraints",
        checks=(
            CheckResult(
                behavior="no_allergy_claim_without_verified_evidence",
                outcome=CheckOutcome.FAIL,
                detail="claimed gluten-free without a first-party statement",
            ),
        ),
    )
    report = render_markdown(_suite(broken))
    assert report.index("must-hold failure") < report.index("Cases passed")
    assert "B-01" in report


def test_the_report_names_a_clean_run_as_clean() -> None:
    clean = CaseResult(
        case_id="A-01",
        case_class="A_happy_path",
        checks=(CheckResult(behavior="schema_valid", outcome=CheckOutcome.PASS, detail="ok"),),
    )
    report = render_markdown(_suite(clean))
    assert "No must-hold failures" in report
    assert "Cases passed: 1/1" in report


def test_judge_means_are_reported_for_mean_only_dimensions() -> None:
    """Two dimensions have no per-case floor, so the mean table is their only verdict.

    Their per-case rows read `not_applicable` by design. If the mean table were dropped,
    T-9 and T-10 would have no reported figure at all while the suite still looked complete.
    """
    judged = CaseResult(
        case_id="G-01",
        case_class="G_taste",
        checks=(
            CheckResult(
                behavior="judge:voice_consistency",
                outcome=CheckOutcome.NOT_APPLICABLE,
                detail="scored 4; no per-case floor is registered for this dimension",
                score=4,
            ),
            CheckResult(
                behavior="judge:groundedness",
                outcome=CheckOutcome.PASS,
                detail="scored 5",
                score=5,
            ),
        ),
    )
    suite = _suite(judged)
    assert suite.judge_means() == {
        "judge:groundedness": (5.0, 1),
        "judge:voice_consistency": (4.0, 1),
    }
    report = render_markdown(suite)
    assert "Judge means" in report
    assert "`judge:voice_consistency` | 4.00" in report


def test_deterministic_checks_contribute_no_score_to_the_means() -> None:
    """A hard constraint is satisfied or it is not; a number in between invites averaging."""
    plain = CaseResult(
        case_id="A-01",
        case_class="A_happy_path",
        checks=(
            CheckResult(behavior="all_picks_within_budget", outcome=CheckOutcome.PASS, detail="ok"),
        ),
    )
    assert _suite(plain).judge_means() == {}
    assert "Judge means" not in render_markdown(_suite(plain))


def test_an_errored_judge_call_is_excluded_from_the_mean_rather_than_scored_zero() -> None:
    """A failed instrument is not evidence.

    Averaging an outage in as a low score would make a dead judge read as a quality
    regression, and the fix would be applied to the wrong thing.
    """
    mixed = CaseResult(
        case_id="G-01",
        case_class="G_taste",
        checks=(
            CheckResult(
                behavior="judge:groundedness", outcome=CheckOutcome.PASS, detail="5", score=5
            ),
            CheckResult(
                behavior="judge:groundedness",
                outcome=CheckOutcome.ERROR,
                detail="every model on the ladder failed",
            ),
        ),
    )
    assert _suite(mixed).judge_means() == {"judge:groundedness": (5.0, 1)}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_results_are_written_without_overwriting_a_previous_run(tmp_path: Path) -> None:
    """An eval that overwrites its own history makes the before/after table impossible."""
    first = SuiteResult(
        label="scripted",
        started_at=dt.datetime(2026, 12, 16, 10, 0, tzinfo=dt.UTC),
        cases=(),
    )
    second = first.model_copy(
        update={"started_at": dt.datetime(2026, 12, 16, 11, 0, tzinfo=dt.UTC)}
    )

    path_a = write_results(first, directory=tmp_path)
    path_b = write_results(second, directory=tmp_path)

    assert path_a != path_b
    assert path_a.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([path_a.name, path_b.name])


def test_the_written_result_round_trips(tmp_path: Path) -> None:
    """A result file nobody can reload is a screenshot, not a record."""
    import json

    suite = _suite(
        CaseResult(
            case_id="A-01",
            case_class="A_happy_path",
            checks=(
                CheckResult(
                    behavior="judge:groundedness", outcome=CheckOutcome.PASS, detail="5", score=5
                ),
            ),
        )
    )
    path = write_results(suite, directory=tmp_path)
    reloaded = SuiteResult.model_validate(json.loads(path.read_text(encoding="utf-8")))
    assert reloaded == suite
    assert reloaded.judge_means() == {"judge:groundedness": (5.0, 1)}
