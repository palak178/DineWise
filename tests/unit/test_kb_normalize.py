"""Selection and translation.

The assertions worth having here are about what the step must *not* do: invent a field, bias
the selection toward whatever order Overpass returned, or declare a coverage tier that
disagrees with the rows actually in the snapshot.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.kb.normalize import (
    NormalizeReport,
    normalize_records,
    rank_key,
    select_by_neighborhood,
)
from dinewise.kb.sources.osm import CuisineNormalization, OsmRecord
from dinewise.neighborhoods import Centroid, Neighborhood, NeighborhoodConfig
from dinewise.schemas import Confidence, CoverageTier, Provenanced, SourceKind

NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)


def _prov(value: str) -> Provenanced[str]:
    return Provenanced[str](
        value=value,
        source=SourceKind.OSM,
        source_url="https://www.openstreetmap.org/node/1",
        fetched_at=NOW,
        confidence=Confidence.MEDIUM,
    )


def _record(
    kb_id: str,
    neighborhood: str,
    *,
    hours: str | None = None,
    cuisines: tuple[str, ...] = (),
    address: str | None = None,
    style: tuple[str, ...] = (),
    diet: dict[str, str] | None = None,
) -> OsmRecord:
    return OsmRecord(
        kb_id=kb_id,
        osm_type="node",
        osm_id=int(kb_id.rsplit(":", 1)[1]),
        amenity="restaurant",
        name=f"Venue {kb_id}",
        lat=37.75,
        lon=-122.42,
        neighborhood=neighborhood,
        address=address,
        website=_prov("https://example.invalid"),
        phone=_prov("+15555550100"),
        cuisines=CuisineNormalization(canonical=cuisines, verbatim=cuisines),
        style_tags=style,
        raw_opening_hours=hours,
        diet_tags=diet or {},
        fetched_at=NOW,
    )


def _config(*, caps: dict[str, int | None], threshold: int = 12) -> NeighborhoodConfig:
    return NeighborhoodConfig(
        neighborhoods=tuple(
            Neighborhood(
                name=slug.title(),
                slug=slug,
                centroid=Centroid(lat=37.75, lon=-122.42),
                radius_m=1200,
                target_cap=cap,
            )
            for slug, cap in caps.items()
        ),
        thin_tier_threshold=threshold,
    )


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


class TestSelection:
    def test_caps_are_applied_per_neighborhood(self) -> None:
        records = [_record(f"osm:node:{i}", "mission") for i in range(50)]
        selected, available, chosen = select_by_neighborhood(records, _config(caps={"mission": 40}))
        assert len(selected) == 40
        assert available == {"mission": 50}
        assert chosen == {"mission": 40}

    def test_a_neighborhood_below_its_cap_keeps_everything(self) -> None:
        """Bayview is the real case: 8 venues available against a cap of 6, and in an earlier
        run fewer than the cap. Under-filling must not be treated as an error."""
        records = [_record(f"osm:node:{i}", "bayview") for i in range(4)]
        selected, _, chosen = select_by_neighborhood(records, _config(caps={"bayview": 6}))
        assert len(selected) == 4
        assert chosen == {"bayview": 4}

    def test_a_null_cap_means_take_everything(self) -> None:
        """`target_cap: None` is "we are not shaping this neighborhood" and must not be read
        as a cap of zero, which is what `ranked[:None]`-style slicing would have produced if
        the None case had not been handled explicitly."""
        records = [_record(f"osm:node:{i}", "mission") for i in range(7)]
        selected, _, chosen = select_by_neighborhood(records, _config(caps={"mission": None}))
        assert len(selected) == 7
        assert chosen == {"mission": 7}

    def test_records_in_an_unconfigured_neighborhood_are_dropped(self) -> None:
        """Including them would put rows in the KB that no neighborhood filter can reach -
        invisible to retrieval but present in the counts, which is the worst combination."""
        records = [_record("osm:node:1", "mission"), _record("osm:node:2", "soma")]
        selected, _, chosen = select_by_neighborhood(records, _config(caps={"mission": 10}))
        assert [r.kb_id for r in selected] == ["osm:node:1"]
        assert "soma" not in chosen

    def test_selection_is_deterministic_across_input_order(self) -> None:
        """The KB snapshot is an eval input. If selection depended on the order Overpass
        happened to return, rebuilding the KB would silently change which cases pass."""
        records = [
            _record("osm:node:3", "mission", hours="Mo-Fr 09:00-17:00"),
            _record("osm:node:1", "mission", cuisines=("thai",)),
            _record("osm:node:2", "mission", address="1 Example St"),
            _record("osm:node:4", "mission"),
        ]
        cfg = _config(caps={"mission": 2})
        first, _, _ = select_by_neighborhood(records, cfg)
        second, _, _ = select_by_neighborhood(list(reversed(records)), cfg)
        assert [r.kb_id for r in first] == [r.kb_id for r in second]

    def test_richer_records_are_preferred(self) -> None:
        """Tag richness is a proxy for "a reviewer can verify this row", which is what the
        brief asks of the data - not a claim about the food."""
        sparse = _record("osm:node:1", "mission")
        rich = _record(
            "osm:node:2",
            "mission",
            hours="Mo-Fr 09:00-17:00",
            cuisines=("thai",),
            address="1 Example St",
        )
        selected, _, _ = select_by_neighborhood([sparse, rich], _config(caps={"mission": 1}))
        assert [r.kb_id for r in selected] == ["osm:node:2"]

    def test_rank_key_orders_richest_first(self) -> None:
        sparse = rank_key(_record("osm:node:1", "mission"))
        rich = rank_key(_record("osm:node:2", "mission", hours="Mo-Fr 09:00-17:00"))
        assert rich < sparse


# ---------------------------------------------------------------------------
# Coverage tier
# ---------------------------------------------------------------------------


class TestCoverageTier:
    def test_a_neighborhood_under_the_threshold_is_thin(self) -> None:
        records = [_record(f"osm:node:{i}", "bayview") for i in range(6)]
        _, report = normalize_records(records, _config(caps={"bayview": 10}, threshold=12))
        assert report.coverage_tier_by_neighborhood["bayview"] is CoverageTier.THIN

    def test_a_neighborhood_at_the_threshold_is_deep(self) -> None:
        records = [_record(f"osm:node:{i}", "mission") for i in range(12)]
        _, report = normalize_records(records, _config(caps={"mission": 40}, threshold=12))
        assert report.coverage_tier_by_neighborhood["mission"] is CoverageTier.DEEP

    def test_tier_is_computed_from_selection_not_availability(self) -> None:
        """The tier must describe the rows in the snapshot. If it were computed from what was
        *available* before capping, a neighborhood capped down to 6 would still claim deep
        coverage, and every escalation decision for it would be wrong.
        """
        records = [_record(f"osm:node:{i}", "bayview") for i in range(40)]
        _, report = normalize_records(records, _config(caps={"bayview": 6}, threshold=12))
        assert report.available_by_neighborhood["bayview"] == 40
        assert report.selected_by_neighborhood["bayview"] == 6
        assert report.coverage_tier_by_neighborhood["bayview"] is CoverageTier.THIN

    def test_every_row_carries_its_neighborhoods_tier(self) -> None:
        records = [_record(f"osm:node:{i}", "bayview") for i in range(3)] + [
            _record(f"osm:node:{100 + i}", "mission") for i in range(20)
        ]
        restaurants, _ = normalize_records(
            records, _config(caps={"bayview": 10, "mission": 40}, threshold=12)
        )
        tiers = {r.neighborhood: r.coverage_tier for r in restaurants}
        assert tiers == {"bayview": CoverageTier.THIN, "mission": CoverageTier.DEEP}


# ---------------------------------------------------------------------------
# Translation: nothing invented
# ---------------------------------------------------------------------------


class TestNothingIsInvented:
    @pytest.mark.parametrize(
        "field",
        ["price_band", "menu_text", "accepts_large_parties", "reservation_url", "rating"],
    )
    def test_fields_osm_does_not_state_are_left_absent(self, field: str) -> None:
        """The single most important assertion in this module. OSM says nothing about price,
        capacity or ratings, so a value here could only have been guessed - and the brief is
        explicitly checking for exactly that. `enrich.py` may fill these from a first-party
        page; this step may not.
        """
        restaurants, _ = normalize_records(
            [_record("osm:node:1", "mission")], _config(caps={"mission": 10})
        )
        assert getattr(restaurants[0], field) is None

    def test_dietary_support_is_not_derived_from_diet_tags(self) -> None:
        """OSM `diet:*` tags are unsourced community edits. They may become `likely`-tier
        hints for a *preference* downstream, but they are never first-party evidence, and an
        allergy can never be satisfied by one."""
        record = _record("osm:node:1", "mission", diet={"diet:gluten_free": "yes"})
        restaurants, _ = normalize_records([record], _config(caps={"mission": 10}))
        assert restaurants[0].dietary == ()

    def test_contact_provenance_survives_translation(self) -> None:
        restaurants, _ = normalize_records(
            [_record("osm:node:1", "mission")], _config(caps={"mission": 10})
        )
        row = restaurants[0]
        assert row.website.source is SourceKind.OSM
        assert row.website.source_url.startswith("https://www.openstreetmap.org/")
        assert row.phone.fetched_at == NOW


# ---------------------------------------------------------------------------
# Hours
# ---------------------------------------------------------------------------


class TestHours:
    def test_a_clean_expression_is_stored_with_medium_confidence(self) -> None:
        restaurants, report = normalize_records(
            [_record("osm:node:1", "mission", hours="Mo-Fr 09:00-17:00")],
            _config(caps={"mission": 10}),
        )
        hours = restaurants[0].hours
        assert hours is not None
        assert hours.confidence is Confidence.MEDIUM
        assert report.hours_parsed == 1

    def test_a_partial_parse_is_stored_but_downgraded(self) -> None:
        """`Dec 25 off` is not understood, so the expression is partial. It is kept - the
        weekly part is still useful - but at LOW confidence and non-authoritative, so nothing
        downstream can answer OPEN from it. Storing it as if complete is how a system ends up
        confidently claiming a restaurant is open on Christmas Day.
        """
        restaurants, report = normalize_records(
            [_record("osm:node:1", "mission", hours="Mo-Fr 09:00-17:00; Dec 25 off")],
            _config(caps={"mission": 10}),
        )
        hours = restaurants[0].hours
        assert hours is not None
        assert hours.confidence is Confidence.LOW
        assert report.hours_partial == 1

    def test_an_unparsed_expression_is_dropped_rather_than_stored_raw(self) -> None:
        """Keeping a string nothing understood would invite a later reader to treat its mere
        presence as evidence that hours are known."""
        restaurants, report = normalize_records(
            [_record("osm:node:1", "mission", hours="sunrise-sunset")],
            _config(caps={"mission": 10}),
        )
        assert restaurants[0].hours is None
        assert report.hours_unparsed == 1

    def test_no_hours_tag_is_absent_not_closed(self) -> None:
        restaurants, report = normalize_records(
            [_record("osm:node:1", "mission")], _config(caps={"mission": 10})
        )
        assert restaurants[0].hours is None
        assert report.hours_absent == 1

    def test_the_snippet_is_the_raw_expression(self) -> None:
        """A reviewer checking a row wants OSM's own words, not our interpretation."""
        restaurants, _ = normalize_records(
            [_record("osm:node:1", "mission", hours="Mo-Fr 09:00-17:00")],
            _config(caps={"mission": 10}),
        )
        hours = restaurants[0].hours
        assert hours is not None
        assert hours.snippet == "Mo-Fr 09:00-17:00"


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def test_report_totals_add_up() -> None:
    records = [_record(f"osm:node:{i}", "mission") for i in range(30)] + [
        _record(f"osm:node:{200 + i}", "bayview") for i in range(5)
    ]
    restaurants, report = normalize_records(records, _config(caps={"mission": 40, "bayview": 6}))
    assert report.total_selected == len(restaurants)
    assert report.total_available == 35
    counted = (
        report.hours_parsed + report.hours_partial + report.hours_unparsed + report.hours_absent
    )
    assert counted == report.total_selected, "every selected row must be counted exactly once"


def test_report_is_constructible_at_runtime() -> None:
    """Guards the runtime `Mapping` import. Pydantic resolves field annotations at class
    construction, so a name imported only under TYPE_CHECKING raises "not fully defined" at
    first instantiation - after lint and mypy have both passed. This project has hit that
    three times; this is the cheap assertion that catches it here.
    """
    assert NormalizeReport().total_selected == 0


def test_built_at_must_be_timezone_aware() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        normalize_records(
            [_record("osm:node:1", "mission")],
            _config(caps={"mission": 10}),
            built_at=dt.datetime(2026, 12, 15, 12, 0),
        )
