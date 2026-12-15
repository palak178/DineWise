"""Provenance primitives.

Every non-trivial fact in the knowledge base is a *provenanced value*, not a bare value.
This is the mechanism behind two hard requirements:

1. The brief demands a verifiable website and contact number "so we can verify the data
   behind your work" — so every field carries where it came from and when.
2. Sources differ in licence. OpenStreetMap (ODbL) and first-party restaurant pages may be
   redistributed with attribution; Google Places may not. `redistributable` is checked by
   the KB sample exporter, which is how the licence boundary is enforced in code rather
   than in prose.

Nothing in this codebase may construct a factual value without provenance. There is
deliberately no default for `source` or `fetched_at`.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

T = TypeVar("T")


class SourceKind(StrEnum):
    """Where a value came from. Ordered loosely by authority for a given field."""

    OSM = "osm"
    """OpenStreetMap via Overpass. ODbL — redistributable with attribution."""

    SITE = "site"
    """The restaurant's own website. First-party and authoritative for menus, hours and
    dietary statements. Redistributable as a short quoted snippet with attribution."""

    PLACES = "places"
    """Google Places API. Authoritative but ToS-restricted: NEVER persisted to the KB and
    never redistributed. Fetched live per request, used, discarded."""

    WEB_SEARCH = "web_search"
    """A page discovered through live web search during a run. Untrusted content; usable
    as evidence only with a quoted snippet and resolvable URL."""

    DERIVED = "derived"
    """Computed by us from other provenanced values (e.g. neighborhood from coordinates,
    price band from a price level). Carries the derivation in `note`."""


class Confidence(StrEnum):
    """How much we trust this particular value.

    Distinct from the dietary evidence ladder: this is about the *value*, whereas
    `EvidenceLevel` is about whether a dietary claim is supportable at all.
    """

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# Sources whose values may be written into the committed KB and the shipped sample.
REDISTRIBUTABLE_SOURCES: frozenset[SourceKind] = frozenset(
    {SourceKind.OSM, SourceKind.SITE, SourceKind.DERIVED}
)


class Provenanced(BaseModel, Generic[T]):
    """A value together with where it came from, when, and whether we may republish it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: T
    source: SourceKind
    source_url: str | None = Field(
        default=None,
        description="URL supporting this value. Required for SITE and WEB_SEARCH, which "
        "are only credible with something a reviewer can open.",
    )
    fetched_at: dt.datetime = Field(
        description="When this value was observed. Drives per-field TTL and the staleness "
        "shown in the UI."
    )
    confidence: Confidence = Confidence.MEDIUM
    snippet: str | None = Field(
        default=None,
        max_length=600,
        description="Verbatim supporting text, where the source is a page. Required for "
        "any dietary or allergen claim that reaches `verified`.",
    )
    note: str | None = Field(
        default=None,
        description="For DERIVED values, how it was derived.",
    )

    @property
    def redistributable(self) -> bool:
        """Whether this value may appear in the committed KB and the shipped sample.

        A property rather than a stored field so it cannot drift out of sync with the
        source it describes.
        """
        return self.source in REDISTRIBUTABLE_SOURCES

    @field_validator("fetched_at")
    @classmethod
    def _require_tz(cls, v: dt.datetime) -> dt.datetime:
        """Naive timestamps silently compare wrong across the DST boundary, and SF has one.

        Rejecting them here is cheaper than debugging an off-by-an-hour opening-hours bug.
        """
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @field_validator("source_url")
    @classmethod
    def _url_shape(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError(f"source_url must be an http(s) URL, got {v!r}")
        return v

    def model_post_init(self, _ctx: object) -> None:
        if self.source in (SourceKind.SITE, SourceKind.WEB_SEARCH) and not self.source_url:
            raise ValueError(f"source={self.source} requires a source_url")

    def age(self, now: dt.datetime) -> dt.timedelta:
        return now - self.fetched_at

    def is_stale(self, now: dt.datetime, ttl: dt.timedelta) -> bool:
        return self.age(now) > ttl


# Per-field freshness policy (brief requirement D8: "how the data stays fresh as menus and
# hours change"). `make refresh` re-crawls only fields whose TTL has expired.
#
# The spread is deliberate: hours are the field that actually changes between snapshot and
# dinner, so they get the shortest TTL *and* live verification for the requested date.
# Coordinates essentially never change, so re-fetching them is wasted budget.
FIELD_TTL: dict[str, dt.timedelta] = {
    "hours": dt.timedelta(days=7),
    "menu": dt.timedelta(days=30),
    "dietary": dt.timedelta(days=30),
    "phone": dt.timedelta(days=90),
    "website": dt.timedelta(days=90),
    "rating": dt.timedelta(days=30),
    "price_band": dt.timedelta(days=180),
    "coords": dt.timedelta(days=36500),  # effectively never
}
