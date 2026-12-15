"""OSM ingest invariants (WS-1).

These tests pin the properties the rest of the KB depends on, using the real tag shapes
captured by the coverage spike in `data/raw/osm_spike_sample.json` (50 live SF elements) and
the real `config/neighborhoods.yaml`. No network: the Overpass tests go through `respx`, and
every other test reads the committed sample.

The load-bearing one is the drop rule. A venue without both a usable website and a
parseable phone must leave the pipeline and be *counted*, because the alternative — a
plausible-looking placeholder — is the failure the brief's mandatory contact fields exist to
catch.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import pathlib
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError

from dinewise.kb.sources import osm
from dinewise.kb.sources.osm import (
    OVERPASS_MIRRORS,
    SF_BBOX,
    STYLE_DERIVATION_TARGETS,
    BBox,
    DropReason,
    IngestReport,
    Neighborhood,
    OsmIngestConfig,
    OsmRecord,
    OverpassError,
    assign_neighborhood,
    build_osm_records,
    build_overpass_query,
    derive_style_tags,
    extract_contact,
    fetch_osm_venues,
    load_ingest_config,
    normalize_cuisines,
    normalize_phone,
    normalize_website,
)

# Centroid is imported from its owning module rather than through the adapter's re-export:
# `dinewise.neighborhoods` is the single definition of neighborhood boundaries, shared by
# ingest, the KB build and retrieval.
from dinewise.neighborhoods import Centroid
from dinewise.schemas import Restaurant, SourceKind

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SAMPLE_PATH = REPO_ROOT / "data" / "raw" / "osm_spike_sample.json"
CONFIG_PATH = REPO_ROOT / "config" / "neighborhoods.yaml"

FETCHED_AT = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)

# Real SF coordinates from the sample, used where a test needs a point that genuinely sits
# in a target neighborhood.
LITTLE_STAR_PIZZA = (37.7664478, -122.4222039)  # 400 Valencia Street, Mission


@pytest.fixture(scope="module")
def config() -> OsmIngestConfig:
    return load_ingest_config(CONFIG_PATH)


@pytest.fixture(scope="module")
def sample_elements() -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    assert elements, "the committed OSM sample must not be empty"
    return elements


@pytest.fixture
def mission_element(sample_elements: list[dict[str, Any]]) -> dict[str, Any]:
    """A real element that survives every check, so mutating one field isolates that check."""
    element = next(e for e in sample_elements if e["id"] == 319020714)  # Little Star Pizza
    return copy.deepcopy(element)


def _records_by_id(records: list[OsmRecord]) -> dict[str, OsmRecord]:
    return {r.kb_id: r for r in records}


# ---------------------------------------------------------------------------
# Phone normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+1-415-921-2867", "+14159212867"),  # real: Mel's Drive-in
        ("+1 415 6545089", "+14156545089"),  # real: Mezze and Mooore
        ("+1 415-986-0069", "+14159860069"),  # real: John's Grill
        ("+1 415 551 7827", "+14155517827"),  # real: Little Star Pizza
        ("+14159158876", "+14159158876"),  # real: already E.164
        ("(415) 551-7827", "+14155517827"),
        ("415-551-7827", "+14155517827"),
        ("1-415-551-7827", "+14155517827"),
        ("  +1 (415) 551.7827  ", "+14155517827"),
        ("+1-415-551-7827;+1-415-551-7828", "+14155517827"),  # ';' separated: primary line
    ],
)
def test_real_phone_formats_normalize_to_e164(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "+1",  # the placeholder schemas/restaurant.py explicitly rejects
        "555",
        "415-551",  # partial: must never be padded into something dialable
        "",
        "   ",
        "call us",
        "+1-415-FLOWERS",  # vanity letters cannot be resolved without guessing
        "+1 415 551 7827 ext 4",
        "+44 20 7123 4567",  # non-US country code
        "045-551-7827",  # NANP area codes never start with 0
        "415-051-7827",  # NANP exchanges never start with 0
        "+1 415 551 78270",  # too many digits
        None,
    ],
)
def test_unparseable_phone_returns_none_rather_than_a_guess(raw: str | None) -> None:
    assert normalize_phone(raw) is None


def test_every_phone_tag_in_the_real_sample_normalizes(
    sample_elements: list[dict[str, Any]],
) -> None:
    """A regression guard on real data: if a live format stops normalising, that is a silent
    coverage loss, because the venue is then dropped."""
    raws = [p for e in sample_elements if (p := extract_contact(e.get("tags", {}))[1])]
    assert raws, "the sample must contain phone tags"
    unparsed = [r for r in raws if normalize_phone(r) is None]
    assert unparsed == []


def test_normalized_phone_is_always_bare_e164(sample_elements: list[dict[str, Any]]) -> None:
    pattern = re.compile(r"^\+1[2-9]\d{2}[2-9]\d{6}$")
    for element in sample_elements:
        raw = extract_contact(element.get("tags", {}))[1]
        normalized = normalize_phone(raw)
        if normalized is not None:
            assert pattern.match(normalized)


# ---------------------------------------------------------------------------
# Contact extraction and website usability
# ---------------------------------------------------------------------------


def test_contact_is_read_from_the_alias_tags_osm_actually_uses() -> None:
    assert extract_contact({"contact:website": "https://a.example", "contact:phone": "+1"}) == (
        "https://a.example",
        "+1",
    )
    assert extract_contact({"url": "https://b.example", "contact:mobile": "+1 415 551 7827"}) == (
        "https://b.example",
        "+1 415 551 7827",
    )


def test_contact_prefers_the_primary_tag_over_its_aliases() -> None:
    tags = {
        "website": "https://primary.example",
        "contact:website": "https://alias.example",
        "phone": "+1 415 551 7827",
        "contact:phone": "+1 415 551 7828",
    }
    assert extract_contact(tags) == ("https://primary.example", "+1 415 551 7827")


def test_missing_contact_tags_yield_none_not_empty_strings() -> None:
    assert extract_contact({"amenity": "cafe", "name": "Blue Bottle"}) == (None, None)
    assert extract_contact({"website": "   ", "phone": ""}) == (None, None)


@pytest.mark.parametrize(
    "raw",
    ["www.example.com", "example.com", "mailto:hi@example.com", "unknown", "", "http://"],
)
def test_website_without_a_resolvable_scheme_is_rejected(raw: str) -> None:
    """Prefixing `https://` onto a bare host would be a guess about the host, and a
    reviewer clicking a dead link is the failure mode the mandatory fields exist to stop."""
    assert normalize_website(raw) is None


def test_real_website_values_survive_normalization() -> None:
    assert normalize_website("http://www.littlestarpizza.com") == "http://www.littlestarpizza.com"
    assert normalize_website("https://www.johnsgrill.com/") == "https://www.johnsgrill.com/"


# ---------------------------------------------------------------------------
# Cuisine normalisation
# ---------------------------------------------------------------------------


def test_semicolon_cuisine_is_split_and_aliased(config: OsmIngestConfig) -> None:
    result = normalize_cuisines("steak;seafood", config.cuisine_aliases)
    assert result.canonical == ("steakhouse", "seafood")
    assert result.verbatim == ()


def test_unmapped_cuisine_is_kept_verbatim_but_marked_as_unmapped(
    config: OsmIngestConfig,
) -> None:
    result = normalize_cuisines("italian;pizza;pinsa", config.cuisine_aliases)
    assert result.canonical == ("italian",)  # `pizza` maps to italian and is deduped
    assert result.verbatim == ("pinsa",)
    assert result.values == ("italian", "pinsa")


def test_free_text_cuisine_never_reaches_the_filterable_set(config: OsmIngestConfig) -> None:
    result = normalize_cuisines("new_american;regional", config.cuisine_aliases)
    assert result.canonical == ()
    assert set(result.verbatim) == {"new_american", "regional"}


def test_cuisine_values_are_case_and_whitespace_insensitive(config: OsmIngestConfig) -> None:
    result = normalize_cuisines(" Coffee_Shop ; BEER ", config.cuisine_aliases)
    assert result.canonical == ("cafe",)
    assert result.verbatim == ("beer",)


@pytest.mark.parametrize("raw", [None, "", "   ", ";;"])
def test_absent_cuisine_yields_no_values(raw: str | None, config: OsmIngestConfig) -> None:
    result = normalize_cuisines(raw, config.cuisine_aliases)
    assert result.values == ()


def test_a_value_mapped_elsewhere_in_the_tag_is_not_also_kept_verbatim(
    config: OsmIngestConfig,
) -> None:
    result = normalize_cuisines("pizza;italian", config.cuisine_aliases)
    assert result.canonical == ("italian",)
    assert result.verbatim == ()


# ---------------------------------------------------------------------------
# Neighborhood assignment
# ---------------------------------------------------------------------------


def test_a_mission_point_is_assigned_to_the_mission(config: OsmIngestConfig) -> None:
    lat, lon = LITTLE_STAR_PIZZA
    assert assign_neighborhood(lat, lon, config.neighborhoods) == "mission"


def test_a_bayview_point_is_assigned_to_bayview(config: OsmIngestConfig) -> None:
    # Bayview-Hunters Point centroid from the config; the thin neighborhood must still match.
    assert assign_neighborhood(37.7299, -122.3927, config.neighborhoods) == "bayview"


@pytest.mark.parametrize(
    ("lat", "lon"),
    [
        (37.8199, -122.4783),  # Golden Gate Bridge
        (37.7600, -122.5050),  # Ocean Beach, inside the bbox but outside every radius
        (37.7050, -122.4500),  # far south, near Daly City
    ],
)
def test_a_point_outside_every_radius_returns_none(
    lat: float, lon: float, config: OsmIngestConfig
) -> None:
    """Dropped, never reassigned: a mislabelled neighborhood breaks the primary hard
    filter, which is worse than a missing row."""
    assert assign_neighborhood(lat, lon, config.neighborhoods) is None


def test_a_point_between_two_centroids_goes_to_the_nearer_one() -> None:
    """The real config's radii do not overlap, so the ordering property is pinned with two
    deliberately overlapping neighborhoods."""
    west = Neighborhood(
        name="West", slug="west", centroid=Centroid(lat=37.76, lon=-122.42), radius_m=1200
    )
    east = Neighborhood(
        name="East", slug="east", centroid=Centroid(lat=37.76, lon=-122.41), radius_m=1200
    )
    between = (37.76, -122.4145)  # inside both radii, nearer to East
    assert assign_neighborhood(*between, [west, east]) == "east"
    assert assign_neighborhood(*between, [east, west]) == "east"  # order-independent
    assert assign_neighborhood(37.76, -122.4155, [west, east]) == "west"


def test_radius_gating_beats_proximity_ordering(config: OsmIngestConfig) -> None:
    """Midway between the Mission and Hayes Valley centroids: within the Mission's 1100m but
    outside Hayes Valley's 700m, so the larger-radius neighborhood wins even though the point
    is equidistant."""
    assert assign_neighborhood(37.7682, -122.41945, config.neighborhoods) == "mission"


# ---------------------------------------------------------------------------
# Style tags
# ---------------------------------------------------------------------------


def test_every_derivable_style_is_in_the_config_vocabulary(config: OsmIngestConfig) -> None:
    """A style this module can emit but retrieval cannot match would be dead data."""
    assert set(config.style_vocabulary) >= STYLE_DERIVATION_TARGETS


def test_real_cafe_tags_derive_counter_service_and_outdoor_seating(
    config: OsmIngestConfig,
) -> None:
    tags = {  # shape taken from "Brickhouse Cafe and Bar" in the sample
        "amenity": "cafe",
        "indoor_seating": "yes",
        "outdoor_seating": "yes",
        "wheelchair": "limited",
    }
    derived = derive_style_tags(tags, config.style_vocabulary)
    assert set(derived) == {"casual", "counter_service", "outdoor_seating"}


def test_takeaway_only_implies_counter_service_but_plain_takeaway_does_not(
    config: OsmIngestConfig,
) -> None:
    assert "counter_service" in derive_style_tags(
        {"amenity": "restaurant", "takeaway": "only"}, config.style_vocabulary
    )
    assert (
        derive_style_tags({"amenity": "restaurant", "takeaway": "yes"}, config.style_vocabulary)
        == ()
    )


def test_only_vocabulary_members_are_emitted(config: OsmIngestConfig) -> None:
    tags = {"amenity": "fast_food", "outdoor_seating": "yes", "bar": "yes"}
    assert set(derive_style_tags(tags, config.style_vocabulary)) <= set(config.style_vocabulary)
    # A narrowed vocabulary filters the rest out rather than smuggling them through.
    assert derive_style_tags(tags, ("outdoor_seating",)) == ("outdoor_seating",)


def test_late_night_is_never_derived_because_hours_are_not_parsed(
    config: OsmIngestConfig,
) -> None:
    tags = {"amenity": "restaurant", "opening_hours": "Su-Th 06:30-00:00; Fr-Sa 06:30-03:00"}
    assert "late_night" not in derive_style_tags(tags, config.style_vocabulary)
    assert "late_night" not in STYLE_DERIVATION_TARGETS


def test_negative_tag_values_do_not_derive_a_style(config: OsmIngestConfig) -> None:
    assert (
        derive_style_tags(
            {"amenity": "restaurant", "outdoor_seating": "no", "bar": "no"}, config.style_vocabulary
        )
        == ()
    )


# ---------------------------------------------------------------------------
# build_osm_records: the drop rule and the report
# ---------------------------------------------------------------------------


def test_every_kept_record_carries_a_real_website_and_phone(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    records, _ = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    assert records, "the real sample must yield at least one qualifying venue"
    for record in records:
        assert record.website.value.startswith(("http://", "https://"))
        assert re.match(r"^\+1\d{10}$", record.phone.value)


def test_a_venue_missing_a_website_is_dropped_and_counted(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    # "Blue Bottle" (node 293573361) is real and carries neither website nor phone.
    records, report = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    assert "osm:node:293573361" not in _records_by_id(records)
    assert report.dropped_by_reason[DropReason.NO_WEBSITE_TAG] > 0

    expected = sum(
        1
        for e in sample_elements
        if e.get("tags", {}).get("amenity") in osm.FOOD_AMENITIES
        and extract_contact(e.get("tags", {}))[0] is None
    )
    assert report.dropped_by_reason[DropReason.NO_WEBSITE_TAG] == expected


def test_a_venue_missing_a_phone_is_dropped_even_with_a_website(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    del mission_element["tags"]["phone"]
    records, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert records == []
    assert report.dropped_by_reason == {DropReason.NO_PHONE_TAG: 1}


def test_an_unparseable_phone_is_dropped_and_counted_separately_from_a_missing_one(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    mission_element["tags"]["phone"] = "555"
    records, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert records == []
    assert report.dropped_by_reason == {DropReason.PHONE_UNPARSEABLE: 1}


def test_a_website_that_is_not_a_url_is_dropped_rather_than_repaired(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    mission_element["tags"]["website"] = "www.littlestarpizza.com"
    records, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert records == []
    assert report.dropped_by_reason == {DropReason.WEBSITE_NOT_A_URL: 1}


def test_report_reason_counts_sum_to_the_number_dropped(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    records, report = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    assert report.total_elements == len(sample_elements)
    assert report.kept == len(records)
    assert sum(report.dropped_by_reason.values()) == report.dropped
    assert report.kept + report.dropped == report.total_elements
    assert sum(report.kept_by_neighborhood.values()) == report.kept


def test_a_report_whose_counts_do_not_add_up_cannot_be_constructed() -> None:
    with pytest.raises(ValidationError):
        IngestReport(
            total_elements=10,
            kept=2,
            dropped=8,
            dropped_by_reason={DropReason.NO_PHONE_TAG: 3},
            kept_by_neighborhood={"mission": 2},
            fetched_at=FETCHED_AT,
        )
    with pytest.raises(ValidationError):
        IngestReport(
            total_elements=10,
            kept=2,
            dropped=7,
            dropped_by_reason={DropReason.NO_PHONE_TAG: 7},
            kept_by_neighborhood={"mission": 2},
            fetched_at=FETCHED_AT,
        )


def test_venues_outside_the_target_neighborhoods_are_dropped(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    records, report = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    slugs = {n.slug for n in config.neighborhoods}
    assert {r.neighborhood for r in records} <= slugs
    assert report.dropped_by_reason[DropReason.OUTSIDE_TARGET_NEIGHBORHOODS] > 0


def test_non_food_amenities_are_dropped(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    mission_element["tags"]["amenity"] = "bar"
    _, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert report.dropped_by_reason == {DropReason.NOT_FOOD_AMENITY: 1}


def test_an_unnamed_venue_is_dropped(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    mission_element["tags"]["name"] = "  "
    _, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert report.dropped_by_reason == {DropReason.MISSING_NAME: 1}


def test_a_repeated_element_produces_one_record_and_one_duplicate_drop(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    records, report = build_osm_records(
        [mission_element, copy.deepcopy(mission_element)], config, fetched_at=FETCHED_AT
    )
    assert len(records) == 1
    assert report.dropped_by_reason == {DropReason.DUPLICATE_OSM_ID: 1}


def test_a_way_is_kept_using_its_center_coordinates(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    """`out tags center` is what makes ways usable; without handling `center` every way
    would be dropped for missing coordinates."""
    way = {
        "type": "way",
        "id": mission_element["id"],
        "center": {"lat": mission_element["lat"], "lon": mission_element["lon"]},
        "tags": mission_element["tags"],
    }
    records, _ = build_osm_records([way], config, fetched_at=FETCHED_AT)
    assert [r.kb_id for r in records] == [f"osm:way:{mission_element['id']}"]
    assert records[0].lat == mission_element["lat"]


def test_an_element_without_coordinates_is_dropped(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    del mission_element["lat"]
    _, report = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert report.dropped_by_reason == {DropReason.MISSING_COORDS: 1}


# ---------------------------------------------------------------------------
# build_osm_records: record content
# ---------------------------------------------------------------------------


def test_opening_hours_is_passed_through_untouched(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    """Hours feed a hard constraint and are parsed elsewhere; any transformation here would
    silently weaken that constraint."""
    records, _ = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    by_id = _records_by_id(records)
    for element in sample_elements:
        kb_id = f"osm:{element['type']}:{element['id']}"
        if kb_id in by_id:
            assert by_id[kb_id].raw_opening_hours == element.get("tags", {}).get("opening_hours")
    assert any(r.raw_opening_hours for r in records), "sample must exercise the hours passthrough"


def test_every_contact_value_carries_osm_provenance_and_a_tz_aware_timestamp(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    records, _ = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    for record in records:
        for value in (record.website, record.phone):
            assert value.source is SourceKind.OSM
            assert value.fetched_at == FETCHED_AT
            assert value.fetched_at.tzinfo is not None
            assert value.redistributable  # ODbL, attributable
            assert value.source_url == record.osm_url


def test_a_naive_fetched_at_is_rejected(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        build_osm_records(
            [mission_element],
            config,
            fetched_at=dt.datetime(2026, 12, 15, 12, 0),
        )


def test_address_is_composed_only_from_the_elements_own_tags(
    mission_element: dict[str, Any], config: OsmIngestConfig
) -> None:
    records, _ = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert records[0].address == "400 Valencia Street, San Francisco"

    del mission_element["tags"]["addr:street"]
    records, _ = build_osm_records([mission_element], config, fetched_at=FETCHED_AT)
    assert records[0].address is None


def test_diet_tags_are_passed_through_raw_for_the_evidence_ladder(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    """OSM `diet:*` tags are unsourced; they are carried verbatim so downstream can admit
    them as `likely`-tier hints and nothing stronger."""
    element = copy.deepcopy(next(e for e in sample_elements if e["id"] == 319020714))
    element["tags"]["diet:vegetarian"] = "yes"
    records, _ = build_osm_records([element], config, fetched_at=FETCHED_AT)
    assert dict(records[0].diet_tags) == {"diet:vegetarian": "yes"}


def test_a_record_cannot_be_built_with_a_placeholder_contact_value() -> None:
    from dinewise.schemas import Provenanced

    def record(**overrides: Any) -> OsmRecord:
        base: dict[str, Any] = {
            "kb_id": "osm:node:1",
            "osm_type": "node",
            "osm_id": 1,
            "amenity": "restaurant",
            "name": "Example",
            "lat": 37.76,
            "lon": -122.42,
            "neighborhood": "mission",
            "website": Provenanced[str](
                value="https://example.com", source=SourceKind.OSM, fetched_at=FETCHED_AT
            ),
            "phone": Provenanced[str](
                value="+14155517827", source=SourceKind.OSM, fetched_at=FETCHED_AT
            ),
            "fetched_at": FETCHED_AT,
        }
        return OsmRecord(**(base | overrides))

    assert record().phone.value == "+14155517827"
    for bad in ("", "  ", "+1", "unknown"):
        with pytest.raises(ValidationError):
            record(phone=Provenanced[str](value=bad, source=SourceKind.OSM, fetched_at=FETCHED_AT))


def test_a_record_supplies_the_mandatory_restaurant_fields(
    sample_elements: list[dict[str, Any]], config: OsmIngestConfig
) -> None:
    """The intermediate record must actually satisfy the KB entity, otherwise the drop rule
    is enforced in the wrong place."""
    records, _ = build_osm_records(sample_elements, config, fetched_at=FETCHED_AT)
    record = records[0]
    restaurant = Restaurant(
        id=record.kb_id,
        name=record.name,
        address=record.address,
        lat=record.lat,
        lon=record.lon,
        neighborhood=record.neighborhood,
        website=record.website,
        phone=record.phone,
        cuisines=record.cuisines.values,
        style_tags=record.style_tags,
        osm_type=record.osm_type,
        osm_id=record.osm_id,
        built_at=FETCHED_AT,
    )
    assert restaurant.website.value == record.website.value
    assert restaurant.hours is None  # hours are the integration owner's step, not this one


# ---------------------------------------------------------------------------
# Overpass fetch (respx; no network)
# ---------------------------------------------------------------------------


def _no_sleep() -> Callable[[float], None]:
    """A sleeper that records nothing and waits for nothing.

    Passed explicitly rather than patched: the retry backoff is real `time.sleep`, and a
    suite that genuinely waits 35 seconds per failing-mirror test is a suite people stop
    running. This is how it was found - adding the backoff hung the test run.
    """
    return lambda _s: None


def _overpass_payload(elements: list[dict[str, Any]]) -> dict[str, Any]:
    # The `osm3s` block is part of every real Overpass response and is reproduced here on
    # purpose: without it, the regression test asserting a success payload is not mistaken
    # for an error page would pass vacuously, since that bug was triggered by this very key.
    return {
        "version": 0.6,
        "generator": "Overpass API 0.7.62.11 87bfad18",
        "osm3s": {
            "timestamp_osm_base": "2026-12-15T19:26:27Z",
            "copyright": (
                "The data included in this document is from www.openstreetmap.org. "
                "The data is made available under ODbL."
            ),
        },
        "elements": elements,
    }


def test_the_query_asks_for_food_amenities_as_nodes_and_ways_with_centers() -> None:
    query = build_overpass_query(SF_BBOX)
    assert 'node["amenity"~"^(cafe|fast_food|restaurant)$"]' in query
    assert 'way["amenity"~"^(cafe|fast_food|restaurant)$"]' in query
    assert "37.7,-122.525,37.835,-122.35" in query
    assert "out tags center;" in query
    assert "[out:json][timeout:180];" in query


def test_bbox_fields_are_named_in_overpass_order() -> None:
    assert BBox(south=37.700, west=-122.525, north=37.835, east=-122.350) == SF_BBOX
    assert SF_BBOX.south < SF_BBOX.north and SF_BBOX.west < SF_BBOX.east


@respx.mock
def test_fetch_sends_an_identifying_user_agent_and_the_bbox_query(
    sample_elements: list[dict[str, Any]],
) -> None:
    route = respx.post(OVERPASS_MIRRORS[0]).mock(
        return_value=httpx.Response(200, json=_overpass_payload(sample_elements))
    )
    elements = fetch_osm_venues(SF_BBOX)
    assert len(elements) == len(sample_elements)
    request = route.calls[0].request
    assert "DineWise" in request.headers["User-Agent"]
    body = request.content.decode()
    assert "amenity" in body and "37.7" in body


@respx.mock
def test_fetch_falls_back_to_the_next_mirror_and_logs_the_failure(
    caplog: pytest.LogCaptureFixture, sample_elements: list[dict[str, Any]]
) -> None:
    respx.post(OVERPASS_MIRRORS[0]).mock(return_value=httpx.Response(504))
    respx.post(OVERPASS_MIRRORS[1]).mock(side_effect=httpx.ConnectTimeout("too slow"))
    third = respx.post(OVERPASS_MIRRORS[2]).mock(
        return_value=httpx.Response(200, json=_overpass_payload(sample_elements))
    )

    with caplog.at_level(logging.WARNING, logger="dinewise.kb.sources.osm"):
        elements = fetch_osm_venues(SF_BBOX, max_attempts_per_mirror=1, sleeper=_no_sleep())

    assert len(elements) == len(sample_elements)
    assert third.called
    logged = caplog.text
    assert OVERPASS_MIRRORS[0] in logged and OVERPASS_MIRRORS[1] in logged


@respx.mock
def test_all_mirrors_failing_raises_rather_than_returning_an_empty_list() -> None:
    """An empty result and an unreachable API are different facts; an ingest that returned
    `[]` would look like 'San Francisco has no restaurants'."""
    for mirror in OVERPASS_MIRRORS:
        respx.post(mirror).mock(return_value=httpx.Response(502))

    with pytest.raises(OverpassError) as excinfo:
        fetch_osm_venues(SF_BBOX, max_attempts_per_mirror=1, sleeper=_no_sleep())

    message = str(excinfo.value)
    for mirror in OVERPASS_MIRRORS:
        assert mirror in message


@respx.mock
def test_a_response_without_an_elements_list_is_treated_as_a_mirror_failure(
    sample_elements: list[dict[str, Any]],
) -> None:
    respx.post(OVERPASS_MIRRORS[0]).mock(return_value=httpx.Response(200, json={"remark": "busy"}))
    respx.post(OVERPASS_MIRRORS[1]).mock(
        return_value=httpx.Response(200, json=_overpass_payload(sample_elements))
    )
    assert len(fetch_osm_venues(SF_BBOX)) == len(sample_elements)


@respx.mock
def test_a_non_retryable_status_is_tried_once_per_mirror() -> None:
    """A 500 means the query is wrong or the server is broken in a way retrying cannot fix.
    Hammering a free public API with a request it has already rejected is abuse."""
    routes = [respx.post(m).mock(return_value=httpx.Response(500)) for m in OVERPASS_MIRRORS]
    with pytest.raises(OverpassError):
        fetch_osm_venues(SF_BBOX, sleeper=_no_sleep())
    assert [r.call_count for r in routes] == [1, 1, 1]


@respx.mock
def test_an_at_capacity_status_is_retried_with_exponential_backoff() -> None:
    """The public instance answers 502 with "Retry your request using exponential backoff",
    so that is what happens. Moving straight to the next mirror would skip the instance most
    likely to hold the data - which is exactly what happened in practice: the two alternate
    mirrors had a broken database for the whole of this project's ingest window, so the
    primary being briefly at capacity was the difference between 3,232 elements and none.
    """
    route = respx.post(OVERPASS_MIRRORS[0]).mock(return_value=httpx.Response(502))
    for mirror in OVERPASS_MIRRORS[1:]:
        respx.post(mirror).mock(return_value=httpx.Response(502))

    slept: list[float] = []
    with pytest.raises(OverpassError):
        fetch_osm_venues(SF_BBOX, max_attempts_per_mirror=4, backoff_s=5.0, sleeper=slept.append)

    assert route.call_count == 4, "four attempts against the primary"
    # Doubling, and asserted without the suite ever actually sleeping for 35 seconds.
    assert slept[:3] == [5.0, 10.0, 20.0]


@respx.mock
def test_a_broken_database_is_not_retried_even_though_it_returns_200(
    sample_elements: list[dict[str, Any]],
) -> None:
    """The worst-shaped failure there is: HTTP 200, an XHTML body, and the only symptom a
    `JSONDecodeError` about line 1 column 1. Both alternate mirrors served exactly this for
    days, and the message sent an earlier investigation hunting for a parser bug in our own
    code. Retrying a missing file on someone else's disk accomplishes nothing.
    """
    broken = (
        '<?xml version="1.0" encoding="UTF-8"?><html><body><p>Error: runtime error: '
        "open64: 2 No such file or directory /opt/osm/db//osm3s_osm_base</p></body></html>"
    )
    first = respx.post(OVERPASS_MIRRORS[0]).mock(
        return_value=httpx.Response(200, text=broken, headers={"content-type": "text/html"})
    )
    respx.post(OVERPASS_MIRRORS[1]).mock(
        return_value=httpx.Response(200, json=_overpass_payload(sample_elements))
    )

    slept: list[float] = []
    elements = fetch_osm_venues(SF_BBOX, max_attempts_per_mirror=4, sleeper=slept.append)

    assert len(elements) == len(sample_elements)
    assert first.call_count == 1, "a broken database must not be retried"
    assert slept == [], "and no backoff should have been waited"


@respx.mock
def test_a_successful_payload_is_never_mistaken_for_an_error_page(
    sample_elements: list[dict[str, Any]],
) -> None:
    """Regression. The first version of `extract_osm3s_error` keyed off the substring
    "osm3s", which appears in *every successful* Overpass response as an object key - so it
    classified the one working mirror as broken and the ingest failed with the server's own
    success payload quoted back as an error message.
    """
    route = respx.post(OVERPASS_MIRRORS[0]).mock(
        return_value=httpx.Response(200, json=_overpass_payload(sample_elements))
    )
    elements = fetch_osm_venues(SF_BBOX, sleeper=_no_sleep())
    assert len(elements) == len(sample_elements)
    assert route.call_count == 1


def test_fetch_requires_at_least_one_mirror() -> None:
    with pytest.raises(ValueError, match="mirror"):
        fetch_osm_venues(SF_BBOX, mirrors=())


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def test_the_committed_config_loads_with_the_thin_neighborhood_intact(
    config: OsmIngestConfig,
) -> None:
    slugs = [n.slug for n in config.neighborhoods]
    assert "bayview" in slugs, "the deliberately thin neighborhood must survive config loading"
    assert all(n.radius_m > 0 for n in config.neighborhoods)
    assert config.cuisine_aliases["steak"] == "steakhouse"
