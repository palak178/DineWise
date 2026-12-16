"""`make judge` — score answers that were already produced, without re-running the system.

The judge reads an answer and its evidence bundle. It never reads the knowledge base and it
never calls the agents, so nothing about it requires the system under test to run again.
`run_eval.py` already writes every answer to `<run>-responses/` for exactly this reason. This
module closes the loop: it takes a finished run's JSON plus that directory and adds the judge
dimensions to it.

Three reasons it exists as a separate entry point rather than as a flag on a full run:

**Judging is cheap and running is not.** The reference system bills a real AWS account at a
measured median of $0.1167 per case; the judge is pinned to a cross-vendor flash model on a
free tier. Coupling the two means every rubric edit costs a full suite. The brief's work loop
asks us to *check the grader itself*, and a grader you cannot afford to re-run is a grader you
will not check.

**The thing being judged must not move.** Iterating a rubric against freshly generated answers
confounds two changes at once: a score that rises could be a better rubric or a luckier run.
Re-judging one frozen set of answers isolates the rubric.

**It makes the judge auditable after the fact.** Every judge call is recorded to a trace
alongside the scores, so a reviewer can read what the judge was shown and which spans it
quoted without taking the number on trust.

### What this does NOT recompute, stated because it would be easy to miss

The deterministic checks in the output are **copied verbatim from the prior run**. They are
not re-derived. That is deliberate — re-deriving them would grade yesterday's answers against
today's database and silently produce a third set of numbers belonging to neither run — but it
means the pass rate reported here is the prior run's pass rate plus the judge's verdicts, and
the report says so above the table rather than leaving a reader to assume a fresh measurement.

Re-judging is idempotent: any `judge:` check already on a case result is dropped before the
new ones are appended, so running this twice does not produce two scores per dimension.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import pathlib
from typing import TYPE_CHECKING

from dinewise.logging_setup import configure_logging
from dinewise.schemas import PlanResponse
from dinewise.trace.recorder import TraceRecorder
from evals.graders.judge import BEHAVIOR_PREFIX, judge_case
from evals.graders.results import CaseResult, CheckOutcome, CheckResult, SuiteResult
from evals.loader import load_cases
from evals.run_eval import RESULTS_DIR, render_markdown, write_results

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.schemas.evalcase import EvalCase

logger = logging.getLogger(__name__)

__all__ = [
    "load_answers",
    "main",
    "provenance",
    "rejudge",
    "rejudge_one",
    "responses_dir_for",
]


def responses_dir_for(run_json: pathlib.Path) -> pathlib.Path:
    """Where `run_eval.py` put the answers for this run.

    Derived rather than asked for, because the two paths are written by one run and a
    mismatched pair is the one mistake that would attach a judge's scores to the wrong answers
    without anything failing.
    """
    return run_json.with_name(f"{run_json.stem}-responses")


def load_answers(directory: pathlib.Path) -> dict[str, PlanResponse]:
    """Read `<case>.json` back into the response object the judge expects.

    A file that will not validate is logged and skipped rather than raising: one corrupt answer
    out of forty-seven should cost that case its judge scores, not the whole report. The skip
    surfaces as an ERROR against the case in `rejudge_one`, because a dimension that quietly
    disappears from the table looks like a dimension that passed.
    """
    answers: dict[str, PlanResponse] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            answers[path.stem] = PlanResponse.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            logger.error("answer %s did not validate as a PlanResponse: %s", path, exc)
    return answers


def _without_judge_checks(result: CaseResult) -> tuple[CheckResult, ...]:
    """The deterministic checks only, so a re-judge replaces rather than accumulates."""
    return tuple(c for c in result.checks if not c.behavior.startswith(BEHAVIOR_PREFIX))


def _missing_answer(result: CaseResult, case: EvalCase) -> CaseResult:
    """A case whose answer was not saved: every declared dimension becomes an ERROR.

    Never a pass and never a zero. `CheckOutcome.ERROR` is excluded from both halves of every
    ratio, so an unjudgeable case shows up as unjudged rather than as a bad answer — the same
    rule `run_eval.py` applies to a case that could not run at all.
    """
    return result.model_copy(
        update={
            "checks": (
                *_without_judge_checks(result),
                *(
                    CheckResult(
                        behavior=f"{BEHAVIOR_PREFIX}{dimension}",
                        outcome=CheckOutcome.ERROR,
                        detail="no saved answer for this case; re-run with responses enabled",
                    )
                    for dimension in case.judge_dimensions
                ),
            )
        }
    )


async def rejudge_one(
    result: CaseResult,
    case: EvalCase,
    answers: Mapping[str, PlanResponse],
    *,
    trace_dir: pathlib.Path | None = None,
) -> CaseResult:
    """Attach judge checks to one recorded case result."""
    if not case.judge_dimensions:
        return result
    response = answers.get(case.id)
    if response is None:
        logger.warning("case %s declares judge dimensions but no answer was saved", case.id)
        return _missing_answer(result, case)

    # A fresh router per case, for the same reason `run_eval._append_judge` builds one: the
    # judge must not inherit circuit-breaker state or an injected fault from the run it is
    # scoring. Imported here rather than at module import so that reading this file, or
    # importing it in a test, needs no provider credentials.
    from dinewise.llm.router import LLMRouter

    recorder = TraceRecorder(
        run_id=f"judge_{case.id}",
        trace_id=f"judge_{result.trace_id or case.id}",
        write_jsonl=False,
        register=False,
    )
    report = await judge_case(LLMRouter(), case, response, recorder=recorder)
    if trace_dir is not None:
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / f"{case.id}.jsonl").write_text(
            "".join(
                json.dumps(event.model_dump(mode="json"), sort_keys=True) + "\n"
                for event in recorder.events
            ),
            encoding="utf-8",
        )
    return result.model_copy(update={"checks": (*_without_judge_checks(result), *report.checks)})


class _Pace:
    """A floor on the interval between judge calls, because the judge runs on a free tier.

    The first replay ran 47 cases at concurrency 2 and lost **25 of 61 dimensions** to HTTP
    429, which is not a judge defect and not a product defect - it is a measurement that did
    not happen, and the affected dimensions were correctly recorded as ERROR rather than
    scored. Retrying harder is the wrong fix: a per-minute cap is refusing to answer, so
    concurrency makes it worse and a retry ladder just spends the next minute's budget early.

    Spacing the *starts* is the fix. Judge calls are independent, each takes a second or two
    and the whole replay is offline, so paced-and-complete beats fast-and-full-of-holes.
    """

    def __init__(self, rpm: int) -> None:
        self._interval = 60.0 / rpm if rpm > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self, calls: int = 1) -> None:
        """Hold until this case's share of the budget is due.

        `calls` is how many model calls the case is about to make - one per declared dimension,
        since the judge scores one dimension per call. Pacing per *case* rather than per call
        would let a case with four dimensions fire four requests back to back and trip the
        cap anyway, which is the burst that produced the 429s in the first place.
        """
        if self._interval <= 0 or calls <= 0:
            return
        async with self._lock:
            loop = asyncio.get_running_loop()
            delay = max(0.0, self._next - loop.time())
            self._next = max(loop.time(), self._next) + self._interval * calls
        if delay:
            await asyncio.sleep(delay)


async def rejudge(
    prior: SuiteResult,
    cases: Sequence[EvalCase],
    answers: Mapping[str, PlanResponse],
    *,
    concurrency: int = 1,
    rpm: int = 0,
    trace_dir: pathlib.Path | None = None,
) -> SuiteResult:
    """Return `prior` with judge checks added to every case that declares dimensions.

    A case present in the prior run but absent from the corpus is kept untouched and logged:
    the corpus can legitimately have moved on, and dropping the case would change the
    denominator of a pass rate this function is not entitled to change.
    """
    by_id = {case.id: case for case in cases}
    semaphore = asyncio.Semaphore(max(1, concurrency))
    pace = _Pace(rpm)

    async def _one(result: CaseResult) -> CaseResult:
        case = by_id.get(result.case_id)
        if case is None:
            logger.warning(
                "case %s is in the run but not in the corpus; left as recorded", result.case_id
            )
            return result
        async with semaphore:
            # Duplicates collapse in `judge_case`, so the call count is the distinct set.
            await pace.wait(len(set(case.judge_dimensions)))
            return await rejudge_one(result, case, answers, trace_dir=trace_dir)

    graded = await asyncio.gather(*(_one(result) for result in prior.cases))
    return prior.model_copy(
        update={
            "label": f"{prior.label}+judge",
            "cases": tuple(graded),
            "finished_at": dt.datetime.now(dt.UTC),
        }
    )


def provenance(run_json: pathlib.Path, responses: pathlib.Path, judged: SuiteResult) -> str:
    """The header that keeps this report from being mistaken for a fresh run."""
    scored = sum(
        1
        for case in judged.cases
        if any(c.behavior.startswith(BEHAVIOR_PREFIX) for c in case.checks)
    )
    return (
        f"> **Judge replay.** The deterministic checks below are the ones recorded in "
        f"`{run_json}` at the time of that run; they were **not** recomputed, because "
        f"re-deriving them against the database as it stands today would produce a third set "
        f"of numbers belonging to neither run. What is new here is the judge: "
        f"{scored} of {len(judged.cases)} cases declare judge dimensions and were scored "
        f"against the answers in `{responses}`. See `evals/judge_replay.py` for why judging "
        f"is decoupled from running.\n"
    )


async def _amain(args: argparse.Namespace) -> int:
    run_json = pathlib.Path(args.run)
    if not run_json.is_file():
        print(f"no such run file: {run_json}")
        return 1
    responses = pathlib.Path(args.responses) if args.responses else responses_dir_for(run_json)
    if not responses.is_dir():
        print(f"no answers directory at {responses}; re-run the suite without --no-responses")
        return 1

    prior = SuiteResult.model_validate_json(run_json.read_text(encoding="utf-8"))
    cases = load_cases(require_minimums=False)
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c.id in wanted]
        prior = prior.model_copy(
            update={"cases": tuple(c for c in prior.cases if c.case_id in wanted)}
        )
        if not prior.cases:
            print("no cases selected")
            return 1

    answers = load_answers(responses)
    print(f"judging {len(prior.cases)} recorded case(s) from {run_json}")

    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    trace_dir = None if args.no_traces else RESULTS_DIR / f"judge-{stamp}-traces"
    judged = await rejudge(
        prior,
        cases,
        answers,
        concurrency=args.concurrency,
        rpm=args.rpm,
        trace_dir=trace_dir,
    )

    report = provenance(run_json, responses, judged) + "\n" + render_markdown(judged)
    print()
    print(report)

    path = write_results(judged)
    print(f"\nraw results: {path}")
    if trace_dir is not None and trace_dir.exists():
        print(f"judge traces: {trace_dir}")
    if args.markdown:
        pathlib.Path(args.markdown).write_text(report, encoding="utf-8")
        print(f"markdown: {args.markdown}")
    return 0


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Add judge dimensions to a finished run, without re-running the system."
    )
    parser.add_argument("run", help="path to a run's JSON, e.g. evals/results/reference-….json")
    parser.add_argument(
        "--responses",
        default=None,
        help="the answers directory. Defaults to the run file's own `<stem>-responses`.",
    )
    parser.add_argument("--only", default=None, help="comma-separated case ids")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--rpm",
        type=int,
        default=10,
        help="ceiling on judge model calls per minute. The judge is pinned to a free tier to "
        "keep it cross-vendor from the writer, and a free tier answers a per-minute cap with "
        "429s: the first replay lost 25 of 61 dimensions that way. 0 disables pacing.",
    )
    parser.add_argument(
        "--no-traces",
        action="store_true",
        help="skip writing the judge's own calls to disk. Off by default: the spans it quoted "
        "are what makes the instrument auditable.",
    )
    parser.add_argument("--markdown", default=None, help="also write the report to this path")
    return asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
