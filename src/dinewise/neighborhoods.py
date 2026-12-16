"""Neighborhood configuration and point-in-neighborhood assignment.

Promoted out of `kb.sources.osm`, which defined it first because it needed it first. Three
separate consumers need the same answer to "which neighborhood is this point in", and they
must agree:

- **ingest**, deciding which neighborhood a venue belongs to;
- **the KB build**, applying per-neighborhood caps and deriving `coverage_tier`;
- **retrieval**, applying the neighborhood hard filter.

If ingest and retrieval disagreed about where Bayview ends, a restaurant could be stored
under one neighborhood and filtered under another, and the product's primary hard constraint
would fail in a way no single module's tests could see. One definition, imported everywhere,
is the only version of this that stays correct.

Reads a YAML file, not the environment, so the "only `dinewise.config` touches the
environment" rule in `docs/conventions/engineering.md` is intact.
"""

from __future__ import annotations

import functools
import math
import pathlib

# `Mapping` is imported at runtime, not under TYPE_CHECKING: Pydantic resolves field
# annotations at class-construction time, so a deferred import leaves NeighborhoodConfig
# "not fully defined" and it fails on first use rather than at import.
from collections.abc import Mapping, Sequence

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_CONFIG_PATH = pathlib.Path(__file__).resolve().parents[2] / "config" / "neighborhoods.yaml"

EARTH_RADIUS_M = 6_371_008.8
"""IUGG mean radius. Only the third digit matters at neighborhood scale, but naming it
beats a bare literal appearing inside a trigonometric expression."""


class Centroid(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class Neighborhood(BaseModel):
    """One target neighborhood, as declared in `config/neighborhoods.yaml`.

    `extra="ignore"` because the YAML carries prose (`why`) that documents the choice for a
    human reader and has no business being a field here.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    name: str = Field(min_length=1)
    slug: str = Field(min_length=1)
    centroid: Centroid
    radius_m: float = Field(gt=0)
    target_cap: int | None = Field(default=None, ge=0)
    tier_intent: str | None = None


class NeighborhoodConfig(BaseModel):
    """The whole of `config/neighborhoods.yaml`, validated."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    neighborhoods: tuple[Neighborhood, ...]
    cuisine_aliases: Mapping[str, str] = Field(default_factory=dict)
    style_vocabulary: tuple[str, ...] = ()
    thin_tier_threshold: int = Field(default=12, ge=0)

    @field_validator("neighborhoods")
    @classmethod
    def _slugs_unique(cls, v: tuple[Neighborhood, ...]) -> tuple[Neighborhood, ...]:
        slugs = [n.slug for n in v]
        if len(set(slugs)) != len(slugs):
            raise ValueError("neighborhood slugs must be unique")
        return v

    def by_slug(self, slug: str) -> Neighborhood | None:
        return next((n for n in self.neighborhoods if n.slug == slug), None)

    def display_name(self, slug: str) -> str:
        """The name a human wrote, for a slug the database stores.

        Slugs are an internal key and read badly in prose - the first live run produced
        "Subway is in bayview", and "hayes-valley" would have been worse. Falls back to a
        title-cased slug rather than raising, because a recommendation is not worth failing
        over a label.
        """
        found = self.by_slug(slug)
        if found is not None:
            return found.name
        return slug.replace("-", " ").title()

    @property
    def slugs(self) -> tuple[str, ...]:
        return tuple(n.slug for n in self.neighborhoods)


@functools.lru_cache(maxsize=4)
def load_neighborhood_config(path: pathlib.Path | str = DEFAULT_CONFIG_PATH) -> NeighborhoodConfig:
    """Load and validate `config/neighborhoods.yaml`.

    Cached on the path: the file does not change within a process, and the writer now calls
    this once per pick to turn a slug into a display name - four YAML parses per request for a
    file that is identical every time. Keyed on the path so a test can still load a different
    one. The returned model is frozen, so sharing the instance is safe.
    """
    raw = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    return NeighborhoodConfig.model_validate(raw)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def assign_neighborhood(
    lat: float, lon: float, neighborhoods: Sequence[Neighborhood]
) -> str | None:
    """Return the slug of the nearest neighborhood whose `radius_m` contains the point.

    Returns None when the point is outside every radius. Such venues are **dropped**, not
    reassigned to the least-distant neighborhood: a Sunset restaurant labelled "Mission"
    would break the neighborhood hard filter, which is the product's primary constraint.

    Nearest-centroid is an approximation of irregular real boundaries; the limitation is
    recorded in `config/neighborhoods.yaml` rather than hidden, and the five target areas are
    spatially separated enough that it only misassigns a handful of edge venues.
    """
    best_slug: str | None = None
    best_distance = math.inf
    for neighborhood in neighborhoods:
        distance = haversine_m(lat, lon, neighborhood.centroid.lat, neighborhood.centroid.lon)
        if distance <= neighborhood.radius_m and distance < best_distance:
            best_slug = neighborhood.slug
            best_distance = distance
    return best_slug
