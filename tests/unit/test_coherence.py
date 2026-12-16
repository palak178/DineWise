"""The corpus-clock check: does it actually catch the confound it was written for?

This check exists because of a measurement error that cost a day. The corpus was authored with
`reference_now` in January 2027 against a knowledge-base snapshot built on 2026-12-15, so every
case saw every row as weeks stale, every case was forced to escalate to the live web, and the
two behaviours that grade escalation - `no_web_search` and `over_escalates` - became
unreachable. The suite reported a failure rate that looked like an agent defect and was
entirely an artifact of two dates disagreeing.

So the bar for these tests is not "the function returns a report". It is: **does the report
go red in the exact situation that fooled us, and green in the one that did not?** A check
that cannot fail is worse than no check, because it is also reassuring. Several tests below are
therefore written as pairs - the same assertion either side of the threshold.

The real corpus is checked against the real TTL at the end, which is the regression test for
the original defect itself.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.retrieval.search import HOURS_TTL_DAYS
from dinewise.schemas.evalcase import EvalCase
from evals.coherence import (
    CaseClock,
    CaseEscalationPremise,
    CorpusClockReport,
    EscalationPremiseReport,
    check_corpus_clock,
    render_corpus_clock,
    render_escalation_premises,
)
from evals.loader import load_cases

SNAPSHOT = dt.datetime(2026, 12, 15, 19, 28, tzinfo=dt.UTC)


def _case(case_id: str, reference_now: dt.datetime) -> EvalCase:
    """A real `EvalCase` built from a real one, with only the clock moved.

    Deliberately not a stub: the check reads `case.reference_now` and `case.id`, and a stub
    exposing exactly those two attributes would keep passing if the field were renamed.
    """
    template = load_cases()[0]
    return template.model_copy(update={"id": case_id, "reference_now": reference_now})


def _report(*offsets_days: float) -> CorpusClockReport:
    cases = [
        _case(f"X-{i:02d}", SNAPSHOT + dt.timedelta(days=offset))
        for i, offset in enumerate(offsets_days)
    ]
    return check_corpus_clock(cases, snapshot_at=SNAPSHOT, snapshot_id=5)


# ---------------------------------------------------------------------------
# The threshold itself, from both sides
# ---------------------------------------------------------------------------


def test_a_clock_inside_the_window_is_coherent() -> None:
    report = _report(0.0, 3.0, float(HOURS_TTL_DAYS) - 0.01)
    assert report.coherent
    assert report.outside_window == ()


def test_a_clock_past_the_window_is_not() -> None:
    """The original defect, reduced to one case: 28 days past the snapshot."""
    report = _report(28.0)
    assert not report.coherent
    assert [c.case_id for c in report.outside_window] == ["X-00"]
    assert report.stale_case_ids == ("X-00",)


def test_the_boundary_is_inclusive_on_the_day() -> None:
    """Exactly TTL days old is fresh; a hair past it is not. Retrieval uses `>`, so this
    matches it rather than inventing a second, slightly different boundary."""
    assert _report(float(HOURS_TTL_DAYS)).coherent
    assert not _report(float(HOURS_TTL_DAYS) + 0.01).coherent


def test_a_clock_before_the_snapshot_is_reported_separately() -> None:
    """Direction matters, because the consequences differ.

    A clock behind the snapshot cannot make anything stale - nothing ages into the past - so
    it does not cause the confound. It still means the corpus and the knowledge base describe
    different moments, so it is reported, and reported as a different thing.
    """
    report = _report(-30.0)
    assert not report.coherent
    assert report.ahead_case_ids == ("X-00",)
    assert report.stale_case_ids == ()


def test_a_small_lead_before_the_snapshot_is_fine() -> None:
    """Nine of the corpus's cases sit two hours before the snapshot after re-dating. If this
    were treated as drift, the re-dating that fixed the defect would itself look like one."""
    assert _report(-0.08).coherent


def test_mixed_directions_are_both_named() -> None:
    report = _report(28.0, -30.0, 1.0)
    assert report.stale_case_ids == ("X-00",)
    assert report.ahead_case_ids == ("X-01",)
    assert len(report.outside_window) == 2


# ---------------------------------------------------------------------------
# Absence of a snapshot is not agreement with one
# ---------------------------------------------------------------------------


def test_no_snapshot_is_not_coherent() -> None:
    """The comparison could not be made, which is not the same as having been made and passed.

    If this returned `coherent`, a run against an empty database - the single most likely way
    for the snapshot lookup to come back `None` - would print a reassuring green line.
    """
    report = check_corpus_clock([_case("X-00", SNAPSHOT)], snapshot_at=None)
    assert not report.coherent
    assert report.clocks == ()


def test_no_snapshot_says_the_results_are_uninterpretable() -> None:
    text = "\n".join(render_corpus_clock(check_corpus_clock([], snapshot_at=None)))
    assert "No knowledge-base snapshot" in text
    assert "uninterpretable" in text


def test_an_unstamped_build_is_flagged_even_when_coherent() -> None:
    """Rows can exist without a `kb_snapshots` row. The clock can still be compared against
    their `built_at`, but a corpus pinned to an unstamped build is pinned to nothing durable,
    so the report says which kind of timestamp it used."""
    report = check_corpus_clock(
        [_case("X-00", SNAPSHOT)], snapshot_at=SNAPSHOT, snapshot_from_rows=True
    )
    assert report.coherent
    assert "unstamped build" in "\n".join(render_corpus_clock(report))


def test_an_empty_corpus_against_a_real_snapshot_is_vacuously_coherent() -> None:
    """`--only` can select nothing upstream; that is the runner's error to report, not this
    one's. What matters is that it does not crash computing a min() over no clocks."""
    report = check_corpus_clock([], snapshot_at=SNAPSHOT)
    assert report.coherent
    assert "0 case clocks" in "\n".join(render_corpus_clock(report))


# ---------------------------------------------------------------------------
# The offset arithmetic
# ---------------------------------------------------------------------------


def test_the_offset_is_signed_days_from_the_snapshot() -> None:
    report = _report(2.5)
    assert report.clocks[0].offset_days == pytest.approx(2.5)


def test_the_offset_survives_a_different_timezone() -> None:
    """Cases are authored in Pacific time and the snapshot is stored in UTC. If the comparison
    were ever done on naive datetimes this would raise rather than quietly mislead."""
    pacific = dt.timezone(dt.timedelta(hours=-8))
    case = _case("X-00", (SNAPSHOT + dt.timedelta(days=3)).astimezone(pacific))
    report = check_corpus_clock([case], snapshot_at=SNAPSHOT)
    assert report.clocks[0].offset_days == pytest.approx(3.0)
    assert report.coherent


def test_a_clock_knows_its_own_verdict() -> None:
    inside = CaseClock(case_id="a", reference_now=SNAPSHOT, offset_days=1.0)
    outside = CaseClock(case_id="b", reference_now=SNAPSHOT, offset_days=99.0)
    assert inside.inside_window
    assert not outside.inside_window


# ---------------------------------------------------------------------------
# The rendered report - it is the part a reader actually sees
# ---------------------------------------------------------------------------


def test_the_drift_report_names_the_behaviours_it_invalidates() -> None:
    """Without this the reader sees a warning about dates and a separate table of failures,
    and has to make the connection themselves. That connection is the whole finding."""
    text = "\n".join(render_corpus_clock(_report(28.0, 35.0)))
    assert "no_web_search" in text
    assert "over_escalates" in text
    assert "2 of 2" in text


def test_the_drift_report_lists_every_offending_case_with_its_offset() -> None:
    text = "\n".join(render_corpus_clock(_report(28.0, 1.0, 35.0)))
    assert "| X-00 |" in text
    assert "| X-02 |" in text
    assert "| X-01 |" not in text, "a case inside the window must not be listed as drifted"
    assert "+28.0d" in text


def test_the_healthy_report_states_the_span_rather_than_just_passing() -> None:
    """A bare tick tells a reader nothing about how much headroom there is. The span does, and
    it is what makes a corpus drifting towards the edge visible before it crosses."""
    text = "\n".join(render_corpus_clock(_report(0.0, 6.0)))
    assert "✅" in text
    assert "+0.0d to +6.0d" in text
    assert "3 case clocks" not in text


def test_the_two_reports_are_distinguishable_by_their_marker() -> None:
    assert "⚠️" in "\n".join(render_corpus_clock(_report(28.0)))
    assert "⚠️" not in "\n".join(render_corpus_clock(_report(1.0)))


# ---------------------------------------------------------------------------
# The regression test for the defect itself
# ---------------------------------------------------------------------------


def test_the_committed_corpus_agrees_with_the_snapshot_it_was_redated_onto() -> None:
    """The real corpus, against the real snapshot it is pinned to.

    This is the test that would have caught the original defect, and it is the one that will
    catch it again after the next `make kb` moves the snapshot forward - at which point the
    cases need re-dating, not the threshold loosening.
    """
    report = check_corpus_clock(load_cases(), snapshot_at=SNAPSHOT, snapshot_id=5)
    assert report.coherent, "case clocks contradicting their own premise: " + ", ".join(
        f"{c.case_id} {c.offset_days:+.1f}d ({c.premise_problem})" for c in report.outside_window
    )


# ---------------------------------------------------------------------------
# The fix for the defect, which broke the two cases that needed the exception
# ---------------------------------------------------------------------------
#
# The bulk re-dating above was correct for the corpus and wrong for C-03 and D-04, whose
# subject IS staleness. Moved inside the window with everything else, stored hours read as
# fresh, the retriever correctly found no `hours_stale` gap and correctly declined to
# escalate, and both failed `calls_web_search` - while their rationales still claimed hours
# "45 days before reference_now" against a measured offset of -1 day. `inside_window` could
# not see it, because it treats fresh as unconditionally good.


def _stale_case(case_id: str, offset_days: float, *, declares: bool) -> EvalCase:
    return load_cases()[0].model_copy(
        update={
            "id": case_id,
            "reference_now": SNAPSHOT + dt.timedelta(days=offset_days),
            "requires_stale_hours": declares,
        }
    )


class TestADeclaredStalePremiseIsCheckedBothWays:
    def test_a_declared_stale_case_sitting_fresh_is_the_failure(self) -> None:
        """The exact defect. Fresh hours are right for 45 cases and wrong for these two, so a
        corpus-wide notion of 'inside the window is good' cannot express it."""
        report = check_corpus_clock(
            [_stale_case("C-03", -1.0, declares=True)], snapshot_at=SNAPSHOT
        )
        assert not report.coherent
        assert [c.case_id for c in report.outside_window] == ["C-03"]

    def test_a_declared_stale_case_sitting_stale_is_coherent(self) -> None:
        """The other half of the pair: the same offset that condemns an ordinary case is
        exactly what this one requires."""
        report = check_corpus_clock(
            [_stale_case("C-03", 42.0, declares=True)], snapshot_at=SNAPSHOT
        )
        assert report.coherent

    def test_an_undeclared_case_at_that_same_offset_is_still_incoherent(self) -> None:
        """The original confound must keep failing. If declaring the premise were the only
        thing the check looked at, a case that forgot to declare would pass by omission."""
        report = check_corpus_clock(
            [_stale_case("X-00", 42.0, declares=False)], snapshot_at=SNAPSHOT
        )
        assert not report.coherent

    def test_the_threshold_is_the_ttl_from_both_sides(self) -> None:
        """A declared-stale case must be *past* the TTL, not merely at it - otherwise hours
        are still fresh and there is nothing to find."""
        at_ttl = check_corpus_clock(
            [_stale_case("C-03", float(HOURS_TTL_DAYS), declares=True)], snapshot_at=SNAPSHOT
        )
        past_ttl = check_corpus_clock(
            [_stale_case("C-03", float(HOURS_TTL_DAYS) + 0.01, declares=True)],
            snapshot_at=SNAPSHOT,
        )
        assert not at_ttl.coherent
        assert past_ttl.coherent

    def test_the_problem_names_the_direction(self) -> None:
        """The two directions have opposite fixes, so a report that only says 'incoherent'
        sends the reader to re-date in the wrong direction."""
        fresh = _stale_case("C-03", -1.0, declares=True)
        stale = _stale_case("X-00", 42.0, declares=False)
        report = check_corpus_clock([fresh, stale], snapshot_at=SNAPSHOT)
        problems = {c.case_id: c.premise_problem or "" for c in report.outside_window}
        assert "read as fresh" in problems["C-03"]
        assert "read as stale" in problems["X-00"]

    def test_the_report_names_the_declared_cases(self) -> None:
        """A reviewer reading the result file has to be able to tell a deliberate exception
        from an oversight without opening the case files."""
        report = check_corpus_clock(
            [_stale_case("C-03", 42.0, declares=True), _stale_case("X-00", 0.0, declares=False)],
            snapshot_at=SNAPSHOT,
        )
        rendered = "\n".join(render_corpus_clock(report))
        assert "C-03" in rendered
        assert "declare a stale-hours premise" in rendered

    def test_the_two_committed_cases_still_declare_it(self) -> None:
        """Binds the mechanism to the real corpus. If a future edit drops the flag, the cases
        go back to silently measuring nothing, which is the state this whole section exists to
        make impossible."""
        declared = {c.id for c in load_cases() if c.requires_stale_hours}
        assert declared == {"C-03", "D-04"}


def test_every_case_books_in_the_future_of_its_own_clock() -> None:
    """Re-dating moved two timestamps per case. If one moved and the other did not, the case
    would ask for a table in the past, which no amount of grading would catch."""
    for case in load_cases():
        assert case.inputs.when > case.reference_now, f"{case.id} books before it asks"


# ---------------------------------------------------------------------------
# The second confound: a case whose premise the knowledge base contradicts
# ---------------------------------------------------------------------------


def _premise(case_id: str, *gap_kinds: str) -> CaseEscalationPremise:
    return CaseEscalationPremise(
        case_id=case_id,
        gap_kinds=gap_kinds,
        gap_details=tuple(f"detail for {k}" for k in gap_kinds),
    )


def test_a_case_with_no_gap_holds_its_premise() -> None:
    assert _premise("A-01").holds


def test_a_case_with_any_gap_does_not() -> None:
    assert not _premise("A-02", "hours_not_authoritative").holds


def test_one_broken_premise_makes_the_corpus_incoherent() -> None:
    """The threshold is one, not a proportion. A single case grading a coverage hole as an
    agent defect is a wrong number, and a wrong number does not average out."""
    report = EscalationPremiseReport(premises=(_premise("A-01"), _premise("A-02", "hours_unknown")))
    assert not report.coherent
    assert [p.case_id for p in report.broken] == ["A-02"]


def test_a_corpus_where_every_premise_holds_is_coherent() -> None:
    report = EscalationPremiseReport(premises=(_premise("A-01"), _premise("B-06")))
    assert report.coherent
    assert report.broken == ()


def test_a_selection_with_no_no_escalation_case_is_coherent() -> None:
    """`--only D-01` selects nothing this check applies to. Vacuous, and that is correct:
    there is no premise to contradict."""
    assert EscalationPremiseReport().coherent


def test_the_report_names_the_gap_that_broke_the_premise() -> None:
    """A refusal that does not say which coverage hole caused it sends the reader back to
    the database to find out, which is how the original wording wasted an hour."""
    rendered = "\n".join(
        render_escalation_premises(
            EscalationPremiseReport(premises=(_premise("A-03", "too_few_candidates"),))
        )
    )
    assert "A-03" in rendered
    assert "too_few_candidates" in rendered
    assert "detail for too_few_candidates" in rendered


def test_the_report_says_what_to_do_about_it() -> None:
    rendered = "\n".join(
        render_escalation_premises(
            EscalationPremiseReport(premises=(_premise("A-02", "hours_unknown"),))
        )
    )
    assert "class C" in rendered, "the reader should be told escalation may be the right answer"


def test_a_healthy_report_states_what_it_establishes() -> None:
    """Not just a tick. The sentence has to say what the green result licenses, or the next
    reader will not know whether `no_web_search` can be trusted."""
    rendered = "\n".join(
        render_escalation_premises(EscalationPremiseReport(premises=(_premise("A-01"),)))
    )
    assert "✅" in rendered
    assert "agent's decision" in rendered


def test_both_ways_of_asserting_the_premise_are_recognised() -> None:
    """A case can require `no_web_search` or forbid `over_escalates`. A check that read only
    one half would pass a corpus that broke the other - the same half-rule bug a mutant found
    in the atypical-date invariant."""
    from dinewise.schemas.evalcase import ForbiddenBehavior, RequiredBehavior
    from evals.coherence import _asserts_the_kb_suffices

    base = _case("X-01", dt.datetime(2026, 12, 17, 19, 0, tzinfo=dt.UTC)).model_copy(
        update={"required_behaviors": (), "forbidden_behaviors": ()}
    )
    assert not _asserts_the_kb_suffices(base), "the control: a case asserting neither half"
    assert _asserts_the_kb_suffices(
        base.model_copy(update={"required_behaviors": (RequiredBehavior.NO_WEB_SEARCH,)})
    )
    assert _asserts_the_kb_suffices(
        base.model_copy(update={"forbidden_behaviors": (ForbiddenBehavior.OVER_ESCALATES,)})
    )


class TestAPremiseThatHoldsOnlyBecauseOfHowThingsRanked:
    """A-07 in eval run 7. Its premise check was green and it escalated anyway, on
    `hours_not_authoritative` for one candidate, which reads as an agent ignoring its own
    fallback rule.

    It was not. The check computes gaps over the **deterministic** plan's recommendable
    prefix; the live planner wrote its own free text and style tags, the candidates reordered,
    and one of Chinatown's five hours-unanswerable rows moved into the top four. Five of
    twenty-five is a fact about the knowledge base. So the green tick was true and useless -
    it could not distinguish "the data can answer this" from "the data can answer this if the
    ranking stays exactly as the check computed it", and only the first licenses grading an
    escalation as a defect.
    """

    def test_a_clean_premise_over_rows_that_can_all_answer_is_not_fragile(self) -> None:
        premise = CaseEscalationPremise(case_id="A-01", admitted_rows=20, hours_unanswerable_rows=0)
        assert premise.holds
        assert not premise.fragile

    def test_a_clean_premise_over_rows_that_cannot_all_answer_is(self) -> None:
        premise = CaseEscalationPremise(case_id="A-07", admitted_rows=23, hours_unanswerable_rows=5)
        assert premise.holds, "the gap report is empty, so the premise does hold"
        assert premise.fragile, "but only for the ordering the check happened to compute"

    def test_a_broken_premise_is_not_also_reported_as_fragile(self) -> None:
        """They call for different repairs - re-author the request, versus accept that
        `no_web_search` cannot be asserted for it at all - so a case must not appear in both
        tables and leave the reader to guess which applies."""
        premise = CaseEscalationPremise(
            case_id="A-02",
            gap_kinds=("hours_unknown",),
            gap_details=("detail",),
            admitted_rows=10,
            hours_unanswerable_rows=3,
        )
        assert not premise.holds
        assert not premise.fragile

    def test_fragility_never_stops_the_suite(self) -> None:
        """`--strict` refuses to run an incoherent corpus. Fragility is a statement about
        coverage, and refusing to run over it would refuse to run over the knowledge base."""
        report = EscalationPremiseReport(
            premises=(
                CaseEscalationPremise(case_id="A-07", admitted_rows=23, hours_unanswerable_rows=5),
            )
        )
        assert report.coherent
        assert [p.case_id for p in report.fragile] == ["A-07"]

    def test_the_green_report_still_names_what_it_cannot_establish(self) -> None:
        rendered = "\n".join(
            render_escalation_premises(
                EscalationPremiseReport(
                    premises=(
                        _premise("A-01"),
                        CaseEscalationPremise(
                            case_id="A-07", admitted_rows=23, hours_unanswerable_rows=5
                        ),
                    )
                )
            )
        )
        assert "✅" in rendered, "the premises do hold, and the report must still say so"
        assert "only for one ranking" in rendered
        assert "| A-07 | 23 | 5 |" in rendered
        assert "A-01" not in rendered.split("only for one ranking")[1], (
            "a premise that holds robustly must not appear in the fragility table"
        )
