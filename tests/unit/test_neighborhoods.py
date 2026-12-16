"""Tests for the shared neighborhood definition.

The point of this module existing at all is that ingest, the KB build and retrieval must
agree about where a neighborhood ends. If they disagreed, a restaurant could be stored under
one neighborhood and filtered under another, and the product's primary hard constraint would
fail in a way no single module's own tests could detect. These tests hold that agreement.
"""

from __future__ import annotations

import pytest

from dinewise.kb.sources import osm
from dinewise.neighborhoods import (
    DEFAULT_CONFIG_PATH,
    Centroid,
    Neighborhood,
    NeighborhoodConfig,
    assign_neighborhood,
    haversine_m,
    load_neighborhood_config,
)


@pytest.fixture(scope="module")
def config() -> NeighborhoodConfig:
    return load_neighborhood_config(DEFAULT_CONFIG_PATH)


def test_ingest_and_the_shared_module_use_the_same_definition() -> None:
    """The invariant this module exists to guarantee.

    `osm` re-exports rather than redefining. If someone ever reintroduces a local copy, the
    two would drift silently; this fails loudly instead.
    """
    assert osm.OsmIngestConfig is NeighborhoodConfig
    assert osm.load_ingest_config is load_neighborhood_config
    assert osm.assign_neighborhood is assign_neighborhood
    assert osm.Neighborhood is Neighborhood


def test_the_committed_config_loads(config: NeighborhoodConfig) -> None:
    assert len(config.neighborhoods) == 5
    assert set(config.slugs) == {
        "mission",
        "hayes-valley",
        "chinatown",
        "inner-richmond",
        "bayview",
    }


def test_exactly_one_neighborhood_is_intentionally_thin(config: NeighborhoodConfig) -> None:
    """The canonical eval case depends on a genuinely thin neighborhood existing.

    Bayview is real, not simulated. If this ever changes, B-01 stops testing what it claims
    to test, so the dependency is asserted here rather than left implicit.
    """
    thin = [n for n in config.neighborhoods if n.tier_intent == "thin"]
    assert [n.slug for n in thin] == ["bayview"]
    bayview = config.by_slug("bayview")
    assert bayview is not None
    assert bayview.target_cap is not None
    assert bayview.target_cap < config.thin_tier_threshold


def test_deep_neighborhood_caps_clear_the_thin_threshold(config: NeighborhoodConfig) -> None:
    for n in config.neighborhoods:
        if n.tier_intent == "deep":
            assert n.target_cap is not None and n.target_cap > config.thin_tier_threshold, n.slug


def test_target_caps_can_reach_the_planned_kb_size(config: NeighborhoodConfig) -> None:
    """120-150 restaurants is a committed target, so the caps have to be able to reach it."""
    total = sum(n.target_cap or 0 for n in config.neighborhoods)
    assert 120 <= total <= 150


def test_by_slug_returns_none_for_an_unknown_slug(config: NeighborhoodConfig) -> None:
    assert config.by_slug("atlantis") is None


def test_duplicate_slugs_are_rejected() -> None:
    centroid = Centroid(lat=37.76, lon=-122.42)
    with pytest.raises(ValueError, match="slugs must be unique"):
        NeighborhoodConfig(
            neighborhoods=(
                Neighborhood(name="A", slug="dup", centroid=centroid, radius_m=1000),
                Neighborhood(name="B", slug="dup", centroid=centroid, radius_m=1000),
            )
        )


def test_haversine_matches_a_known_distance() -> None:
    """Mission to Chinatown centroid, checked against an independent calculation.

    A transposed lat/lon still returns a plausible-looking number, so the magnitude is what
    catches the error, not the fact that it returns a float.
    """
    mission = (37.7599, -122.4148)
    chinatown = (37.7941, -122.4078)
    metres = haversine_m(*mission, *chinatown)
    assert 3700 < metres < 3900


def test_haversine_is_zero_for_identical_points() -> None:
    assert haversine_m(37.76, -122.42, 37.76, -122.42) == pytest.approx(0.0, abs=1e-6)


def test_a_point_outside_every_radius_is_unassigned(config: NeighborhoodConfig) -> None:
    """Returns None rather than the least-distant neighborhood.

    Labelling an Outer Sunset restaurant "Mission" would satisfy the neighborhood filter
    while being wrong, which is worse than dropping the row.
    """
    assert assign_neighborhood(37.7558, -122.4950, config.neighborhoods) is None


def test_points_inside_each_neighborhood_resolve_to_it(config: NeighborhoodConfig) -> None:
    for n in config.neighborhoods:
        assert assign_neighborhood(n.centroid.lat, n.centroid.lon, config.neighborhoods) == n.slug


def test_a_point_between_two_centroids_goes_to_the_nearer_one() -> None:
    centroids = (
        Neighborhood(
            name="West", slug="west", centroid=Centroid(lat=37.76, lon=-122.43), radius_m=2000
        ),
        Neighborhood(
            name="East", slug="east", centroid=Centroid(lat=37.76, lon=-122.41), radius_m=2000
        ),
    )
    assert assign_neighborhood(37.76, -122.4295, centroids) == "west"
    assert assign_neighborhood(37.76, -122.4105, centroids) == "east"


def test_an_empty_neighborhood_list_assigns_nothing() -> None:
    assert assign_neighborhood(37.76, -122.42, ()) is None


class TestDisplayName:
    """Slugs are an internal key and read badly in prose.

    The first live run produced "Subway is in bayview" in a diner's recommendation.
    "hayes-valley" would have been worse.
    """

    def test_a_known_slug_resolves_to_the_name_a_human_wrote(self) -> None:
        assert load_neighborhood_config(DEFAULT_CONFIG_PATH).display_name("bayview") == (
            "Bayview-Hunters Point"
        )

    def test_a_hyphenated_slug_is_not_shown_to_a_user(self) -> None:
        name = load_neighborhood_config(DEFAULT_CONFIG_PATH).display_name("hayes-valley")
        assert name == "Hayes Valley"
        assert "-" not in name

    def test_every_configured_slug_has_a_display_name(self) -> None:
        config = load_neighborhood_config(DEFAULT_CONFIG_PATH)
        for slug in config.slugs:
            assert config.display_name(slug) == config.by_slug(slug).name  # type: ignore[union-attr]

    def test_an_unknown_slug_degrades_rather_than_raising(self) -> None:
        """A recommendation is not worth failing over a label."""
        assert load_neighborhood_config(DEFAULT_CONFIG_PATH).display_name("outer-sunset") == (
            "Outer Sunset"
        )

    def test_the_config_is_parsed_once_per_path(self) -> None:
        """The writer calls this once per pick. Four YAML parses per request, for a file that
        is identical every time, is not a cost worth paying."""
        first = load_neighborhood_config(DEFAULT_CONFIG_PATH)
        second = load_neighborhood_config(DEFAULT_CONFIG_PATH)
        assert first is second
