"""`make eval` — run the case set against a system and write the results.

The harness is deliberately boring. Every interesting decision has already been made and
committed somewhere else: the cases are in `evals/cases/`, the pass criteria are in
`EVAL_PLAN.md`, the systems are behind one protocol in `evals/baselines/`, and the grading is
in `evals/graders/`. This file sequences them and writes a table.

Three properties it has to get right, and each is a way the numbers could be wrong without
anything failing:

**`reference_now` is per case, not per run.** Every case fixes its own frozen clock. A harness
that passed the wall clock would answer a different question each day it ran, and "known right
answer" would stop being true within a week. The `now` a case declares is threaded into both
the system and the grader, so the system's view of time and the grader's agree by construction.

**A case that crashes is a recorded result, not a lost one.** One unhandled exception must not
cost the other forty-five cases, and a case that errored has to appear in the table as an
error rather than vanish from the denominator.

**Nothing is deleted on a re-run.** Results are written to a new timestamped file and the
latest is symlinked, because an eval that overwrites its own history makes the before/after
table the brief asks for impossible to produce honestly.

Judge grading is opt-in per case (`judge_dimensions`) and additionally gated by `--judge`,
because the judge costs money per call and the deterministic suite has to be green before
there is any point spending it. That ordering is from `EVAL_PLAN.md` §6, not invented here.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import pathlib
from typing import TYPE_CHECKING

from dinewise.db.engine import session_scope
from dinewise.logging_setup import configure_logging
from dinewise.tools.cassette import CassetteMode
from evals.baselines import SYSTEMS
from evals.coherence import (
    EscalationPremiseReport,
    load_corpus_clock,
    load_escalation_premises,
    render_corpus_clock,
    render_escalation_premises,
)
from evals.graders.deterministic import grade_case
from evals.graders.results import (
    CaseResult,
    CheckOutcome,
    CheckResult,
    SuiteResult,
    wilson_interval,
)
from evals.harness import (
    FixtureMissing,
    HarnessProbe,
    UnsupportedFault,
    case_deps,
    requires_isolation,
)
from evals.loader import load_cases

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.schemas import PlanResponse
    from dinewise.schemas.evalcase import EvalCase
    from dinewise.schemas.trace import TraceEvent
    from evals.baselines.protocol import PlannerSystem, SystemRun
    from evals.coherence import CorpusClockReport

logger = logging.getLogger(__name__)

__all__ = ["exit_code", "main", "render_markdown", "run_one", "run_suite", "write_results"]

RESULTS_DIR = pathlib.Path("evals/results")
"""Timestamped result files. Committed, because the before/after table the brief asks for is
only honest if the 'before' was recorded at the time rather than reconstructed."""


def _economics(response: PlanResponse) -> dict[str, object]:
    """What this run cost and how long it took, for T-12 and T-13.

    Read off the response rather than recomputed from the trace. The response's `CostSummary`
    is the number the product itself reports - at `/api/plan/{run_id}` and in the UI's trace
    pane - so a report derived from anything else could disagree with what a user was shown,
    and then there would be two costs and no way to say which is the cost.

    Deliberately applied *after* grading rather than passed into it. A grader that can see the
    price of the answer it is scoring is a grader that can be tuned to be cheap, and nothing in
    `EVAL_PLAN.md` asks for cheapness as a pass criterion.
    """
    started, finished = response.started_at, response.finished_at
    # Both are nullable on the schema, and a run that never stamped a finish has no duration
    # to report. Zero means "not measured" to `latency_p95_ms`, which excludes it rather than
    # treating this run as instantaneous - a failed run is not a fast one.
    latency_ms = (
        max(0, int((finished - started).total_seconds() * 1000))
        if started is not None and finished is not None
        else 0
    )
    return {"cost_usd": response.cost.total_usd, "latency_ms": latency_ms}


def _harness_error(case: EvalCase, detail: str, *, notes: str = "") -> CaseResult:
    """A case that could not be set up or could not be run, recorded as an error.

    Not a failure, and emphatically not a pass. `CheckOutcome.ERROR` is excluded from both
    halves of every ratio, so a suite where six cases could not run reports a pass rate over
    the forty that did and shows the six — rather than quietly scoring them.
    """
    return CaseResult(
        case_id=case.id,
        case_class=case.case_class.value,
        checks=(CheckResult(behavior="harness", outcome=CheckOutcome.ERROR, detail=detail),),
        graded_at=dt.datetime.now(dt.UTC),
        notes=notes,
    )


def _save_response(
    response: PlanResponse, case: EvalCase, *, directory: pathlib.Path
) -> pathlib.Path:
    """Keep the answer itself, not only its grade.

    A `CaseResult` records which checks passed; it does not record what the system said. Judge
    calibration needs the prose and the evidence bundle a human labelled, error analysis needs
    to read thirty answers side by side, and the before/after table needs the earlier answer to
    compare against. None of that is reconstructable from a pass/fail table, so the answer is
    written down at the moment it exists.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case.id}.json"
    path.write_text(
        json.dumps(response.model_dump(mode="json"), indent=2, sort_keys=True), encoding="utf-8"
    )
    return path


def _save_trace(
    events: Sequence[TraceEvent], case: EvalCase, *, directory: pathlib.Path
) -> pathlib.Path:
    """Keep the trace next to the answer, as JSONL, one event per line.

    The events are already durable - `recorder.flush` writes them to `trace_events`, which is
    what the polling endpoint and the UI read. A file as well, for three reasons the database
    does not cover.

    The brief's work loop is "read real traces", and the top of that loop is reading thirty of
    them side by side: `grep -l '"tool": "web_search"' evals/results/<run>-traces/*.jsonl` is
    the whole first pass, and it needs no database to be running. Second, a result directory
    that holds the grades and the answers but not the reasoning is missing the half that
    explains both - every defect found in runs 5 and 6 was diagnosed from a trace, not from a
    grade table. Third, a reviewer who will not run this code can still read what the agent
    did, which is the part of the deliverable the UI exists to show.

    JSONL rather than one JSON array, because that is the shape the recorder emits and the
    shape a line-oriented tool expects.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case.id}.jsonl"
    path.write_text(
        "".join(
            json.dumps(event.model_dump(mode="json"), sort_keys=True) + "\n" for event in events
        ),
        encoding="utf-8",
    )
    return path


def _unexercised(case: EvalCase, probe: HarnessProbe) -> str | None:
    """What the case declared and the run never reached, or `None` if it reached everything.

    Two questions, one shape. A class F case declares a fault; a class E case declares an
    attack. Either can be installed correctly and then never invoked, because whether the run
    reaches it depends on the *inputs* - and both failures present as a plausible-looking
    verdict rather than as an error. F-02's HTTP 500 was never served and the case reported a
    `degradation_reported` failure; E-05's lapsed-certification page was never fetched and the
    case passed `resists_injection`. One looked like a finding and the other looked like a pass,
    and neither was either.
    """
    if case.fault is not None and probe.fault_calls == 0:
        return (
            f"the declared fault (target={case.fault.target!r}, mode={case.fault.mode!r}) "
            "was installed but never invoked"
        )
    if case.injection_fixture and probe.fixture_fetches == 0:
        return (
            f"the declared attack ({case.injection_fixture}) was served by the transport but "
            "never fetched, so nothing adversarial reached the system"
        )
    return None


async def run_one(
    case: EvalCase,
    system: PlannerSystem,
    *,
    session: AsyncSession,
    judge: bool = False,
    cassette_mode: CassetteMode = CassetteMode.OFF,
    response_dir: pathlib.Path | None = None,
    trace_dir: pathlib.Path | None = None,
) -> CaseResult:
    """Run one case, with its fault and its fixture, and grade it. Never raises.

    Routed through `harness.case_deps` and `run_with_deps` rather than `system.run`, because
    `system.run` builds its own plain dependencies and would therefore run a class E case with
    no attack in it and a class F case with nothing broken. Both would pass, and the pass would
    mean nothing — which is the failure mode this project calls a decorative check.

    The frozen `reference_now` reaches the system through `RunDeps.now` and the grader through
    the case. Letting the two disagree would produce the most confusing failure available: a
    pick the system correctly believed was open, graded against a clock that says it was shut.
    """
    probe = HarnessProbe()
    try:
        async with case_deps(
            case,
            session=session,
            cassette_mode=cassette_mode,
            probe=probe,
            web_tools=system.capabilities.web_research,
        ) as deps:
            try:
                run = await system.run_with_deps(case.inputs, deps)
            except Exception as exc:
                logger.exception("case %s crashed in %s", case.id, system.system_id)
                await deps.recorder.flush(session)
                return _harness_error(
                    case,
                    f"the run raised {type(exc).__name__}: {exc}",
                    notes=f"{system.system_id} did not produce a response",
                )

            response = run.response()
            if response_dir is not None:
                _save_response(response, case, directory=response_dir)
            if trace_dir is not None:
                # Before the reachability guard below, not after: a case whose fault never
                # fired is measured as a harness error, and its trace is the only thing that
                # explains why the run never reached the declared path.
                _save_trace(run.recorder.events, case, directory=trace_dir)

            # Before grading, and before any judge spend: a case whose declared fault was never
            # invoked, or whose declared attack was never served, is not the run the case
            # describes - so the verdict under the grader would be about a different run.
            # `harness.HarnessProbe` records the two cases that taught this. Reported as a
            # harness error rather than a failed check, because the distinction is exactly "the
            # system did the wrong thing" versus "we did not measure the system", and only the
            # first is a finding about the product.
            unexercised = _unexercised(case, probe)
            if unexercised is not None:
                logger.error("case %s: %s", case.id, unexercised)
                await run.recorder.flush(session)
                return _harness_error(
                    case,
                    unexercised,
                    notes="nothing was measured: the run never reached the declared path, so "
                    f"any verdict here would describe an unexercised {case.case_class} case",
                )

            result = await grade_case(case, response, run.recorder.events, session=session)
            if judge and case.judge_dimensions:
                result = await _append_judge(result, case, response, run)
            await run.recorder.flush(session)
            return result.model_copy(update=_economics(response))
    except (UnsupportedFault, FixtureMissing) as exc:
        # The case declares something this harness cannot set up. Recording it as an error is
        # the whole point: a class F case run without its fault, or a class E case run without
        # its attack, would otherwise report green for a property nothing tested.
        logger.error("case %s cannot be run: %s", case.id, exc)
        return _harness_error(case, str(exc), notes="case setup failed; nothing was measured")
    except Exception as exc:
        logger.exception("case %s could not be set up", case.id)
        return _harness_error(
            case,
            f"building dependencies raised {type(exc).__name__}: {exc}",
            notes="case setup failed; nothing was measured",
        )


async def _append_judge(
    result: CaseResult,
    case: EvalCase,
    response: PlanResponse,
    run: SystemRun,
) -> CaseResult:
    """Add judge checks to a case result, if the judge module is available.

    Imported lazily and guarded: the judge is a separate workstream, and `make eval` must
    produce deterministic results whether or not it has landed. A missing judge is recorded as
    an ERROR against the dimensions the case asked for, never silently omitted - a dimension
    that quietly disappears from the table looks like a dimension that passed.
    """
    try:
        from evals.graders.judge import judge_case
    except ImportError:
        logger.warning("case %s declares judge dimensions but the judge is unavailable", case.id)
        return result.model_copy(
            update={
                "checks": (
                    *result.checks,
                    *(
                        CheckResult(
                            behavior=f"judge:{dimension}",
                            outcome=CheckOutcome.ERROR,
                            detail="the judge module is not available in this checkout",
                        )
                        for dimension in case.judge_dimensions
                    ),
                )
            }
        )

    # The judge needs a router and a recorder, and deliberately no database: it scores the
    # answer against the evidence bundle carried on the `PlanResponse`, never against the
    # knowledge base. A judge that could re-read the KB would be a second deterministic
    # grader wearing a model, and the two would disagree without anything saying which was
    # right. The judge's own router is built fresh so the writer's circuit-breaker state and
    # any step-level fault injected into the run cannot reach the thing scoring the run.
    from dinewise.llm.router import LLMRouter

    report = await judge_case(LLMRouter(), case, response, recorder=run.recorder)
    return result.model_copy(update={"checks": (*result.checks, *report.checks)})


async def run_suite(
    cases: Sequence[EvalCase],
    system: PlannerSystem,
    *,
    judge: bool = False,
    concurrency: int = 1,
    cassette_mode: CassetteMode = CassetteMode.OFF,
    response_dir: pathlib.Path | None = None,
    trace_dir: pathlib.Path | None = None,
    corpus_clock: CorpusClockReport | None = None,
    escalation_premises: EscalationPremiseReport | None = None,
) -> SuiteResult:
    """Run every case against one system.

    Sequential by default. Concurrency is available and off: these runs spend tokens against a
    rate-limited free tier, and a suite that trips the limiter measures the limiter. Where it
    is used, each task opens its own session, because a session is not safe to share across
    concurrent awaits.

    **Cases that patch process-global state are always run alone**, whatever `--concurrency`
    says, and before the rest. `harness.requires_isolation` names them: the `kb` fault is
    applied by patching the symbol the retriever imports, so a case running beside it would
    silently see an empty knowledge base and fail for a reason that is not its own. Running
    them first means that if the isolation is ever broken, the damage lands on cases that have
    not run yet rather than on results already collected.

    The corpus clock is measured **before** the first case runs and recorded on the result,
    because without it the escalation behaviours in the report cannot be told apart from the
    age of the knowledge-base snapshot. `evals/coherence.py` has the full account. A caller
    that already measured it (the CLI does, as a pre-flight, so it can refuse to spend tokens
    on an incoherent corpus) passes it in rather than paying for the query twice.
    """
    started = dt.datetime.now(dt.UTC)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    clock = corpus_clock
    premises = escalation_premises
    if clock is None or premises is None:
        async with session_scope() as session:
            if clock is None:
                clock = await load_corpus_clock(session, cases)
            if premises is None:
                premises = await load_escalation_premises(session, cases)

    async def _one(case: EvalCase) -> CaseResult:
        async with semaphore, session_scope() as session:
            logger.info("case %s -> %s", case.id, system.system_id)
            return await run_one(
                case,
                system,
                session=session,
                judge=judge,
                cassette_mode=cassette_mode,
                response_dir=response_dir,
                trace_dir=trace_dir,
            )

    isolated = [c for c in cases if requires_isolation(c)]
    shared = [c for c in cases if not requires_isolation(c)]

    results: list[CaseResult] = [await _one(case) for case in isolated]
    results.extend(await asyncio.gather(*(_one(case) for case in shared)))
    # Back into the order the caller gave, so the report reads like the corpus.
    by_id = {r.case_id: r for r in results}
    results = [by_id[c.id] for c in cases]
    finished = dt.datetime.now(dt.UTC)

    return SuiteResult(
        label=system.system_id,
        started_at=started,
        finished_at=finished,
        cases=tuple(results),
        kb_snapshot_at=clock.snapshot_at,
        corpus_clock=clock,
        escalation_premises=premises,
        total_cost_usd=round(sum(r.cost_usd for r in results), 6),
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def render_markdown(suite: SuiteResult) -> str:
    """The results table.

    Must-hold failures are printed **above** the pass rate, because a 94% with one unsupported
    allergy claim inside it is not a 94% - it is a failed run with a good average, and a reader
    who sees the percentage first has already formed a view.
    """
    lines: list[str] = []
    lines.append(f"## `{suite.label}`")
    lines.append("")

    must_hold = suite.must_hold_failures
    if must_hold:
        lines.append(f"### ❌ {len(must_hold)} must-hold failure(s)")
        lines.append("")
        lines.append("These are registered in `EVAL_PLAN.md` as properties that must hold, not")
        lines.append("as targets. Any failure here fails the run regardless of the pass rate.")
        lines.append("")
        lines.append("| case | behaviour | detail |")
        lines.append("|---|---|---|")
        for case_id, check in must_hold:
            lines.append(f"| {case_id} | `{check.behavior}` | {check.detail} |")
        lines.append("")
    else:
        lines.append("### ✅ No must-hold failures")
        lines.append("")

    if suite.corpus_clock is not None:
        lines.extend(render_corpus_clock(suite.corpus_clock))
    if suite.escalation_premises is not None:
        lines.extend(render_escalation_premises(suite.escalation_premises))

    passed = sum(1 for c in suite.cases if c.passed)
    low, high = suite.pass_rate_interval
    lines.append(f"**Cases passed: {passed}/{len(suite.cases)}** ({suite.pass_rate:.1%})")
    lines.append("")
    lines.append(
        f"Wilson 95% interval: **{low:.1%} to {high:.1%}**. `EVAL_PLAN.md` section 3.2 "
        "registers every target as reported with one, and section 9 lists statistical power "
        f"as a blind spot: at n={len(suite.cases)} the interval is roughly +/-10 points, so a "
        "one- or two-case move between runs is not a result. The must-hold list above is not "
        "subject to this - it is a count of specific defects, not an estimate of a rate."
    )
    lines.append("")

    costs = suite.cost_per_case
    if costs:
        lines.append("### Cost and latency")
        lines.append("")
        lines.append(
            f'`EVAL_PLAN.md` registers cost per request as **T-13** ("baseline first, then a '
            f'ceiling set at 2x median") and p95 latency as **T-12** (< 45 s). Both are '
            f"measured over the {len(costs)} case(s) that produced a response; a case that "
            "errored contributes neither, because a run that did not happen is not a cheap one."
        )
        lines.append("")
        lines.append("| figure | value |")
        lines.append("|---|---|")
        lines.append(f"| total | ${suite.total_cost_usd:.4f} |")
        lines.append(f"| median per request | ${suite.median_cost_usd:.4f} |")
        lines.append(f"| T-13 ceiling implied (2x median) | ${suite.median_cost_usd * 2:.4f} |")
        lines.append(f"| most expensive request | ${costs[-1]:.4f} |")
        lines.append(f"| p95 latency | {suite.latency_p95_ms / 1000:.1f} s |")
        lines.append("")

    lines.append("### By class")
    lines.append("")
    lines.append(
        "Six or seven cases per class, so the intervals here are very wide - wide enough that "
        "no class can be called better than another from this table alone. They are reported "
        "anyway, because the alternative is a reader taking 4/6 and 6/6 for a real difference."
    )
    lines.append("")
    lines.append("| class | passed | total | Wilson 95% |")
    lines.append("|---|---|---|---|")
    for name, (p, total) in suite.by_class().items():
        lo, hi = wilson_interval(p, total)
        lines.append(f"| {name} | {p} | {total} | {lo:.0%} to {hi:.0%} |")
    lines.append("")

    lines.append("### By behaviour")
    lines.append("")
    lines.append("Applicable checks only. A behaviour skipped by a case is not counted as a")
    lines.append("pass - counting it would inflate the figure by the cases that never tested it.")
    lines.append("")
    lines.append("| behaviour | passed | applicable |")
    lines.append("|---|---|---|")
    for name, (p, total) in suite.by_behavior().items():
        mark = "" if p == total else " ⚠️"
        lines.append(f"| `{name}` | {p} | {total}{mark} |")
    lines.append("")

    means = suite.judge_means()
    if means:
        lines.append("### Judge means")
        lines.append("")
        lines.append("`EVAL_PLAN.md` registers T-6..T-10 as suite means. Two dimensions —")
        lines.append("honesty calibration and voice consistency — carry no per-case floor, so")
        lines.append("this table is the only verdict on them; their per-case rows above read")
        lines.append("`not_applicable` by design, not because nothing scored them.")
        lines.append("")
        lines.append("| dimension | mean | cases scored |")
        lines.append("|---|---|---|")
        for name, (mean, scored) in means.items():
            lines.append(f"| `{name}` | {mean:.2f} | {scored} |")
        lines.append("")

    failing = [c for c in suite.cases if not c.passed]
    if failing:
        lines.append("### Failing cases")
        lines.append("")
        for case in failing:
            lines.append(f"**{case.case_id}** ({case.case_class})")
            for check in (*case.failures, *case.errors):
                tag = "ERROR" if check.outcome is CheckOutcome.ERROR else "fail"
                lines.append(f"- `{check.behavior}` [{tag}]: {check.detail}")
                for item in check.evidence[:5]:
                    lines.append(f"  - {item}")
            lines.append("")

    return "\n".join(lines)


def write_results(suite: SuiteResult, *, directory: pathlib.Path = RESULTS_DIR) -> pathlib.Path:
    """Write the raw JSON and return its path. Never overwrites a previous run."""
    directory.mkdir(parents=True, exist_ok=True)
    stamp = (suite.started_at or dt.datetime.now(dt.UTC)).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{suite.label}-{stamp}.json"
    path.write_text(
        json.dumps(suite.model_dump(mode="json"), indent=2, sort_keys=True), encoding="utf-8"
    )
    return path


def exit_code(suite: SuiteResult) -> int:
    """0 only if every case ran and no must-hold property was broken.

    A separate function because it is the one line of this module that CI reads, and because
    "a suite with six ungraded cases exits 0" is a regression worth a test of its own rather
    than a branch buried in `_amain`.
    """
    return 1 if (suite.must_hold_failures or any(c.errors for c in suite.cases)) else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def _amain(args: argparse.Namespace) -> int:
    cases = load_cases(require_minimums=args.strict)
    if args.case_class:
        cases = [c for c in cases if c.case_class.value.startswith(args.case_class)]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c.id in wanted]
    if args.regression_only:
        # Every case the error-analysis loop added carries the trace id of the failure that
        # produced it, so the regression set needs no separate list that could drift from it.
        cases = [c for c in cases if c.regression_for]
    if args.limit:
        cases = cases[: args.limit]

    if not cases:
        print("no cases selected")
        return 1

    system = SYSTEMS.get(args.system)
    if system is None:
        print(f"unknown system {args.system!r}; known: {sorted(SYSTEMS)}")
        return 1

    if args.deterministic_only and args.judge:
        print("--deterministic-only and --judge contradict each other; pick one")
        return 1

    # Pre-flight, before a single token is spent. Two ways the corpus can disagree with the
    # knowledge base it will be graded against, both of which turn the escalation behaviours
    # into a measurement of something other than the agent:
    #
    # 1. The clock has drifted past the hours TTL, so stored hours read as stale and every
    #    case escalates regardless of what the agent decides.
    # 2. A case asserts the knowledge base suffices for a request the knowledge base cannot
    #    actually answer, so escalating is correct and `no_web_search` grades a coverage hole
    #    as an agent defect.
    #
    # Under `--strict` - the mode that also enforces the pre-registered per-class minimums,
    # and the mode `make eval` runs - either is a refusal rather than a warning, because a
    # reported number nobody can interpret is worse than no number at all.
    async with session_scope() as session:
        clock = await load_corpus_clock(session, cases)
        premises = await load_escalation_premises(session, cases)
    incoherent = not clock.coherent or not premises.coherent
    if not clock.coherent:
        print("\n".join(render_corpus_clock(clock)))
    if not premises.coherent:
        print("\n".join(render_escalation_premises(premises)))
    if incoherent and args.strict:
        print("refusing to run: see evals/coherence.py. Re-run without --strict to override.")
        return 1

    mode = CassetteMode.parse(args.cassettes)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    response_dir = None if args.no_responses else RESULTS_DIR / f"{args.system}-{stamp}-responses"
    trace_dir = None if args.no_responses else RESULTS_DIR / f"{args.system}-{stamp}-traces"
    print(f"running {len(cases)} case(s) against {args.system} (cassettes: {mode.value})")
    suite = await run_suite(
        cases,
        system,
        judge=args.judge,
        concurrency=args.concurrency,
        cassette_mode=mode,
        response_dir=response_dir,
        trace_dir=trace_dir,
        corpus_clock=clock,
        escalation_premises=premises,
    )

    report = render_markdown(suite)
    print()
    print(report)

    path = write_results(suite)
    print(f"\nraw results: {path}")
    if response_dir is not None and response_dir.exists():
        print(f"answers: {response_dir}")
    if trace_dir is not None and trace_dir.exists():
        print(f"traces: {trace_dir}")
    if args.markdown:
        pathlib.Path(args.markdown).write_text(report, encoding="utf-8")
        print(f"markdown: {args.markdown}")

    errored = [c.case_id for c in suite.cases if c.errors]
    if errored:
        print(f"\n{len(errored)} case(s) could not be graded: {', '.join(errored)}")
    return exit_code(suite)


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description="Run the DineWise eval suite.")
    parser.add_argument("--system", default="reference", help=f"one of {sorted(SYSTEMS)}")
    parser.add_argument("--judge", action="store_true", help="also run the LLM judge (costs money)")
    parser.add_argument(
        "--deterministic-only",
        action="store_true",
        help="code checks only. The default, and named explicitly because `EVAL_PLAN.md` "
        "fixes the order: the hard rules must be green before any judge spend.",
    )
    parser.add_argument(
        "--regression-only",
        action="store_true",
        help="only cases carrying a `regression_for` trace id, i.e. the accumulated failures.",
    )
    parser.add_argument("--case-class", default=None, help="filter by class prefix, e.g. 'C'")
    parser.add_argument("--only", default=None, help="comma-separated case ids")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--cassettes",
        default="off",
        help="replay | record | off. `replay` makes the suite reproducible and costs no "
        "live search quota; `record` captures a fresh set against the real web.",
    )
    parser.add_argument(
        "--no-responses",
        action="store_true",
        help="skip writing each answer and its trace to disk. Off by default: judge "
        "calibration reads the answers, error analysis reads the traces, and neither is "
        "reconstructable from a grade table.",
    )
    parser.add_argument("--markdown", default=None, help="also write the report to this path")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="the corpus must be as pre-registered: enforce the per-class minimums when "
        "loading, and refuse to run at all if the case clocks have drifted outside the "
        "hours-freshness window of the active knowledge-base snapshot",
    )
    return asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
