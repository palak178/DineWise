"""Tests for the coverage report, written from the direction that matters: hidden zeros.

A coverage report is only worth having if it is capable of looking bad. Almost every test
here asserts that something *unflattering* is still reported — a field no row carries, a
target neighborhood that kept nothing, a dietary axis with no verified statement anywhere.
The bug being prevented throughout is the quiet one: a group-by that omits the empty bucket,
or a filter that drops a zero, turning "we never collected this" into "we did not mention
this" with no way for a reader to tell the difference.

No database: every test builds detached `RestaurantRow` objects and exercises the pure
measurement functions, which is where the arithmetic that can be wrong actually lives.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.db.models import DietaryRow, RestaurantRow
from dinewise.kb.stats import (
    FILL_RATE_FIELDS,
    DietaryEvidence,
    SnapshotRef,
    counts_by_neighborhood,
    coverage_tier_by_neighborhood,
    dietary_evidence,
    field_fill_rates,
    render,
    summarize,
)
from dinewise.schemas import DietKind, EvidenceLevel
from tests.unit.agent_harness import row

SNAPSHOT_AT = dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.UTC)

#: Nullable columns on `RestaurantRow` that are deliberately not part of the coverage report,
#: with the reason. The test below pins this list, so adding a nullable column without
#: deciding whether its coverage is worth reporting fails in CI rather than becoming an
#: invisible gap.
NOT_REPORTED = {
    "max_party_size": "never populated by the build; reporting a constant 0% would imply a "
    "collection attempt that does not exist",
    "hours_fetched_at": "an index companion to `hours`, not an independent fact",
    "embedding_source": "an artifact of `embedding`, always present when it is",
    "osm_type": "identity, covered by the id itself",
    "osm_id": "identity, covered by the id itself",
}


def _dietary(kind: DietKind, level: EvidenceLevel) -> DietaryRow:
    """A detached dietary row, never added to a session. Only `kind` and `level` are counted."""
    return DietaryRow(restaurant_id="osm:node:1", kind=kind.value, level=level.value, evidence=[])


# ---------------------------------------------------------------------------
# Fill rates
# ---------------------------------------------------------------------------


class TestFieldFillRates:
    def test_a_field_no_row_carries_is_reported_as_zero_not_omitted(self) -> None:
        """The module's entire reason to exist. If the key were dropped, a reader could not
        distinguish "no restaurant publishes a reservation URL" from "we forgot to look"."""
        rates = field_fill_rates([row("osm:node:1")])
        assert rates["reservation_url"] == 0.0
        assert set(rates) == set(FILL_RATE_FIELDS)

    def test_every_reported_field_is_zero_when_there_are_no_rows(self) -> None:
        """An empty KB must still produce the full key set; a report that shrinks to `{}`
        tells a reader nothing about which fields were even considered."""
        assert field_fill_rates([]) == dict.fromkeys(FILL_RATE_FIELDS, 0.0)

    def test_a_false_value_counts_as_filled(self) -> None:
        """`accepts_large_parties=False` is a restaurant that answered "no", which is a fact
        we collected. A truthiness test would file it as missing data and understate the
        coverage of the one field that decides whether a party of eight fits."""
        rows = [row("osm:node:1", accepts_large_parties=False)]
        assert field_fill_rates(rows)["accepts_large_parties"] == 1.0

    def test_an_empty_embedding_counts_as_absent(self) -> None:
        """A zero-length vector is not a usable embedding, and semantic retrieval would skip
        the row. Counting it as coverage would claim retrievability the row does not have."""
        rows = [row("osm:node:1", embedding=[])]
        assert field_fill_rates(rows)["embedding"] == 0.0

    def test_mandatory_contact_fields_are_measured_not_asserted(self) -> None:
        """The brief's two mandatory fields are 1.0 by construction, and the report measures
        them anyway. A report that hard-codes its own invariant cannot detect its violation."""
        rates = field_fill_rates([row("osm:node:1"), row("osm:node:2")])
        assert rates["website"] == 1.0
        assert rates["phone"] == 1.0

    def test_the_rate_is_a_fraction_of_rows(self) -> None:
        rows = [row("osm:node:1", rating=4.1), row("osm:node:2"), row("osm:node:3")]
        assert field_fill_rates(rows)["rating"] == pytest.approx(0.3333, abs=1e-4)

    def test_every_nullable_column_is_either_reported_or_explicitly_excluded(self) -> None:
        """Adding a nullable column without adding it here is how a coverage gap becomes
        invisible: the field exists, nothing fills it, and no report ever mentions it."""
        nullable = {c.name for c in RestaurantRow.__table__.columns if c.nullable}
        reported = set(FILL_RATE_FIELDS)
        assert nullable - reported == set(NOT_REPORTED)
        assert reported - nullable == {"website", "phone"}


# ---------------------------------------------------------------------------
# Neighborhoods
# ---------------------------------------------------------------------------


class TestNeighborhoods:
    def test_a_target_neighborhood_with_no_rows_is_reported_at_zero(self) -> None:
        """A group-by cannot express "we aimed at the Mission and kept nothing", which is
        precisely the coverage finding a reviewer is looking for."""
        counts = counts_by_neighborhood(
            [row("osm:node:1", neighborhood="bayview")], targets=("bayview", "mission")
        )
        assert counts == {"bayview": 1, "mission": 0}

    def test_a_neighborhood_in_the_data_but_not_in_the_config_is_still_reported(self) -> None:
        """A row in a neighborhood nobody targeted is a build bug, and hiding it behind the
        config list would make the row counts stop summing to the table."""
        counts = counts_by_neighborhood(
            [row("osm:node:1", neighborhood="outer-sunset")], targets=("bayview",)
        )
        assert counts == {"bayview": 0, "outer-sunset": 1}

    def test_a_target_neighborhood_with_no_rows_is_thin(self) -> None:
        """No rows is the thinnest coverage there is, and `thin` is what triggers escalation
        to live search. Reporting it as `deep` would suppress the escalation."""
        tiers = coverage_tier_by_neighborhood([], targets=("mission",))
        assert tiers == {"mission": "thin"}

    def test_mixed_tiers_within_a_neighborhood_resolve_to_thin(self) -> None:
        """`coverage_tier` is a per-row copy of a per-neighborhood fact, so disagreement means
        a stale row. Resolving to `deep` would suppress escalation for a neighborhood we have
        evidence we cover badly; the error directions are not symmetric."""
        rows = [
            row("osm:node:1", neighborhood="bayview", coverage_tier="thin"),
            row("osm:node:2", neighborhood="bayview", coverage_tier="deep"),
        ]
        assert coverage_tier_by_neighborhood(rows) == {"bayview": "thin"}


# ---------------------------------------------------------------------------
# Dietary evidence
# ---------------------------------------------------------------------------


class TestDietaryEvidence:
    def test_every_axis_and_level_is_present_including_the_zeros(self) -> None:
        """Zero verified peanut-free statements is the most consequential number on this
        report for a diner with an allergy. An omitted key is a number nobody reads."""
        evidence = dietary_evidence([row("osm:node:1")])
        assert set(evidence.by_kind_and_level) == {k.value for k in DietKind}
        for cells in evidence.by_kind_and_level.values():
            assert set(cells) == {level.value for level in EvidenceLevel}
        assert evidence.by_kind_and_level[DietKind.PEANUT_FREE.value]["verified"] == 0

    def test_likely_and_unknown_are_counted_separately_from_verified(self) -> None:
        """A KB with forty inferred and zero verified statements is a working crawl with no
        allergen pages; one with zero of both is a crawl that never ran. Collapsing the
        levels makes those two look identical."""
        rows = [
            row(
                "osm:node:1",
                dietary=(
                    _dietary(DietKind.VEGAN, EvidenceLevel.LIKELY),
                    _dietary(DietKind.GLUTEN_FREE, EvidenceLevel.UNKNOWN),
                ),
            )
        ]
        evidence = dietary_evidence(rows)
        assert evidence.by_level == {"verified": 0, "likely": 1, "unknown": 1}

    def test_restaurants_with_verified_counts_restaurants_not_rows(self) -> None:
        """One restaurant stating three things is not three restaurants. The number is the
        ceiling on how many allergy questions the KB alone can answer, so inflating it
        overstates exactly the capability that must never be overstated."""
        rows = [
            row(
                "osm:node:1",
                dietary=(
                    _dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),
                    _dietary(DietKind.VEGAN, EvidenceLevel.VERIFIED),
                ),
            ),
            row("osm:node:2"),
        ]
        assert dietary_evidence(rows).restaurants_with_verified == 1


# ---------------------------------------------------------------------------
# The contract object
# ---------------------------------------------------------------------------


class TestSummarize:
    def test_it_returns_the_frozen_http_contract_model(self) -> None:
        """`GET /api/kb/stats`, `make kb-stats` and any eval result citing coverage have to be
        describing the same object, or "coverage" quietly means three different things."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT)
        assert stats.model_config["frozen"] is True
        assert stats.total_restaurants == 1
        assert stats.snapshot_at == SNAPSHOT_AT

    def test_verified_counts_include_axes_with_none(self) -> None:
        """Wider than the build's snapshot column on purpose: an axis with no verified
        statement anywhere in San Francisco is a published fact, not an absent key."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT)
        assert stats.dietary_verified_counts[DietKind.PEANUT_FREE.value] == 0
        assert set(stats.dietary_verified_counts) == {k.value for k in DietKind}

    def test_a_naive_snapshot_time_is_rejected(self) -> None:
        """San Francisco observes DST; a naive stamp compares wrong across the boundary and
        would silently misdate a build."""
        with pytest.raises(ValueError, match="timezone-aware"):
            summarize([], snapshot_at=dt.datetime(2026, 12, 15, 9, 0))


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class TestRender:
    def test_a_zero_fill_rate_appears_in_the_rendered_table(self) -> None:
        """The whole report is pointless if the renderer filters what the measurement kept.
        This is the end-to-end form of the module's promise."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT, targets=("bayview",))
        out = render(stats)
        assert "reservation_url" in out
        assert "0.0%" in out

    def test_it_states_the_row_count_so_a_vacuous_rate_is_recognisable(self) -> None:
        """With no rows every rate is 0.0, which is not the same claim as "0% of 121 rows".
        Printing n beside the table is what lets a reader tell them apart."""
        stats = summarize([], snapshot_at=SNAPSHOT_AT)
        assert "n = 0" in render(stats)

    def test_the_builds_drop_counts_are_printed_when_the_snapshot_carries_them(self) -> None:
        """`kb/sources/osm.py` states that `make kb-stats` publishes what the contact rule
        dropped. Those counts exist only while the build runs, so if the report omitted
        `source_notes` the only published account of the rule's cost would be missing."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT)
        notes = "3232 raw SF venues; 1071 carried both a website and a phone"
        out = render(stats, snapshot=SnapshotRef(snapshot_at=SNAPSHOT_AT, source_notes=notes))
        assert notes in out

    def test_the_snapshot_id_is_shown_when_known(self) -> None:
        """An eval result cites a snapshot by id; a report that only prints a timestamp
        cannot be matched to one."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT)
        out = render(stats, snapshot=SnapshotRef(snapshot_id=7, snapshot_at=SNAPSHOT_AT))
        assert "snapshot #7" in out

    def test_an_unstamped_build_is_labelled_as_such(self) -> None:
        """Rows dated from their own `built_at` must not be presented as a stamped snapshot,
        or a reproduction will cite a version that does not exist."""
        stats = summarize([row("osm:node:1")], snapshot_at=SNAPSHOT_AT)
        out = render(stats, snapshot=SnapshotRef(snapshot_at=SNAPSHOT_AT, from_rows=True))
        assert "no snapshot row" in out

    def test_the_evidence_table_shows_every_level_when_given_one(self) -> None:
        rows = [row("osm:node:1", dietary=(_dietary(DietKind.VEGAN, EvidenceLevel.LIKELY),))]
        out = render(summarize(rows, snapshot_at=SNAPSHOT_AT), dietary=dietary_evidence(rows))
        assert "likely" in out and "unknown" in out
        assert "verified first-party statement" in out

    def test_it_says_that_only_verified_evidence_may_answer_an_allergy(self) -> None:
        """The report is read by whoever decides whether coverage is good enough. Printing the
        counts without the rule invites reading a `likely` count as reassurance."""
        out = render(summarize([], snapshot_at=SNAPSHOT_AT), dietary=DietaryEvidence())
        assert "never can" in out


class TestTheHonestySurfaceCarriesBothEvidenceTiers:
    """`KBStats` calls itself the coverage honesty surface, so what it omits matters.

    Two additions, each answering a question the earlier shape could not:

    * **`snapshot_id`.** An eval result citing coverage has to be traceable to one version of
      the data. `snapshot_at` is a timestamp, not an identity - two builds a second apart are
      indistinguishable by it, and a reader cannot join it back to a `kb_snapshots` row.
    * **`dietary_counts_by_level`.** "Zero verified" and "zero verified but forty inferred"
      describe very different knowledge bases, and only the second suggests the crawl is
      working at all. A reader seeing only the verified counts cannot tell a thin evidence
      layer from a broken pipeline - and those call for opposite responses.
    """

    def test_the_snapshot_id_reaches_the_contract(self) -> None:
        stats = summarize([row()], snapshot_at=SNAPSHOT_AT, snapshot_id=5)
        assert stats.snapshot_id == 5

    def test_an_unstamped_build_reports_no_snapshot_id_rather_than_a_fake_one(self) -> None:
        """Rows can exist without a `kb_snapshots` row. Inventing an id would make an
        unreproducible measurement look reproducible."""
        assert summarize([row()], snapshot_at=SNAPSHOT_AT).snapshot_id is None

    def test_counts_by_level_separate_verified_from_inferred(self) -> None:
        rows = [
            row("osm:node:1", dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),)),
            row("osm:node:2", dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.LIKELY),)),
            row("osm:node:3", dietary=(_dietary(DietKind.HALAL, EvidenceLevel.LIKELY),)),
        ]
        stats = summarize(rows, snapshot_at=SNAPSHOT_AT)
        assert stats.dietary_verified_counts["gluten_free"] == 1
        assert stats.dietary_counts_by_level["verified"] == 1
        assert stats.dietary_counts_by_level["likely"] == 2

    def test_a_knowledge_base_with_inferred_but_no_verified_evidence_is_distinguishable(
        self,
    ) -> None:
        """The case the old shape could not express, and the one that matters most to someone
        with an allergy: plenty of inferred signal, nothing that may actually answer them."""
        rows = [row("osm:node:1", dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.LIKELY),))]
        stats = summarize(rows, snapshot_at=SNAPSHOT_AT)
        assert stats.dietary_verified_counts["gluten_free"] == 0
        assert stats.dietary_counts_by_level["likely"] == 1

    def test_the_two_views_are_consistent_with_each_other(self) -> None:
        """Computed from one pass over the rows, so they cannot disagree. Two independent
        counts of the same thing eventually do."""
        rows = [
            row(
                "osm:node:1",
                dietary=(
                    _dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),
                    _dietary(DietKind.HALAL, EvidenceLevel.VERIFIED),
                ),
            ),
            row("osm:node:2", dietary=(_dietary(DietKind.VEGAN, EvidenceLevel.LIKELY),)),
        ]
        stats = summarize(rows, snapshot_at=SNAPSHOT_AT)
        assert sum(stats.dietary_verified_counts.values()) == 2
        assert stats.dietary_counts_by_level["verified"] == 2
