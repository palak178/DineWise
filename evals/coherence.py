"""Does the corpus's frozen clock agree with the knowledge base it is graded against?

This module exists because of a real measurement error, and the comment is the point of it.

Every case fixes a `reference_now`. Retrieval ages stored opening hours against that clock and
raises an `HOURS_STALE` gap when they are older than `HOURS_TTL_DAYS`, which forces escalation
to the live web. The corpus was first authored with `reference_now` in January and February
2027 while the active knowledge-base snapshot was built on 2026-12-15 — so **every** case saw
**every** row as 28 to 56 days stale and escalated. Two consequences, neither of which
announced itself:

* `no_web_search` and `over_escalates` were unreachable. Any case registering them failed for a
  reason that had nothing to do with the agent, and the suite was measuring the age of a
  snapshot while appearing to measure a decision.
* The failure looked exactly like an agent defect. The trace said `hours_stale: hours older
  than 7 days for 5 candidate(s)`, which is true, correct, and completely misleading about
  where the problem was.

So the check is not hygiene. It is the difference between a number that means something and a
number that does not, and it has to run on every suite so the condition cannot return silently
the next time `make kb` moves the snapshot forward.

What it deliberately does **not** do is adjust anything. A harness that quietly re-dated cases
at runtime would hide the same confound one layer deeper, and the dates a case declares are
part of what it tests - a shift of three days changes the weekday, and a shift onto 25 December
changes the question entirely. Re-dating is a reviewable edit to the case files, recorded in
each file, not a runtime correction.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.retrieval.search import HOURS_TTL_DAYS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.schemas.evalcase import EvalCase

__all__ = [
    "CaseClock",
    "CaseEscalationPremise",
    "CorpusClockReport",
    "EscalationPremiseReport",
    "check_corpus_clock",
    "load_corpus_clock",
    "load_escalation_premises",
    "render_corpus_clock",
    "render_escalation_premises",
]


class CaseClock(BaseModel):
    """Where one case's frozen clock sits relative to the snapshot it will be graded against."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    reference_now: dt.datetime
    offset_days: float = Field(
        description="`reference_now` minus the snapshot timestamp, in days. Negative means the "
        "case asks its question before the snapshot was taken, which ages nothing and is "
        "therefore harmless; positive past the TTL is the condition that forces escalation."
    )
    requires_stale_hours: bool = Field(
        default=False,
        description="Mirrors `EvalCase.requires_stale_hours`. Carried onto the clock so the "
        "verdict below can be computed per case instead of corpus-wide.",
    )

    @property
    def inside_window(self) -> bool:
        """True when stored hours of snapshot age are still fresh at this case's clock.

        Both directions are allowed. A clock behind the snapshot cannot make anything stale,
        but a corpus drifting far behind its knowledge base is still authored against a
        different world than the one it is graded in, so it is reported rather than excused.
        """
        return abs(self.offset_days) <= HOURS_TTL_DAYS

    @property
    def premise_holds(self) -> bool:
        """Does the snapshot actually give this case the freshness its premise assumes?

        The distinction between this and `inside_window` is the whole of the second
        measurement error this module records, and it cost two cases.

        The first error was corpus-wide staleness: every clock sat 28-56 days past the
        snapshot, so every case escalated and `no_web_search` was unreachable. The fix was a
        bulk re-dating of every case back inside the window, and it worked.

        It also silently destroyed C-03 and D-04. Those two exist *specifically* to test that
        hours past their TTL force a live check, and a uniform shift applied to every case
        moved them inside the window along with the rest - so stored hours read as fresh, the
        retriever correctly found no staleness gap, correctly declined to escalate, and both
        cases failed `calls_web_search`. Their `rationale` still said "45 days before
        `reference_now`" while the measured offset was **-1 day**. The prose and the data
        contradicted each other for an entire suite and nothing compared them, because
        `inside_window` treats fresh as unconditionally good.

        So the check is now two-directional and per case. A case that declares a stale premise
        must genuinely be stale; a case that does not must genuinely be fresh. The second half
        catches the original confound, the first half catches the fix for it, and a future bulk
        re-dating fails loudly on the exceptions instead of quietly neutering them.
        """
        if self.requires_stale_hours:
            return self.offset_days > HOURS_TTL_DAYS
        return self.inside_window

    @property
    def premise_problem(self) -> str | None:
        """Why this clock is wrong, in the words a reader needs. `None` when it is right."""
        if self.premise_holds:
            return None
        if self.requires_stale_hours:
            return (
                f"declares a stale-hours premise but sits {self.offset_days:+.1f}d from the "
                f"snapshot, inside the {HOURS_TTL_DAYS}-day window - stored hours read as "
                "fresh, so the staleness this case exists to test is not present and "
                "`calls_web_search` cannot pass"
            )
        return (
            f"sits {self.offset_days:+.1f}d from the snapshot, outside the "
            f"{HOURS_TTL_DAYS}-day window - stored hours read as stale, which forces "
            "escalation regardless of what the agent decides"
        )


class CorpusClockReport(BaseModel):
    """The corpus-wide verdict, carried into the result file so the evidence ships with it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_at: dt.datetime | None = None
    snapshot_id: int | None = None
    snapshot_from_rows: bool = Field(
        default=False,
        description="True when no `kb_snapshots` row was stamped and the timestamp came from "
        "the rows' own `built_at`. Reported because a corpus pinned to an unstamped build is "
        "pinned to nothing in particular.",
    )
    ttl_days: int = HOURS_TTL_DAYS
    clocks: tuple[CaseClock, ...] = ()

    @property
    def outside_window(self) -> tuple[CaseClock, ...]:
        """Clocks whose premise the snapshot does not support, in either direction.

        Named for the condition it was built to find and kept that way deliberately: it is
        referenced from the runner, the report and the tests, and a rename would be a wide
        diff that buries the one-line change that matters. What it *means* is now
        "premise broken", which includes a declared-stale case that is sitting fresh - see
        `CaseClock.premise_holds`.
        """
        return tuple(c for c in self.clocks if not c.premise_holds)

    @property
    def coherent(self) -> bool:
        """No snapshot at all is not coherence - it means the comparison could not be made."""
        return self.snapshot_at is not None and not self.outside_window

    @property
    def stale_case_ids(self) -> tuple[str, ...]:
        """Cases whose clock is far enough *past* the snapshot to force escalation."""
        return tuple(c.case_id for c in self.clocks if c.offset_days > self.ttl_days)

    @property
    def ahead_case_ids(self) -> tuple[str, ...]:
        """Cases whose clock sits far enough *before* the snapshot to be authored elsewhere."""
        return tuple(c.case_id for c in self.clocks if c.offset_days < -self.ttl_days)


def check_corpus_clock(
    cases: Sequence[EvalCase],
    *,
    snapshot_at: dt.datetime | None,
    snapshot_id: int | None = None,
    snapshot_from_rows: bool = False,
) -> CorpusClockReport:
    """Measure every case's clock against the snapshot. Pure, so it is testable without a database."""
    if snapshot_at is None:
        return CorpusClockReport(snapshot_from_rows=snapshot_from_rows)
    clocks = tuple(
        CaseClock(
            case_id=case.id,
            reference_now=case.reference_now,
            offset_days=(case.reference_now - snapshot_at).total_seconds() / 86400.0,
            requires_stale_hours=case.requires_stale_hours,
        )
        for case in cases
    )
    return CorpusClockReport(
        snapshot_at=snapshot_at,
        snapshot_id=snapshot_id,
        snapshot_from_rows=snapshot_from_rows,
        clocks=clocks,
    )


async def load_corpus_clock(session: AsyncSession, cases: Sequence[EvalCase]) -> CorpusClockReport:
    """Resolve the active snapshot and measure the corpus against it.

    Resolution goes through `kb.stats.resolve_snapshot`, the same function `make kb-stats` and
    `/api/kb/stats` use, so the snapshot an eval result cites is by construction the one the
    rest of the system reports.
    """
    from dinewise.kb.stats import load_rows, resolve_snapshot

    rows = await load_rows(session)
    snapshot = await resolve_snapshot(session, rows)
    return check_corpus_clock(
        cases,
        snapshot_at=snapshot.snapshot_at,
        snapshot_id=snapshot.snapshot_id,
        snapshot_from_rows=snapshot.from_rows,
    )


def render_corpus_clock(report: CorpusClockReport) -> list[str]:
    """Markdown lines for the result file. Returns lines so callers can splice them into a report."""
    lines = ["### Corpus clock vs knowledge-base snapshot", ""]

    if report.snapshot_at is None:
        lines += [
            "⚠️ **No knowledge-base snapshot could be resolved**, so the corpus could not be",
            "checked against one. Every freshness-dependent result below is uninterpretable:",
            "`no_web_search` and `over_escalates` cannot be distinguished from snapshot age.",
            "",
        ]
        return lines

    stamped = (
        "unstamped build (`built_at` on the rows)"
        if report.snapshot_from_rows
        else f"snapshot #{report.snapshot_id}"
    )
    lines.append(
        f"Active snapshot: **{report.snapshot_at:%Y-%m-%d %H:%M %Z}** ({stamped}). "
        f"Hours freshness TTL: **{report.ttl_days} days**."
    )
    lines.append("")

    declared = [c for c in report.clocks if c.requires_stale_hours]
    if declared:
        lines.append(
            f"{len(declared)} case(s) declare a stale-hours premise and are *expected* to sit "
            f"past the window: {', '.join(c.case_id for c in declared)}. For those, sitting "
            "inside it is the failure."
        )
        lines.append("")

    outside = report.outside_window
    if not outside:
        span = [c.offset_days for c in report.clocks if not c.requires_stale_hours]
        # No span to quote when nothing was selected. `--only` can legitimately select zero
        # cases; refusing to format is the runner's job, not this one's.
        where = f" ({min(span):+.1f}d to {max(span):+.1f}d from the snapshot)" if span else ""
        lines += [
            f"✅ All {len(report.clocks)} case clocks match their declared premise"
            f"{where}, so a case that escalates to the live web did so for a reason in the "
            "case, not for the age of the snapshot - and the cases that exist to test "
            "staleness genuinely have stale hours to find.",
            "",
        ]
        return lines

    lines += [
        f"⚠️ **{len(outside)} of {len(report.clocks)} case clocks contradict their own "
        "premise.** Each is named below with the direction of the problem, because the two "
        "directions have opposite fixes: a case that should be fresh and is stale escalates "
        "no matter what the agent decides, and a case that should be stale and is fresh has "
        "nothing to escalate about. Re-date the case (preserving weekday and public-holiday "
        "status) or rebuild against the snapshot it was authored for - never by adjusting it "
        "at runtime, which would hide the confound one layer deeper.",
        "",
        "Either way `no_web_search`, `over_escalates` and `calls_web_search` stop measuring "
        "the agent for the cases listed here: they measure the distance between two dates. "
        "Read their rows in the behaviour table below as unmeasured rather than as failed.",
        "",
    ]
    lines.append("| case | reference_now | offset | problem |")
    lines.append("|---|---|---|---|")
    for clock in outside:
        lines.append(
            f"| {clock.case_id} | {clock.reference_now:%Y-%m-%d %H:%M} | "
            f"{clock.offset_days:+.1f}d | {clock.premise_problem} |"
        )
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# The second confound: a case whose premise the knowledge base contradicts
# ---------------------------------------------------------------------------
#
# Found the same way as the first, in the same run. Three class-A cases failed
# `no_web_search` with "escalated to the web 5 time(s)", which reads as an agent that cannot
# follow its own fallback rule. Recomputing the gap report against the live knowledge base
# said otherwise:
#
#     A-02  hours_not_authoritative  - stored hours only partly parsed for 2 candidates
#     A-03  too_few_candidates       - only 2 survive the hard filters, below a minimum of 4
#     A-04  hours_unknown            - no opening hours on file for 1 candidate
#
# The agent was right and the cases were wrong. Each was written from its author's belief
# about coverage rather than from a measurement of it, and `no_web_search` then graded the
# knowledge base's gaps as an agent defect - the mirror image of the clock confound above.
#
# So the same remedy. The premise is checkable in code, therefore it is checked, and a
# corpus that asserts something its knowledge base contradicts stops the suite instead of
# producing a number that means something else.
#
# What this cannot see: it uses the deterministic plan, so it answers "can the knowledge
# base answer this request without a gap", not "will this run escalate". The live planner is
# an LLM and may widen or narrow the candidate set, which changes the gap report - A-05 has
# a gap under the deterministic plan and did not escalate in the run. A case this check
# passes can therefore still escalate, and that failure *is* the agent's. A case it fails is
# unauthorable as written, whatever the agent does.


class CaseEscalationPremise(BaseModel):
    """One case's assertion that the knowledge base suffices, measured against the KB."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    gap_kinds: tuple[str, ...] = ()
    gap_details: tuple[str, ...] = ()
    admitted_rows: int = Field(
        default=0, description="Rows the hard filters admit, before ranking."
    )
    hours_unanswerable_rows: int = Field(
        default=0,
        description="Of those, how many cannot establish open-or-closed at the case's "
        "datetime from stored data. Any of them landing in the recommendable prefix raises "
        "an hours gap, and which ones land there is decided by a ranking this check does not "
        "compute - so a non-zero count means the premise holds for one ordering rather than "
        "for the request.",
    )

    @property
    def holds(self) -> bool:
        return not self.gap_kinds

    @property
    def fragile(self) -> bool:
        """The premise holds, but only because of how the candidates happened to rank.

        Distinct from `holds` and deliberately not folded into it. A broken premise makes a
        case unauthorable as written; a fragile one makes it a coin flip, and the two call for
        different repairs - re-author the request, versus accept that `no_web_search` cannot
        be asserted here at all.
        """
        return self.holds and self.hours_unanswerable_rows > 0


class EscalationPremiseReport(BaseModel):
    """The corpus-wide verdict, carried into the result file with the evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    premises: tuple[CaseEscalationPremise, ...] = ()

    @property
    def broken(self) -> tuple[CaseEscalationPremise, ...]:
        return tuple(p for p in self.premises if not p.holds)

    @property
    def fragile(self) -> tuple[CaseEscalationPremise, ...]:
        """Premises that hold under this ranking and need not hold under the run's.

        Reported, never fatal. A fragile premise is a statement about the knowledge base, and
        stopping the suite over it would stop it over coverage the corpus cannot change.
        """
        return tuple(p for p in self.premises if p.fragile)

    @property
    def coherent(self) -> bool:
        return not self.broken


def _asserts_the_kb_suffices(case: EvalCase) -> bool:
    """Both halves of the same claim.

    A case can say it either way round - require `no_web_search` or forbid
    `over_escalates` - and a check that read only one half would pass a corpus that broke
    the other. `evals/loader.py:_forbids_escalation` makes the same pairing for the
    atypical-date invariant; the duplication is deliberate there and here, because the two
    live in different layers and a shared import would make `loader` depend on a module that
    needs a database.
    """
    from dinewise.schemas.evalcase import ForbiddenBehavior, RequiredBehavior

    return (
        RequiredBehavior.NO_WEB_SEARCH in case.required_behaviors
        or ForbiddenBehavior.OVER_ESCALATES in case.forbidden_behaviors
    )


async def load_escalation_premises(
    session: AsyncSession, cases: Sequence[EvalCase]
) -> EscalationPremiseReport:
    """Recompute the gap report for every case that asserts the knowledge base suffices.

    Uses `deterministic_plan` rather than the LLM planner on purpose: the question is what
    the knowledge base holds, and routing it through a model would make the answer depend on
    the thing being graded.
    """
    from dinewise.agents.planner import deterministic_plan, spec_from_plan
    from dinewise.neighborhoods import load_neighborhood_config
    from dinewise.retrieval.search import hours_cannot_answer, search, stage_one_rows

    config = load_neighborhood_config()
    premises: list[CaseEscalationPremise] = []
    for case in cases:
        if not _asserts_the_kb_suffices(case):
            continue
        plan = deterministic_plan(case.inputs, config)
        spec = spec_from_plan(plan, case.inputs)
        result = await search(session, spec, now=case.reference_now)
        # Then the same question again, over everything the hard filters admit rather than
        # over the prefix that happened to rank highest. An empty gap report says the premise
        # holds for *this* ordering; this count says whether any other ordering would have
        # broken it.
        admitted, _ = await stage_one_rows(session, spec, case.reference_now)
        unanswerable = 0
        if spec.when is not None:
            unanswerable = sum(
                1 for row in admitted if hours_cannot_answer(row, spec.when, case.reference_now)
            )
        premises.append(
            CaseEscalationPremise(
                case_id=case.id,
                gap_kinds=tuple(g.kind.value for g in result.gap_report.gaps),
                gap_details=tuple(g.detail for g in result.gap_report.gaps),
                admitted_rows=len(admitted),
                hours_unanswerable_rows=unanswerable,
            )
        )
    return EscalationPremiseReport(premises=tuple(premises))


def render_escalation_premises(report: EscalationPremiseReport) -> list[str]:
    """Markdown lines for the result file."""
    lines = ["### Do the no-escalation cases rest on a knowledge base that can answer them?", ""]
    if not report.premises:
        lines += ["No case in this selection asserts that the knowledge base suffices.", ""]
        return lines

    broken = report.broken
    if not broken:
        lines += [
            f"✅ All {len(report.premises)} cases asserting the knowledge base suffices "
            "produce an empty gap report against it, so a case that escalates did so by the "
            "agent's decision rather than because the stored data could not answer it.",
            "",
        ]
        lines += _render_fragility(report)
        return lines

    lines += [
        f"⚠️ **{len(broken)} of {len(report.premises)} cases assert the knowledge base "
        "suffices for a request it cannot answer.** The deterministic gap computation finds "
        "a real gap, so escalating is the correct behaviour and `no_web_search` grades a "
        "coverage hole as an agent defect. Re-author the case against measured coverage, or "
        "move it to class C where escalation is the expected answer.",
        "",
        "| case | gap kinds | detail |",
        "|---|---|---|",
    ]
    for premise in broken:
        lines.append(
            f"| {premise.case_id} | {', '.join(premise.gap_kinds)} | "
            f"{'; '.join(premise.gap_details)} |"
        )
    lines.append("")
    lines += _render_fragility(report)
    return lines


def _render_fragility(report: EscalationPremiseReport) -> list[str]:
    """How much of "the premise holds" is the knowledge base and how much is the ranking.

    The green line above is computed from the deterministic plan's **recommendable prefix**.
    The live planner writes its own free text and style tags, which reorder the candidates, so
    a different set of rows lands in that prefix. If any row the hard filters admit cannot
    establish open-or-closed at the case's datetime, the premise survived by ordering rather
    than by coverage - and `no_web_search` then measures which four rows ranked highest.

    A-07 is the case that forced this. Its premise check was green, it escalated in run 7 on
    `hours_not_authoritative` for one candidate, and the failure read as an agent that cannot
    follow its own fallback rule. Five of Chinatown's twenty-five rows cannot answer
    "open at 12:30 on Saturday 20 December"; the agent was right to go and look.
    """
    fragile = report.fragile
    if not fragile:
        return []
    lines = [
        f"⚠️ **{len(fragile)} of those premises hold only for one ranking.** The check above "
        "computes gaps over the deterministic plan's recommendable prefix; the live planner "
        "reorders the candidates, and any hours-unanswerable row that lands in the prefix "
        "raises a gap. For the cases below, `no_web_search` is therefore partly a measurement "
        "of ranking luck, and an escalation is not by itself an agent defect.",
        "",
        "| case | rows admitted by filters | of those, cannot answer the datetime |",
        "|---|---|---|",
    ]
    for premise in fragile:
        lines.append(
            f"| {premise.case_id} | {premise.admitted_rows} | {premise.hours_unanswerable_rows} |"
        )
    lines.append("")
    return lines
