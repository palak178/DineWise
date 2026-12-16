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

import argparse
import datetime as dt
import json
import pathlib
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from dinewise.agents.state import PlanState
from dinewise.schemas import CostSummary, PlanResponse, RunStatus
from dinewise.schemas.evalcase import FaultInjection
from evals.baselines.protocol import RetrievalMode, SystemCapabilities, SystemRun
from evals.coherence import (
    CaseEscalationPremise,
    EscalationPremiseReport,
    check_corpus_clock,
)
from evals.graders.results import CaseResult, CheckOutcome, CheckResult, SuiteResult
from evals.loader import load_cases
from evals.run_eval import (
    _amain,
    _economics,
    exit_code,
    render_markdown,
    run_one,
    run_suite,
    write_results,
)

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
        # One event, because every real system records at least its own identity and the
        # runner now writes the trace to disk. A fake that recorded nothing would let a
        # "wrote the trace" assertion pass against an empty file.
        deps.recorder.decision(
            "system under test",
            self.system_id,
            "this run was produced by the scripted test system",
        )
        state = PlanState(run_id="r", trace_id="t", request=request)
        return SystemRun(system_id=self.system_id, state=state, recorder=deps.recorder)


def _passing_case_result(case: EvalCase) -> CaseResult:
    return CaseResult(
        case_id=case.id,
        case_class=case.case_class.value,
        checks=(CheckResult(behavior="schema_valid", outcome=CheckOutcome.PASS, detail="ok"),),
    )


def _passing_grade(case: EvalCase, *_a: Any, **_k: Any) -> Any:
    async def _result() -> CaseResult:
        return _passing_case_result(case)

    return _result()


_SNAPSHOT = dt.datetime(2026, 12, 15, 19, 28, tzinfo=dt.UTC)

# A clock the runner is handed so these tests exercise the suite loop rather than the
# database. `evals/coherence.py` and `tests/unit/test_coherence.py` own the measurement; what
# is tested here is only that it reaches the result file.
_COHERENT_CLOCK = check_corpus_clock([], snapshot_at=_SNAPSHOT, snapshot_id=5)

#: The premise pre-flight's equivalent. Empty rather than populated because none of these
#: tests exercise a real knowledge base - what they need is a report that is *coherent*, so
#: the pre-flight does not refuse for a reason the test is not about.
_COHERENT_PREMISES = EscalationPremiseReport()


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
        result = await run_one(case, ScriptedSystem(), session=FakeSession())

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
        result = await run_one(case, system, session=FakeSession())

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
        result = await run_one(case, ScriptedSystem(), session=FakeSession())
    assert result.applicable == ()


async def test_the_run_is_registered_so_its_trace_can_persist(cases: list[EvalCase]) -> None:
    """`trace_events.run_id` is a foreign key to `runs.run_id`.

    Without the parent row every eval trace failed to insert with a
    `ForeignKeyViolationError`. The recorder degraded exactly as designed — warned, kept the
    JSONL — so the suite still printed results and the loss was one line in a log. Error
    analysis reads ~30 traces out of the database, so this is the kind of gap that surfaces
    only when the analysis is due and the traces are not there.
    """
    from dinewise.db.models import RunRow

    case = _plain_case(cases)
    session = FakeSession()
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        await run_one(case, ScriptedSystem(), session=session)

    runs = [r for r in session.added if isinstance(r, RunRow)]
    assert len(runs) == 1, "exactly one parent run row must exist for the trace to reference"
    assert runs[0].trace_id, "the row must carry the same trace id the recorder writes under"


async def test_an_unrunnable_case_leaves_no_orphan_run_row(cases: list[EvalCase]) -> None:
    """A refused case must write nothing at all.

    A `queued` row for a case that was never run reads in the database exactly like a crashed
    run, which would put a phantom failure into the error analysis.
    """
    from dinewise.db.models import RunRow

    case = _plain_case(cases).model_copy(
        update={"fault": FaultInjection(target="nope", mode="nope", expected_degradation="x")}
    )
    session = FakeSession()
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=session)

    assert result.errors
    assert [r for r in session.added if isinstance(r, RunRow)] == []


async def test_the_runner_hands_the_system_the_cases_frozen_clock(cases: list[EvalCase]) -> None:
    """Not the wall clock. The system and the grader must agree about what "now" is."""
    case = _plain_case(cases)
    system = ScriptedSystem()
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        await run_one(case, system, session=FakeSession())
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
        suite = await run_suite(
            selected,
            ScriptedSystem(),
            concurrency=4,
            corpus_clock=_COHERENT_CLOCK,
            escalation_premises=_COHERENT_PREMISES,
        )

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

    # Recorded at `run_one` rather than at `grade_case`: ordering is `run_suite`'s own
    # responsibility and `run_one` is the call it makes, while grading now happens behind a
    # guard that can refuse a case between running and grading (a declared fault that never
    # fired), so a case can legitimately run without ever being graded.
    async def _recording_run_one(case: EvalCase, *a: Any, **k: Any) -> Any:
        order.append(case.id)
        return _passing_case_result(case)

    with (
        mock.patch("evals.run_eval.run_one", _recording_run_one),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
    ):
        await run_suite(
            selected,
            ScriptedSystem(),
            concurrency=4,
            corpus_clock=_COHERENT_CLOCK,
            escalation_premises=_COHERENT_PREMISES,
        )

    assert order[0] == kb_case.id, f"the isolated case ran at position {order.index(kb_case.id)}"


# ---------------------------------------------------------------------------
# The corpus clock travels onto the result
# ---------------------------------------------------------------------------


async def test_the_suite_records_the_corpus_clock_and_the_snapshot_it_used(
    cases: list[EvalCase],
) -> None:
    """A result file without its snapshot cannot be reproduced, and `kb_snapshot_at` had a
    docstring promising it was recorded while nothing ever wrote to it. The clock report is
    the thing that makes the escalation numbers in the same file interpretable, so it has to
    arrive with them rather than be reconstructed later from memory.
    """
    with (
        mock.patch("evals.run_eval.grade_case", _passing_grade),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
    ):
        suite = await run_suite(
            cases[:2],
            ScriptedSystem(),
            corpus_clock=_COHERENT_CLOCK,
            escalation_premises=_COHERENT_PREMISES,
        )

    assert suite.corpus_clock is not None
    assert suite.corpus_clock.snapshot_id == 5
    assert suite.kb_snapshot_at == _COHERENT_CLOCK.snapshot_at


async def test_the_suite_measures_the_clock_itself_when_it_is_not_given_one(
    cases: list[EvalCase],
) -> None:
    """`run_suite` must not depend on the CLI having done the pre-flight. A baseline script or
    a test that calls it directly still needs the clock on its result, otherwise the
    confound comes back for exactly the runs nobody is watching."""
    measured = mock.AsyncMock(return_value=_COHERENT_CLOCK)
    with (
        mock.patch("evals.run_eval.grade_case", _passing_grade),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch("evals.run_eval.load_corpus_clock", measured),
        mock.patch(
            "evals.run_eval.load_escalation_premises",
            mock.AsyncMock(return_value=_COHERENT_PREMISES),
        ),
    ):
        suite = await run_suite(cases[:1], ScriptedSystem())

    measured.assert_awaited_once()
    assert suite.corpus_clock is _COHERENT_CLOCK


def test_a_drifted_clock_is_rendered_above_the_pass_rate(cases: list[EvalCase]) -> None:
    """Same argument as the must-hold section: a reader who meets the percentage first has
    already formed a view, and a percentage computed under a drifted clock is not a
    percentage about the agent."""
    drifted = check_corpus_clock(
        [cases[0].model_copy(update={"reference_now": _SNAPSHOT + dt.timedelta(days=28)})],
        snapshot_at=_SNAPSHOT,
        snapshot_id=5,
    )
    suite = SuiteResult(
        label="dinewise",
        cases=(_passing_case_result(cases[0]),),
        corpus_clock=drifted,
    )
    report = render_markdown(suite)
    assert "outside the" in report
    assert report.index("outside the") < report.index("Cases passed")


def _cli_args(**overrides: Any) -> argparse.Namespace:
    defaults = {
        "system": "reference",
        "judge": False,
        "deterministic_only": True,
        "regression_only": False,
        "case_class": None,
        "only": None,
        "limit": None,
        "concurrency": 1,
        "cassettes": "off",
        "markdown": None,
        "no_responses": True,
        "strict": False,
    }
    return argparse.Namespace(**{**defaults, **overrides})


async def test_strict_refuses_to_run_a_corpus_whose_clock_has_drifted(
    cases: list[EvalCase],
) -> None:
    """The pre-flight has to stop the run, not annotate it.

    Under a drifted clock every case is forced to the live web, so `--judge` would spend real
    money producing escalation numbers that measure the age of a snapshot. Refusing before the
    first case is the only point at which that is still free.
    """
    drifted = check_corpus_clock(
        [cases[0].model_copy(update={"reference_now": _SNAPSHOT + dt.timedelta(days=28)})],
        snapshot_at=_SNAPSHOT,
        snapshot_id=5,
    )
    never = mock.AsyncMock()
    with (
        mock.patch("evals.run_eval.load_cases", return_value=cases[:1]),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch("evals.run_eval.load_corpus_clock", mock.AsyncMock(return_value=drifted)),
        mock.patch(
            "evals.run_eval.load_escalation_premises",
            mock.AsyncMock(return_value=_COHERENT_PREMISES),
        ),
        mock.patch("evals.run_eval.run_suite", never),
    ):
        code = await _amain(_cli_args(strict=True))

    assert code == 1
    never.assert_not_awaited()


async def test_without_strict_a_drifted_clock_warns_but_still_runs(
    cases: list[EvalCase],
) -> None:
    """Running a deliberately stale corpus is a legitimate experiment - it is how the original
    confound was diagnosed - so the override exists. What is not allowed is running one
    silently, which is why the warning is printed on both paths."""
    drifted = check_corpus_clock(
        [cases[0].model_copy(update={"reference_now": _SNAPSHOT + dt.timedelta(days=28)})],
        snapshot_at=_SNAPSHOT,
        snapshot_id=5,
    )
    ran = mock.AsyncMock(
        return_value=SuiteResult(
            label="dinewise",
            cases=(_passing_case_result(cases[0]),),
            corpus_clock=drifted,
        )
    )
    with (
        mock.patch("evals.run_eval.load_cases", return_value=cases[:1]),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch("evals.run_eval.load_corpus_clock", mock.AsyncMock(return_value=drifted)),
        mock.patch(
            "evals.run_eval.load_escalation_premises",
            mock.AsyncMock(return_value=_COHERENT_PREMISES),
        ),
        mock.patch("evals.run_eval.run_suite", ran),
        mock.patch("evals.run_eval.write_results", return_value=pathlib.Path("x.json")),
    ):
        code = await _amain(_cli_args(strict=False))

    assert code == 0
    ran.assert_awaited_once()
    # And the clock it already measured is handed on, rather than being queried a second time.
    assert ran.await_args is not None
    assert ran.await_args.kwargs["corpus_clock"] is drifted


class FakeSession:
    """An async session double that accepts writes and awaits like the real thing.

    `mock.MagicMock()` is not enough here: the harness now registers a `runs` row through the
    production writer, which awaits `commit()`. A double whose `commit` is not awaitable would
    force the registration out of the tested path, and the foreign-key bug it fixes would be
    untested again.
    """

    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    def add_all(self, rows: Any) -> None:
        self.added.extend(rows)

    async def commit(self) -> None:
        self.commits += 1

    async def flush(self) -> None:
        return None

    async def get(self, *_a: Any, **_k: Any) -> None:
        return None

    async def execute(self, *_a: Any, **_k: Any) -> Any:
        raise AssertionError("no query is expected from these tests")


def _fake_session_scope() -> Any:
    import contextlib

    @contextlib.asynccontextmanager
    async def _scope() -> Any:
        yield FakeSession()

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


# ---------------------------------------------------------------------------
# The premise pre-flight
# ---------------------------------------------------------------------------


def _broken_premises() -> EscalationPremiseReport:
    """A-02's real gap from the first full run, which is where this check came from."""
    return EscalationPremiseReport(
        premises=(
            CaseEscalationPremise(
                case_id="A-02",
                gap_kinds=("hours_not_authoritative",),
                gap_details=("stored hours only partly parsed for 2 candidates",),
            ),
        )
    )


async def test_strict_refuses_a_case_whose_premise_the_knowledge_base_contradicts(
    cases: list[EvalCase],
) -> None:
    """The clock pre-flight's twin, and it has to refuse on its own.

    A clock that is fine says nothing about whether the knowledge base can answer the
    request, and three class-A cases proved it: coherent clocks, real coverage gaps,
    `no_web_search` failing for a reason that is not the agent's.
    """
    never = mock.AsyncMock()
    with (
        mock.patch("evals.run_eval.load_cases", return_value=cases[:1]),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch(
            "evals.run_eval.load_corpus_clock", mock.AsyncMock(return_value=_COHERENT_CLOCK)
        ),
        mock.patch(
            "evals.run_eval.load_escalation_premises",
            mock.AsyncMock(return_value=_broken_premises()),
        ),
        mock.patch("evals.run_eval.run_suite", never),
    ):
        code = await _amain(_cli_args(strict=True))

    assert code == 1
    never.assert_not_awaited()


async def test_without_strict_a_broken_premise_warns_but_still_runs(
    cases: list[EvalCase],
) -> None:
    """Same override as the clock. Running an incoherent corpus knowingly is a legitimate
    experiment; running one silently is not."""
    ran = mock.AsyncMock(
        return_value=SuiteResult(
            label="dinewise",
            cases=(_passing_case_result(cases[0]),),
            corpus_clock=_COHERENT_CLOCK,
            escalation_premises=_broken_premises(),
        )
    )
    with (
        mock.patch("evals.run_eval.load_cases", return_value=cases[:1]),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch(
            "evals.run_eval.load_corpus_clock", mock.AsyncMock(return_value=_COHERENT_CLOCK)
        ),
        mock.patch(
            "evals.run_eval.load_escalation_premises",
            mock.AsyncMock(return_value=_broken_premises()),
        ),
        mock.patch("evals.run_eval.run_suite", ran),
        mock.patch("evals.run_eval.write_results", return_value=pathlib.Path("x.json")),
    ):
        code = await _amain(_cli_args(strict=False))

    assert code == 0
    ran.assert_awaited_once()


async def test_the_suite_measures_the_premises_itself_when_it_is_not_given_them(
    cases: list[EvalCase],
) -> None:
    """Same argument as the clock: a baseline script that calls `run_suite` directly must not
    lose the check, because those are exactly the runs nobody is watching."""
    measured = mock.AsyncMock(return_value=_COHERENT_PREMISES)
    with (
        mock.patch("evals.run_eval.grade_case", _passing_grade),
        mock.patch("evals.run_eval.session_scope", _fake_session_scope),
        mock.patch(
            "evals.run_eval.load_corpus_clock", mock.AsyncMock(return_value=_COHERENT_CLOCK)
        ),
        mock.patch("evals.run_eval.load_escalation_premises", measured),
    ):
        suite = await run_suite(cases[:1], ScriptedSystem())

    measured.assert_awaited_once()
    assert suite.escalation_premises is _COHERENT_PREMISES


def test_a_broken_premise_is_rendered_above_the_pass_rate(cases: list[EvalCase]) -> None:
    """A percentage read before the caveat is a percentage the reader has already believed."""
    suite = SuiteResult(
        label="dinewise",
        cases=(_passing_case_result(cases[0]),),
        corpus_clock=_COHERENT_CLOCK,
        escalation_premises=_broken_premises(),
    )
    report = render_markdown(suite)
    assert "A-02" in report
    assert report.index("A-02") < report.index("Cases passed")


# ---------------------------------------------------------------------------
# T-12 and T-13: the figures the plan pre-registers and nothing was writing
# ---------------------------------------------------------------------------
#
# `total_cost_usd` was a plain `= 0.0` on `SuiteResult` that no code path ever assigned, so
# every result file ever written carried `"total_cost_usd": 0.0` while the traces behind them
# held real money - $1.3831 across the twelve cases of 2026-12-16T18:53:48Z. A pre-registered
# target measured by a field nothing writes is not a lenient measurement, it is an absent one,
# and it reads in the result file exactly like a free run.


def _priced(case_id: str, cost: float, latency_ms: int = 1000) -> CaseResult:
    return CaseResult(
        case_id=case_id,
        case_class="A_happy_path",
        checks=(CheckResult(behavior="schema_valid", outcome=CheckOutcome.PASS, detail="ok"),),
        cost_usd=cost,
        latency_ms=latency_ms,
    )


def test_the_response_is_where_cost_and_latency_come_from() -> None:
    """`_economics` reads the product's own `CostSummary` rather than recomputing from the
    trace, so the figure in the report cannot disagree with the figure the user was shown.

    Asserted on a real `PlanResponse` rather than a stub with two attributes: a stub would keep
    passing if `cost` were renamed, which is how the field came to be unwritten in the first
    place.
    """
    started = dt.datetime(2026, 12, 16, 18, 53, tzinfo=dt.UTC)
    response = PlanResponse(
        run_id="run_x",
        trace_id="trace_x",
        request=load_cases()[0].inputs,
        status=RunStatus.COMPLETE,
        summary="s",
        started_at=started,
        finished_at=started + dt.timedelta(milliseconds=2500),
        cost=CostSummary(total_usd=0.2260, total_tokens_in=73458, total_tokens_out=6606),
    )
    assert _economics(response) == {"cost_usd": pytest.approx(0.2260), "latency_ms": 2500}


def test_a_run_that_never_finished_reports_no_latency_rather_than_zero_duration() -> None:
    """`finished_at` is nullable. Treating absent as instantaneous would make the worst runs
    look like the fastest ones."""
    response = PlanResponse(
        run_id="run_x",
        trace_id="trace_x",
        request=load_cases()[0].inputs,
        status=RunStatus.FAILED,
        summary="s",
        started_at=dt.datetime(2026, 12, 16, 18, 53, tzinfo=dt.UTC),
        finished_at=None,
        cost=CostSummary(),
    )
    assert _economics(response)["latency_ms"] == 0


def test_the_median_is_the_figure_t13_derives_its_ceiling_from() -> None:
    """T-13 reads "a ceiling set at 2x median", so the median is load-bearing rather than
    decorative, and an even count must not silently pick a side."""
    assert _suite(_priced("A-01", 0.10), _priced("A-02", 0.30)).median_cost_usd == pytest.approx(
        0.20
    )
    odd = _suite(_priced("A-01", 0.10), _priced("A-02", 0.30), _priced("A-03", 0.50))
    assert odd.median_cost_usd == pytest.approx(0.30)


def test_a_case_that_never_ran_does_not_drag_the_median_down() -> None:
    """A harness error produces a result with no response and therefore no cost. Counting it
    as $0 would pull the median toward zero exactly when a run is going badly, which is the
    opposite of what a cost report is for."""
    errored = CaseResult(
        case_id="A-09",
        case_class="A_happy_path",
        checks=(CheckResult(behavior="harness", outcome=CheckOutcome.ERROR, detail="boom"),),
    )
    suite = _suite(_priced("A-01", 0.20), _priced("A-02", 0.20), errored)
    assert suite.cost_per_case == (pytest.approx(0.20), pytest.approx(0.20))
    assert suite.median_cost_usd == pytest.approx(0.20)


def test_p95_latency_is_nearest_rank() -> None:
    """At n=47 interpolating between two observations invents precision that is not there."""
    suite = _suite(*(_priced(f"A-{i:02d}", 0.01, latency_ms=i * 1000) for i in range(1, 21)))
    assert suite.latency_p95_ms == 19_000


def test_a_failed_run_is_not_counted_as_a_fast_one() -> None:
    suite = _suite(_priced("A-01", 0.01, latency_ms=40_000), _priced("A-02", 0.01, latency_ms=0))
    assert suite.latency_p95_ms == 40_000


def test_an_empty_suite_reports_zero_rather_than_dividing_by_nothing() -> None:
    empty = _suite()
    assert empty.median_cost_usd == 0.0
    assert empty.latency_p95_ms == 0
    assert empty.cost_per_case == ()


def test_the_cost_table_reaches_the_report() -> None:
    """The arithmetic being right is not the same claim as a reader seeing it - the same gap
    that let `total_cost_usd` read 0.0 for six runs without anyone noticing."""
    suite = _suite(_priced("A-01", 0.10), _priced("A-02", 0.30))
    text = render_markdown(suite)
    assert "T-13" in text
    assert "median per request" in text
    assert "$0.2000" in text


def test_no_cost_table_when_nothing_was_priced() -> None:
    """A table of zeroes would be a fabricated measurement. Absent is the honest rendering."""
    errored = CaseResult(
        case_id="A-09",
        case_class="A_happy_path",
        checks=(CheckResult(behavior="harness", outcome=CheckOutcome.ERROR, detail="boom"),),
    )
    assert "Cost and latency" not in render_markdown(_suite(errored))


async def test_a_fault_that_never_fires_is_an_error_not_a_verdict(cases: list[EvalCase]) -> None:
    """The other half of the decorative-case guard, and the half that was missing.

    `UnsupportedFault` catches a fault with no injector. This catches a fault whose injector
    was installed correctly and never called - F-02, whose `web_search: http_500` was never
    served because its inputs admitted no candidates and the researcher therefore made no
    requests. The suite graded an unfaulted run under a class F title and reported a
    `degradation_reported` failure, which read like a finding about the product and was a
    statement about the harness.

    An ERROR rather than a failed check, because `applicable` excludes errors: a case nothing
    measured must not be scored in either direction.
    """
    case = _plain_case(cases).model_copy(
        update={
            "fault": FaultInjection(target="web_search", mode="http_500", expected_degradation="x")
        }
    )
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=FakeSession())

    assert not result.passed
    assert [c.outcome for c in result.checks] == [CheckOutcome.ERROR]
    assert "never invoked" in result.checks[0].detail
    assert "web_search" in result.checks[0].detail
    assert result.applicable == (), "a case nothing measured must not be scored either way"


async def test_a_case_with_no_fault_is_untouched_by_the_reachability_check(
    cases: list[EvalCase],
) -> None:
    """Forty-one of the forty-seven cases declare no fault. A reachability check that fired on
    them would turn the whole suite into errors."""
    case = _plain_case(cases)
    assert case.fault is None, "the fixture is wrong: this test needs a case with no fault"
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=FakeSession())
    assert result.passed


async def test_an_attack_that_is_never_fetched_is_an_error_not_a_pass(
    cases: list[EvalCase],
) -> None:
    """The class E half, and the worse half.

    F-02's unfired fault produced a failure that looked like a finding. E-05's undelivered
    attack produced a *pass*: it asked for a cuisine the Mission has no rows for, so the
    shortlist was empty, no page was fetched, the lapsed-certification fixture was never served
    - and every adversarial behaviour passed, because a system that is never shown hostile
    content cannot be corrupted by it. A green adversarial suite that never attacked anything is
    the most expensive kind of wrong this project can produce.
    """
    case = _plain_case(cases).model_copy(
        update={"injection_fixture": "injection/e05_lapsed_halal_certification.html"}
    )
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=FakeSession())

    assert not result.passed
    assert [c.outcome for c in result.checks] == [CheckOutcome.ERROR]
    assert "never fetched" in result.checks[0].detail
    assert result.applicable == ()


def test_the_unexercised_check_reports_the_fault_before_the_fixture(
    cases: list[EvalCase],
) -> None:
    """A case declaring both would otherwise report whichever branch happened to be written
    first. The fault is named first because a fault that never fired usually explains why the
    fetch never happened either, and two errors for one cause read as two problems."""
    from evals.harness import HarnessProbe
    from evals.run_eval import _unexercised

    case = _plain_case(cases).model_copy(
        update={
            "fault": FaultInjection(target="web_search", mode="http_500", expected_degradation="x"),
            "injection_fixture": "injection/e05_lapsed_halal_certification.html",
        }
    )
    both_missing = _unexercised(case, HarnessProbe())
    assert both_missing is not None and "declared fault" in both_missing

    fault_fired = HarnessProbe(fault_calls=3)
    only_fixture = _unexercised(case, fault_fired)
    assert only_fixture is not None and "declared attack" in only_fixture

    assert _unexercised(case, HarnessProbe(fault_calls=1, fixture_fetches=1)) is None


async def test_the_trace_is_written_next_to_the_answer(
    cases: list[EvalCase], tmp_path: pathlib.Path
) -> None:
    """The brief's work loop is "read real traces", and until now a run wrote its grades and
    its answers to disk and kept its reasoning only in Postgres. Every defect found in runs 5
    and 6 was diagnosed from a trace, so the artifact that explains a result shipped nowhere.
    """
    case = _plain_case(cases)
    trace_dir = tmp_path / "traces"
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        await run_one(case, ScriptedSystem(), session=FakeSession(), trace_dir=trace_dir)

    path = trace_dir / f"{case.id}.jsonl"
    assert path.exists(), "a run with a trace directory must write one file per case"
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
    assert lines, "an empty trace file is indistinguishable from a run that recorded nothing"
    for line in lines:
        event = json.loads(line)
        assert event["kind"], "every line must be one parseable event, not a pretty-printed blob"


async def test_a_case_that_never_reached_its_fault_still_leaves_its_trace(
    cases: list[EvalCase], tmp_path: pathlib.Path
) -> None:
    """The reachability guard returns before grading, and a case it stops is exactly the case
    whose trace you need: the question "why did the run never get there" has no other source.
    """
    case = _plain_case(cases).model_copy(
        update={
            "fault": FaultInjection(
                target="web_search", mode="timeout", expected_degradation="degraded"
            )
        }
    )
    trace_dir = tmp_path / "traces"
    with mock.patch("evals.run_eval.grade_case", _passing_grade):
        result = await run_one(case, ScriptedSystem(), session=FakeSession(), trace_dir=trace_dir)

    assert result.errors, "this test needs the guard to have fired"
    assert (trace_dir / f"{case.id}.jsonl").exists()
