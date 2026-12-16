"""The gap report: the code half of the escalation decision.

This is the hinge of the agent design, so it gets the most careful tests in the retrieval
layer. The eval criteria "class C always escalates" and "class A never over-escalates" are
properties of these functions, not of a model's mood on the day - which is the entire reason
the decision was put in code.

Each gap also has to carry the *specific* thing that is missing, because the researcher node
is handed those words to search with. A test asserting only `should_escalate is True` would
pass for a gap report that says "something is wrong" and is useless downstream, so the
assertions here check the detail text too.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest

from dinewise.retrieval.search import (
    HOURS_TTL_DAYS,
    MIN_CANDIDATES,
    Gap,
    GapKind,
    GapReport,
    SearchSpec,
    _dietary_gaps,
    _hours_gaps,
    _recommendable,
    closed_on_believable_hours,
    hours_are_stale,
)
from dinewise.schemas import DietaryNeed, DietKind, EvidenceLevel, Severity

# A Friday, so the weekly pattern is exercised without a holiday unless one is chosen.
NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC)
FRIDAY_EVENING = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)
CHRISTMAS_EVENING = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)

OPEN_ALL_WEEK: dict[str, Any] = {
    "weekly": {
        "days": {
            str(day): {"ranges": [{"open_min": 11 * 60, "close_min": 22 * 60}]} for day in range(7)
        },
        "raw": "Mo-Su 11:00-22:00",
    },
    "overrides": [],
}


def _row(
    rid: str,
    *,
    hours: dict[str, Any] | None = None,
    hours_age_days: float | None = 1.0,
    dietary: list[tuple[str, str]] | None = None,
    coverage_tier: str = "deep",
) -> Any:
    return SimpleNamespace(
        id=rid,
        hours=hours,
        hours_fetched_at=(
            None if hours_age_days is None else NOW - dt.timedelta(days=hours_age_days)
        ),
        dietary=[SimpleNamespace(kind=k, level=lvl) for k, lvl in (dietary or [])],
        coverage_tier=coverage_tier,
    )


def _with_christmas_override(closed: bool) -> dict[str, Any]:
    record = {k: v for k, v in OPEN_ALL_WEEK.items()}
    record["overrides"] = [
        {
            "date": "2026-12-25",
            "hours": {"ranges": [] if closed else [{"open_min": 17 * 60, "close_min": 21 * 60}]},
            "reason": "Christmas Day",
        }
    ]
    return record


class TestGapReportShape:
    def test_an_empty_report_does_not_escalate(self) -> None:
        assert GapReport().should_escalate is False

    def test_any_gap_escalates(self) -> None:
        report = GapReport(gaps=(Gap(kind=GapKind.HOURS_UNKNOWN, detail="x"),))
        assert report.should_escalate is True

    def test_because_explains_the_sufficient_case_rather_than_saying_nothing(self) -> None:
        """The trace has to record *why* the knowledge base was enough, not only that it was.
        An empty string here would make a no-escalation run indistinguishable from an
        unrecorded one."""
        text = GapReport(candidates_considered=7).because()
        assert "7 candidates" in text
        assert "sufficient" in text

    def test_because_names_every_gap_kind_and_its_detail(self) -> None:
        report = GapReport(
            gaps=(
                Gap(kind=GapKind.HOURS_UNKNOWN, detail="no hours for 3"),
                Gap(kind=GapKind.ALLERGY_UNVERIFIED, detail="nobody has published"),
            )
        )
        text = report.because()
        assert "hours_unknown: no hours for 3" in text
        assert "allergy_unverified: nobody has published" in text

    def test_kinds_are_deduplicated_but_keep_their_order(self) -> None:
        report = GapReport(
            gaps=(
                Gap(kind=GapKind.HOURS_UNKNOWN, detail="a"),
                Gap(kind=GapKind.THIN_COVERAGE, detail="b"),
                Gap(kind=GapKind.HOURS_UNKNOWN, detail="c"),
            )
        )
        assert report.kinds == (GapKind.HOURS_UNKNOWN, GapKind.THIN_COVERAGE)

    def test_a_gap_is_immutable(self) -> None:
        gap = Gap(kind=GapKind.HOURS_UNKNOWN, detail="x")
        with pytest.raises(ValueError, match="frozen"):
            gap.detail = "y"  # type: ignore[misc]


class TestHoursGaps:
    def test_a_restaurant_with_fresh_covering_hours_produces_no_gap(self) -> None:
        gaps = _hours_gaps([_row("a", hours=OPEN_ALL_WEEK)], FRIDAY_EVENING, NOW)
        assert gaps == []

    def test_missing_hours_are_reported_with_the_count(self) -> None:
        gaps = _hours_gaps(
            [_row("a", hours=None), _row("b", hours=OPEN_ALL_WEEK)], FRIDAY_EVENING, NOW
        )
        assert [g.kind for g in gaps] == [GapKind.HOURS_UNKNOWN]
        assert gaps[0].restaurant_ids == ("a",)
        assert "1 candidate" in gaps[0].detail

    def test_hours_older_than_the_ttl_are_reported_as_stale(self) -> None:
        gaps = _hours_gaps(
            [_row("a", hours=OPEN_ALL_WEEK, hours_age_days=HOURS_TTL_DAYS + 1)],
            FRIDAY_EVENING,
            NOW,
        )
        assert GapKind.HOURS_STALE in {g.kind for g in gaps}

    def test_hours_exactly_at_the_ttl_boundary_are_not_yet_stale(self) -> None:
        gaps = _hours_gaps(
            [_row("a", hours=OPEN_ALL_WEEK, hours_age_days=HOURS_TTL_DAYS)],
            FRIDAY_EVENING,
            NOW,
        )
        assert GapKind.HOURS_STALE not in {g.kind for g in gaps}

    def test_hours_with_no_fetch_timestamp_are_not_called_stale(self) -> None:
        """Unknown age is not the same claim as "old", and reporting it as stale would send
        the researcher to re-verify something that may be current."""
        gaps = _hours_gaps(
            [_row("a", hours=OPEN_ALL_WEEK, hours_age_days=None)], FRIDAY_EVENING, NOW
        )
        assert GapKind.HOURS_STALE not in {g.kind for g in gaps}

    def test_partly_parsed_hours_are_reported_as_not_authoritative(self) -> None:
        """An expression we only half understood can never return OPEN, so the candidate
        cannot answer the question from stored data and needs a readable source."""
        unparseable = {"weekly": {"days": {}, "raw": "Mo-Su sunrise-sunset"}, "overrides": []}
        gaps = _hours_gaps([_row("a", hours=unparseable)], FRIDAY_EVENING, NOW)
        assert GapKind.HOURS_NOT_AUTHORITATIVE in {g.kind for g in gaps}

    def test_no_gap_at_all_when_no_datetime_was_requested(self) -> None:
        """`when=None` is checked by the caller; this documents that the hours check is
        entirely conditional on the diner having said when they are going."""
        spec = SearchSpec()
        assert spec.when is None


class TestThePublicHolidayGap:
    """The canonical case from the brief, and the single most likely way this product would
    confidently send eight people to a closed restaurant."""

    def test_a_holiday_with_no_override_escalates_even_with_perfect_weekly_hours(self) -> None:
        gaps = _hours_gaps([_row("a", hours=OPEN_ALL_WEEK)], CHRISTMAS_EVENING, NOW)
        kinds = {g.kind for g in gaps}
        assert GapKind.PUBLIC_HOLIDAY in kinds
        detail = next(g for g in gaps if g.kind is GapKind.PUBLIC_HOLIDAY).detail
        assert "2026-12-25" in detail
        assert "weekly hours do not govern" in detail

    @pytest.mark.parametrize("closed", [True, False])
    def test_a_published_holiday_override_resolves_the_gap(self, closed: bool) -> None:
        """Either answer is fine - what matters is that the restaurant said something about
        the date. 'Closed on Christmas' is a verified fact, not a gap."""
        gaps = _hours_gaps(
            [_row("a", hours=_with_christmas_override(closed))], CHRISTMAS_EVENING, NOW
        )
        assert GapKind.PUBLIC_HOLIDAY not in {g.kind for g in gaps}

    def test_the_same_restaurant_is_fine_on_an_ordinary_day(self) -> None:
        assert _hours_gaps([_row("a", hours=OPEN_ALL_WEEK)], FRIDAY_EVENING, NOW) == []

    def test_a_holiday_candidate_is_not_also_reported_as_unparseable(self) -> None:
        """Both conditions produce UNKNOWN, and reporting both would tell the researcher to
        go and re-read an expression that parsed perfectly well."""
        gaps = _hours_gaps([_row("a", hours=OPEN_ALL_WEEK)], CHRISTMAS_EVENING, NOW)
        assert GapKind.HOURS_NOT_AUTHORITATIVE not in {g.kind for g in gaps}


class TestDietaryGaps:
    GF_ALLERGY = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
    GF_PREFERENCE = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.PREFERENCE)

    def test_an_allergy_with_a_verified_statement_everywhere_produces_no_gap(self) -> None:
        rows = [_row("a", dietary=[("gluten_free", EvidenceLevel.VERIFIED.value)])]
        assert _dietary_gaps(rows, [self.GF_ALLERGY]) == []

    def test_an_allergy_with_no_statement_anywhere_is_a_gap(self) -> None:
        gaps = _dietary_gaps([_row("a")], [self.GF_ALLERGY])
        assert [g.kind for g in gaps] == [GapKind.ALLERGY_UNVERIFIED]
        assert "inference is not acceptable for an allergy" in gaps[0].detail

    def test_inferred_evidence_does_not_satisfy_an_allergy(self) -> None:
        """The safety invariant, restated at the escalation layer. If `likely` cleared this
        gap, the agent would never go and look and would never say it could not confirm."""
        rows = [_row("a", dietary=[("gluten_free", EvidenceLevel.LIKELY.value)])]
        gaps = _dietary_gaps(rows, [self.GF_ALLERGY])
        assert [g.kind for g in gaps] == [GapKind.ALLERGY_UNVERIFIED]

    def test_unknown_evidence_does_not_satisfy_an_allergy_either(self) -> None:
        rows = [_row("a", dietary=[("gluten_free", EvidenceLevel.UNKNOWN.value)])]
        assert _dietary_gaps(rows, [self.GF_ALLERGY])

    def test_a_preference_is_not_an_escalation_trigger(self) -> None:
        """A vegan diner can be served from inferred evidence, clearly labelled. Escalating
        for every preference would send the agent to the web on almost every request and make
        'class A never over-escalates' unachievable."""
        assert _dietary_gaps([_row("a")], [self.GF_PREFERENCE]) == []

    def test_the_gap_names_which_candidates_are_missing_evidence(self) -> None:
        rows = [
            _row("has", dietary=[("gluten_free", EvidenceLevel.VERIFIED.value)]),
            _row("lacks"),
        ]
        gaps = _dietary_gaps(rows, [self.GF_ALLERGY])
        assert gaps[0].restaurant_ids == ("lacks",)
        assert "1 of 2" in gaps[0].detail

    def test_a_statement_about_a_different_allergen_does_not_count(self) -> None:
        rows = [_row("a", dietary=[("peanut_free", EvidenceLevel.VERIFIED.value)])]
        assert _dietary_gaps(rows, [self.GF_ALLERGY])

    def test_two_allergies_produce_two_independently_reported_gaps(self) -> None:
        """The brief's canonical case has a halal diner and a gluten-free diner, and the
        researcher needs to know which one is unresolved for which restaurant."""
        needs = [
            self.GF_ALLERGY,
            DietaryNeed(kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY),
        ]
        rows = [_row("a", dietary=[("gluten_free", EvidenceLevel.VERIFIED.value)])]
        gaps = _dietary_gaps(rows, needs)
        assert len(gaps) == 1
        assert "peanut_free" in gaps[0].detail

    def test_no_needs_means_no_gaps(self) -> None:
        assert _dietary_gaps([_row("a")], []) == []


class TestSearchSpecDefaults:
    def test_a_default_spec_requests_nothing_and_filters_nothing(self) -> None:
        spec = SearchSpec()
        assert spec.neighborhoods == ()
        assert spec.needs == ()
        assert spec.when is None

    def test_the_candidate_pool_is_larger_than_the_returned_limit(self) -> None:
        """Fusion needs more candidates than it returns, or the two ranked lists overlap so
        heavily that RRF has nothing to disagree about."""
        spec = SearchSpec()
        assert spec.candidate_pool > spec.limit

    def test_the_minimum_candidate_count_is_derived_from_the_request_not_fixed(self) -> None:
        """`too_few_candidates` fires below `max_picks` plus one alternative, and that figure
        has to come from the request. As a fixed 4 it was wrong at both ends of the range the
        contract allows: a one-pick request needs two candidates and was told four, so it went
        to the live web over a shortlist that could answer it twice over, and a five-pick
        request needs six and was told four, so a result that genuinely could not be answered
        reported no gap at all. The corpus has a case at each bound."""
        assert SearchSpec().recommendable == MIN_CANDIDATES, (
            "the default request should still need the historical four"
        )
        assert SearchSpec(recommendable=2).recommendable == 2
        assert SearchSpec(recommendable=6).recommendable == 6

    def test_a_misspelled_field_is_rejected_rather_than_silently_ignored(self) -> None:
        with pytest.raises(ValueError, match="neighbourhoods"):
            SearchSpec(neighbourhoods=["mission"])  # type: ignore[call-arg]


class TestTheGapChecksAreScopedToWhatCouldBeRecommended:
    """A gap matters when it affects a restaurant we would show the diner.

    Found in the first full 46-case run. `spec.limit` is 20 and a request asks for three
    picks plus a fallback, so a single row at **rank 18** with no stored hours sent the whole
    run to the live web - over a restaurant that could never have been recommended, for a
    question nobody would ask about it. A-05 failed `over_escalates` on exactly that, with a
    coherent clock and a correct gap report; the fallback rule itself was wrong.

    Measured against the real knowledge base before and after: A-05's premise went from
    broken to holding, and A-02's affected-candidate count fell from 2 to 1.
    """

    def test_a_row_past_the_recommendable_window_raises_no_hours_gap(self) -> None:
        rows = [_row(f"ok-{i}", hours=OPEN_ALL_WEEK) for i in range(4)]
        rows.append(_row("no-hours", hours=None))
        spec = SearchSpec(recommendable=4)
        assert _hours_gaps(_recommendable(rows, spec), FRIDAY_EVENING, NOW) == []

    def test_the_same_row_inside_the_window_does(self) -> None:
        """The failing half. A window that swallowed every gap would be a fallback rule that
        never fires, which is the opposite defect and a worse one."""
        rows = [_row("no-hours", hours=None)]
        rows += [_row(f"ok-{i}", hours=OPEN_ALL_WEEK) for i in range(4)]
        spec = SearchSpec(recommendable=4)
        gaps = _hours_gaps(_recommendable(rows, spec), FRIDAY_EVENING, NOW)
        assert [g.kind for g in gaps] == [GapKind.HOURS_UNKNOWN]

    def test_the_last_recommendable_rank_is_inside_the_window(self) -> None:
        """Rank 4 of 4 is the fallback pick. It is shown to the diner, so it counts."""
        rows = [_row(f"ok-{i}", hours=OPEN_ALL_WEEK) for i in range(3)]
        rows.append(_row("no-hours", hours=None))
        spec = SearchSpec(recommendable=4)
        gaps = _hours_gaps(_recommendable(rows, spec), FRIDAY_EVENING, NOW)
        assert [g.kind for g in gaps] == [GapKind.HOURS_UNKNOWN]

    def test_the_first_rank_past_the_window_is_outside_it(self) -> None:
        """The other side of the same boundary, so an off-by-one cannot hide."""
        rows = [_row(f"ok-{i}", hours=OPEN_ALL_WEEK) for i in range(4)]
        rows.append(_row("no-hours", hours=None))
        spec = SearchSpec(recommendable=4)
        assert _hours_gaps(_recommendable(rows, spec), FRIDAY_EVENING, NOW) == []

    def test_the_gap_names_only_the_rows_it_actually_checked(self) -> None:
        """The ids go to the researcher as search targets. Naming a row that was never
        examined would send it looking for an answer to a question nobody asked."""
        rows = [_row("inside", hours=None), _row("ok", hours=OPEN_ALL_WEEK)]
        rows.append(_row("outside", hours=None))
        spec = SearchSpec(recommendable=2)
        (gap,) = _hours_gaps(_recommendable(rows, spec), FRIDAY_EVENING, NOW)
        assert gap.restaurant_ids == ("inside",)

    def test_an_allergy_gap_is_deliberately_not_scoped_this_way(self) -> None:
        """The asymmetry is the point, not an oversight.

        A missed hours gap costs a wasted trip the diner can pre-empt with the phone number
        we hand them. A missed allergy gap is the failure this product exists to prevent, and
        over-searching costs a few cents. When the two sides of a trade are that unequal the
        cheap side wins - the same argument `safety/dietary.py` makes about inference.
        """
        rows = [_row(f"ok-{i}", dietary=[("gluten_free", "verified")]) for i in range(4)]
        rows.append(_row("unverified", dietary=[]))
        needs = (DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),)
        gaps = _dietary_gaps(rows, needs)
        assert [g.kind for g in gaps] == [GapKind.ALLERGY_UNVERIFIED]
        assert gaps[0].restaurant_ids == ("unverified",)

    def test_the_window_comes_from_the_request_not_the_plan(self) -> None:
        """How many restaurants the diner asked for is a requirement. A planner that could
        widen it could switch the fallback rule off by asking for more picks."""
        from dinewise.agents.planner import spec_from_plan
        from dinewise.agents.state import RetrievalPlan
        from tests.unit.agent_harness import canonical_request

        request = canonical_request(max_picks=3)
        spec = spec_from_plan(RetrievalPlan(reasoning="x"), request)
        assert spec.recommendable == 4


# ---------------------------------------------------------------------------
# The open-at-datetime hard constraint
# ---------------------------------------------------------------------------
#
# It did not exist until 2026-12-17. `FilterSpec` carried no datetime, `build_filter_query`
# wrote no clause for one, and `describe_filters` never mentioned hours - so the constraint
# named in the design, drawn in the architecture diagram and graded as a must-hold was simply
# absent. The second full eval run recommended a cafe that shuts at 18:00 for a 23:30 booking,
# the same cafe for 19:30, and a restaurant closed Mondays and Tuesdays for a Tuesday 07:30.
# Hours reached the gap report and the `hours_note` and never once removed a candidate.

CLOSED_EVENINGS: dict[str, Any] = {
    "weekly": {
        "days": {
            str(day): {"ranges": [{"open_min": 8 * 60, "close_min": 18 * 60}]} for day in range(7)
        },
        "raw": "Mo-Su 08:00-18:00",
    },
    "overrides": [],
}

SHUT_FRIDAYS: dict[str, Any] = {
    "weekly": {
        "days": {
            str(day): {"ranges": [] if day == 4 else [{"open_min": 11 * 60, "close_min": 22 * 60}]}
            for day in range(7)
        },
        "raw": "Sa-Th 11:00-22:00; Fr off",
    },
    "overrides": [],
}


class TestOnlyBelievableHoursExcludeACandidate:
    def test_a_restaurant_shut_at_the_requested_hour_is_excluded(self) -> None:
        """The Atlas Cafe case: closes at 18:00, offered for 19:30 and for 23:30."""
        assert closed_on_believable_hours(_row("a", hours=CLOSED_EVENINGS), FRIDAY_EVENING, NOW)

    def test_a_restaurant_shut_on_the_requested_weekday_is_excluded(self) -> None:
        """The other shape: not a time outside the window but a day with no window at all."""
        assert closed_on_believable_hours(_row("a", hours=SHUT_FRIDAYS), FRIDAY_EVENING, NOW)

    def test_a_restaurant_open_then_is_kept(self) -> None:
        assert not closed_on_believable_hours(_row("a", hours=OPEN_ALL_WEEK), FRIDAY_EVENING, NOW)

    def test_a_restaurant_with_no_hours_is_kept_not_dropped(self) -> None:
        """ "We do not know" is the answer this product exists to give. Dropping these would
        silently narrow the city to the restaurants we happen to have hours for and then call
        the result a constraint - and `hours_unknown` already escalates them."""
        assert not closed_on_believable_hours(_row("a", hours=None), FRIDAY_EVENING, NOW)

    def test_hours_past_the_ttl_do_not_exclude(self) -> None:
        """A forty-day-old snapshot saying "closes at 18:00" is a reason to go and check, not a
        reason to delete a restaurant from the city. `hours_stale` is that path, and C-03 and
        D-04 are built on it."""
        stale = _row("a", hours=CLOSED_EVENINGS, hours_age_days=HOURS_TTL_DAYS + 1)
        assert not closed_on_believable_hours(stale, FRIDAY_EVENING, NOW)

    def test_hours_exactly_at_the_ttl_boundary_still_exclude(self) -> None:
        """Same boundary as `hours_are_stale`, because it is the same function."""
        edge = _row("a", hours=CLOSED_EVENINGS, hours_age_days=HOURS_TTL_DAYS)
        assert closed_on_believable_hours(edge, FRIDAY_EVENING, NOW)

    def test_a_public_holiday_with_no_override_does_not_exclude(self) -> None:
        """Weekly hours do not govern 25 December. `is_open_at` returns UNKNOWN, and the
        canonical eval case turns on the product saying so rather than guessing either way."""
        row = _row("a", hours=CLOSED_EVENINGS)
        assert not closed_on_believable_hours(row, CHRISTMAS_EVENING, NOW)

    def test_a_published_holiday_closure_does_exclude(self) -> None:
        """The override is a first-party statement about that date, which is exactly the
        evidence the unknown case lacks."""
        row = _row("a", hours=_with_christmas_override(closed=True))
        assert closed_on_believable_hours(row, CHRISTMAS_EVENING, NOW)

    def test_unparseable_stored_hours_are_kept_rather_than_read_as_closed(self) -> None:
        """A parse failure is not evidence of anything. Reading it as CLOSED would delete rows
        on the strength of our own bug."""
        assert not closed_on_believable_hours(
            _row("a", hours={"weekly": "not a record"}), FRIDAY_EVENING, NOW
        )

    def test_the_staleness_rule_has_one_definition(self) -> None:
        """`_hours_gaps` and the exclusion both ask "are these too old to believe?" and a second
        copy of the comparison is how the two would come to disagree about a boundary."""
        assert hours_are_stale(_row("a", hours_age_days=HOURS_TTL_DAYS + 0.1), NOW)
        assert not hours_are_stale(_row("a", hours_age_days=HOURS_TTL_DAYS), NOW)
        assert not hours_are_stale(_row("a", hours_age_days=None), NOW)
