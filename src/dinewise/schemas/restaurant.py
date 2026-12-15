"""The knowledge-base entity.

Field-by-field justification — the brief asks, for every field beyond the basics, "why you
keep it and what it costs to keep it accurate" — is in the docstring of each field below and
collected in `docs/conventions/kb-schema.md`.

The most important structural decision: **`website` and `phone` are required and
non-nullable.** The brief makes them mandatory so the hiring team can verify the data. By
making them required at the type level, a restaurant missing either *cannot be constructed*,
which turns "dropped, never guessed" from a policy into something the compiler enforces. The
OSM coverage spike (`docs/osm_coverage_spike.md`) confirmed 1,071 SF venues carry both, well
above the 120-150 target, so this costs coverage we can afford.
"""

from __future__ import annotations

import datetime as dt
from enum import IntEnum, StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dinewise.schemas.dietary import DietarySupport
from dinewise.schemas.hours import HoursRecord
from dinewise.schemas.provenance import Provenanced


class PriceBand(IntEnum):
    """Budget tier, aligned to the familiar $-$$$$ scale.

    Why keep: budget is one of the preset questionnaire questions, so it must be filterable.
    Cost to maintain: low — a restaurant's band drifts over years, not weeks.
    """

    BUDGET = 1  # $     — under ~$15/head
    MODERATE = 2  # $$   — ~$15-30/head
    UPSCALE = 3  # $$$  — ~$30-60/head
    FINE = 4  # $$$$ — over ~$60/head

    @property
    def dollars(self) -> str:
        return "$" * int(self)


class CoverageTier(StrEnum):
    """How well the KB covers this restaurant's neighborhood.

    Why keep: this field *drives the escalation rule*. A `thin` neighborhood is a
    code-computed gap that sends the agent to live web search, and it is what makes the
    brief's canonical eval case ("a neighborhood your knowledge base covers thinly")
    testable rather than aspirational.
    Cost to maintain: none — derived at build time from per-neighborhood counts.
    """

    DEEP = "deep"
    THIN = "thin"


class Restaurant(BaseModel):
    """One restaurant, as stored in the knowledge base."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # ---- Identity (basics; no justification required) -----------------------------
    id: str = Field(description="Stable KB id, derived from the OSM type+id.")
    name: str = Field(min_length=1)
    address: str | None = Field(
        default=None,
        description="Why keep: users need to know where they are going, and it "
        "disambiguates same-name venues. Cost: low, addresses rarely change.",
    )
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    neighborhood: str = Field(
        description="Why keep: the primary hard filter and a preset question. "
        "Cost: none once assigned — derived from coordinates at build time."
    )

    # ---- Mandatory verifiable contact (required by the brief) ---------------------
    website: Provenanced[str] = Field(
        description="REQUIRED by the brief so the data can be verified. Also the source of "
        "all first-party dietary evidence. Cost: low; re-checked on a 90d TTL."
    )
    phone: Provenanced[str] = Field(
        description="REQUIRED by the brief. Also load-bearing for the product: when an "
        "allergy cannot be verified, the phone number *is* the answer we give. "
        "Cost: low; 90d TTL."
    )

    # ---- Decision-relevant, volatile ----------------------------------------------
    hours: Provenanced[HoursRecord] | None = Field(
        default=None,
        description="Why keep: 'open at the requested datetime' is the hardest constraint "
        "in the product. Cost: HIGH — hours change weekly and OSM has them for only ~50% of "
        "SF venues. Mitigated by a 7d TTL plus live verification for the specific requested "
        "date, rather than by pretending the stored value is current.",
    )

    # ---- Matching and ranking ------------------------------------------------------
    price_band: Provenanced[PriceBand] | None = Field(
        default=None,
        description="Why keep: budget is a preset question. Cost: low, 180d TTL.",
    )
    cuisines: tuple[str, ...] = Field(
        default=(),
        description="Why keep: cuisine is a preset question and a primary lexical signal. "
        "Cost: low — 78% OSM coverage, normalised at build time, rarely changes.",
    )
    style_tags: tuple[str, ...] = Field(
        default=(),
        description="Why keep: 'style' is a preset question ('cosy', 'lively', "
        "'date-night', 'good for groups'), and it is the part of the query that is "
        "genuinely semantic rather than filterable. Cost: low — derived from first-party "
        "copy and OSM tags; style is slow-moving.",
    )

    # ---- Safety ---------------------------------------------------------------------
    dietary: tuple[DietarySupport, ...] = Field(
        default=(),
        description="Why keep: a preset question and the safety core of the product. "
        "Cost: HIGH — only an explicit first-party statement counts as `verified`, so this "
        "requires reading actual menu pages. OSM `diet:*` tags cover 12.8% of venues and are "
        "unsourced community edits, so they are admitted only as `likely`-tier hints for "
        "preferences and never as allergy evidence.",
    )

    # ---- Menu ------------------------------------------------------------------------
    menu_text: Provenanced[str] | None = Field(
        default=None,
        description="Why keep: enables dish-level matching ('gluten-free pasta') and is the "
        "raw material for dietary evidence. Cost: VERY HIGH to keep current, which is why "
        "this is stored as a timestamped *snapshot* that is never claimed to be current and "
        "is excluded from hard rules. Per-item prices are deliberately NOT stored: highest "
        "volatility in the dataset, lowest decision value.",
    )

    # ---- Group logistics --------------------------------------------------------------
    accepts_large_parties: Provenanced[bool] | None = Field(
        default=None,
        description="Why keep: group size is a preset question and a party of eight is a "
        "real constraint that eliminates many small rooms. Cost: medium — usually only "
        "stated on the restaurant's own site.",
    )
    reservation_url: Provenanced[str] | None = Field(
        default=None,
        description="Why keep: cheap to collect and it is the user's actual next action. "
        "Cost: low.",
    )

    # ---- Reputation ----------------------------------------------------------------
    rating: Provenanced[float] | None = Field(
        default=None,
        description="Why keep: a tiebreaker in ranking, never a filter. Cost: medium, and "
        "ToS-sensitive — only sourced from OSM or first-party pages, never persisted from "
        "Google Places.",
    )

    # ---- Build metadata ---------------------------------------------------------------
    coverage_tier: CoverageTier = CoverageTier.DEEP
    osm_type: str | None = None
    osm_id: int | None = None
    built_at: dt.datetime = Field(description="KB snapshot time for this row.")

    @field_validator("website", "phone")
    @classmethod
    def _mandatory_fields_have_real_values(
        cls, v: Provenanced[str], info: object
    ) -> Provenanced[str]:
        """Guard against the failure mode the brief is explicitly testing for.

        A blank or placeholder website/phone is worse than a missing row, because it looks
        verified. Rows that cannot supply a real value are dropped upstream in the ingest.
        """
        raw = v.value.strip()
        if not raw:
            raise ValueError("mandatory field cannot be blank")
        placeholders = {"n/a", "na", "none", "unknown", "tbd", "-", "+1", "null"}
        if raw.lower() in placeholders:
            raise ValueError(f"mandatory field has placeholder value {raw!r}")
        return v

    @field_validator("built_at")
    @classmethod
    def _tz_aware(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("built_at must be timezone-aware")
        return v

    def dietary_support_for(self, kind: str) -> DietarySupport | None:
        return next((d for d in self.dietary if d.kind == kind), None)
