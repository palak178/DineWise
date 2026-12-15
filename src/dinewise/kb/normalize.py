"""`OsmRecord` → `Restaurant`: the step where the KB's shape is decided.

Two jobs, both deliberately deterministic:

**Selection.** 278 venues survived the contact-details rule, and the target is 120-150. The
cut is made by per-neighborhood caps from `config/neighborhoods.yaml`, not by taking the
first N, because "first N" is really "whatever order Overpass happened to return", which
would quietly bias the KB toward low OSM ids - older, more-edited venues. Ranking inside a
neighborhood is by tag richness, so the rows that survive are the ones a reviewer can
actually verify.

**Translation.** Every field that reaches `Restaurant` carries provenance or is absent.
Nothing is inferred into existence here: no price band is guessed from cuisine, no capacity
from venue type. `enrich.py` adds what a first-party site states; this module only moves what
OSM already said, and records where it came from.

The one derived field is `coverage_tier`, computed from how many rows a neighborhood kept
against `thin_tier_threshold`. It drives escalation, so it is computed from the built
snapshot rather than declared in config - a hand-written tier would go stale the moment the
data moved, and the eval classes that depend on thin coverage would silently stop testing
anything.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Mapping  # runtime import: see note below
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.kb.hours import HoursParseOutcome, parse_osm_opening_hours
from dinewise.schemas import (
    Confidence,
    CoverageTier,
    HoursRecord,
    Provenanced,
    Restaurant,
    SourceKind,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dinewise.kb.sources.osm import OsmRecord
    from dinewise.neighborhoods import NeighborhoodConfig

# `Mapping` is imported at runtime, not under TYPE_CHECKING, because Pydantic resolves field
# annotations when the class is constructed - `from __future__ import annotations` makes them
# strings, and a name that only exists for the type checker cannot be resolved. The failure
# is `NormalizeReport is not fully defined`, raised at first instantiation rather than at
# import, so it survives a clean lint and type-check and surfaces only when the code runs.
# This is the third time this project has hit it (neighborhoods.py, llm/router.py, here);
# `Sequence` above is safe only because it appears in signatures, never in a model field.

logger = logging.getLogger(__name__)

__all__ = [
    "NormalizeReport",
    "normalize_records",
    "rank_key",
    "select_by_neighborhood",
]


def rank_key(record: OsmRecord) -> tuple[int, int, str]:
    """Order venues within a neighborhood: richer tags first, then by id for determinism.

    Tag richness is a proxy for "a reviewer can check this row", which is what the brief
    actually asks of the data. A venue that publishes opening hours and a cuisine has more
    verifiable surface than one carrying only a name and a phone number.

    Explicitly *not* a quality signal. OSM richness correlates with how much attention a
    mapper gave the venue, not with the food, and nothing downstream treats this as a
    preference ordering - it decides inclusion only.
    """
    richness = sum(
        (
            2 if record.raw_opening_hours else 0,
            2 if record.cuisines.canonical else 0,
            1 if record.address else 0,
            1 if record.style_tags else 0,
            1 if record.diet_tags else 0,
        )
    )
    # Negated so a plain ascending sort puts the richest first, with the id as a stable
    # tie-break. Sorting on the id string keeps the result identical across runs and
    # machines, which matters because the KB snapshot is an eval input.
    return (-richness, -len(record.cuisines.canonical), record.kb_id)


class NormalizeReport(BaseModel):
    """What the selection did, in numbers, so `make kb-stats` can print the cost."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    available_by_neighborhood: Mapping[str, int] = Field(default_factory=dict)
    selected_by_neighborhood: Mapping[str, int] = Field(default_factory=dict)
    coverage_tier_by_neighborhood: Mapping[str, CoverageTier] = Field(default_factory=dict)
    hours_parsed: int = 0
    hours_partial: int = 0
    hours_unparsed: int = 0
    hours_absent: int = 0

    @property
    def total_selected(self) -> int:
        return sum(self.selected_by_neighborhood.values())

    @property
    def total_available(self) -> int:
        return sum(self.available_by_neighborhood.values())


def select_by_neighborhood(
    records: Sequence[OsmRecord],
    config: NeighborhoodConfig,
) -> tuple[list[OsmRecord], dict[str, int], dict[str, int]]:
    """Apply the per-neighborhood caps. Returns (selected, available, selected_counts)."""
    by_hood: dict[str, list[OsmRecord]] = {}
    for record in records:
        by_hood.setdefault(record.neighborhood, []).append(record)

    selected: list[OsmRecord] = []
    available = {hood: len(rs) for hood, rs in by_hood.items()}
    chosen: dict[str, int] = {}

    for hood in sorted(by_hood):
        neighborhood = config.by_slug(hood)
        if neighborhood is None:
            # Should be unreachable: assign_neighborhood only emits configured slugs. Kept
            # as a loud skip rather than a crash, because silently including an unconfigured
            # neighborhood would put rows in the KB that no filter can ever reach.
            logger.warning(
                "normalize: dropping %d records in unconfigured %r", len(by_hood[hood]), hood
            )
            continue
        ranked = sorted(by_hood[hood], key=rank_key)
        cap = neighborhood.target_cap
        # `target_cap: None` means "take whatever exists". That is the honest setting for a
        # neighborhood we are not trying to shape, and it must not be read as a cap of zero.
        take = ranked if cap is None else ranked[:cap]
        selected.extend(take)
        chosen[hood] = len(take)
        if cap is None:
            logger.info("normalize: %s uncapped, took all %d available", hood, len(take))
        elif len(ranked) > cap:
            logger.info("normalize: %s capped at %d of %d available", hood, len(take), len(ranked))
        elif len(ranked) < cap:
            logger.info(
                "normalize: %s has only %d of a %d target - coverage is thinner than planned",
                hood,
                len(ranked),
                cap,
            )
    return selected, available, chosen


def _hours_for(record: OsmRecord) -> tuple[Provenanced[HoursRecord] | None, HoursParseOutcome]:
    """Parse the OSM `opening_hours` tag, or return None.

    Confidence is tied to the parse outcome, not to the fact that a string existed. A PARTIAL
    parse - one the parser understood only in fragments - is admitted at LOW confidence and
    with `is_authoritative` false, so `is_open_at` can never answer OPEN from it. The
    alternative, storing a half-understood expression as if it were complete, is how a
    system ends up confidently claiming a restaurant is open on Christmas Day.
    """
    raw = (record.raw_opening_hours or "").strip()
    if not raw:
        return None, HoursParseOutcome.EMPTY

    parsed = parse_osm_opening_hours(raw)

    if parsed.outcome is HoursParseOutcome.UNPARSED:
        # Nothing was understood. Keeping the raw string would invite a later reader to
        # treat its presence as evidence; absence is the honest representation.
        return None, parsed.outcome

    # Confidence tracks the parse outcome, not the mere existence of a string. A PARTIAL
    # parse is one the parser understood only in fragments, and `ParsedHours.is_authoritative`
    # is already False for it, so `is_open_at` can never answer OPEN from it.
    confidence = Confidence.MEDIUM if parsed.is_authoritative else Confidence.LOW

    return (
        Provenanced[HoursRecord](
            value=parsed.record,
            source=SourceKind.OSM,
            source_url=record.osm_url,
            fetched_at=record.fetched_at,
            confidence=confidence,
            # The raw expression is the snippet: it is the first-party text this value was
            # derived from, and a reviewer checking a row wants to see what OSM actually said
            # rather than our interpretation of it.
            snippet=raw[:200],
        ),
        parsed.outcome,
    )


def normalize_records(
    records: Sequence[OsmRecord],
    config: NeighborhoodConfig,
    *,
    built_at: dt.datetime | None = None,
) -> tuple[list[Restaurant], NormalizeReport]:
    """Select, translate and tier. The only entry point `build.py` needs."""
    snapshot_at = built_at or dt.datetime.now(dt.UTC)
    if snapshot_at.tzinfo is None:
        raise ValueError("built_at must be timezone-aware")

    selected, available, chosen = select_by_neighborhood(records, config)

    # Tier is computed from what was actually selected, so it can never disagree with the
    # rows in the snapshot.
    tiers = {
        hood: (CoverageTier.THIN if count < config.thin_tier_threshold else CoverageTier.DEEP)
        for hood, count in chosen.items()
    }

    outcomes: dict[HoursParseOutcome, int] = {}
    restaurants: list[Restaurant] = []
    for record in selected:
        hours, outcome = _hours_for(record)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        restaurants.append(
            Restaurant(
                id=record.kb_id,
                name=record.name,
                address=record.address,
                lat=record.lat,
                lon=record.lon,
                neighborhood=record.neighborhood,
                website=record.website,
                phone=record.phone,
                hours=hours,
                # price_band, dietary, menu_text, accepts_large_parties, reservation_url
                # and rating are all left absent on purpose. OSM does not state them, and
                # inventing them here is precisely what the brief is checking for. enrich.py
                # fills what a first-party site actually says.
                cuisines=record.cuisines.canonical,
                style_tags=record.style_tags,
                coverage_tier=tiers.get(record.neighborhood, CoverageTier.DEEP),
                osm_type=record.osm_type,
                osm_id=record.osm_id,
                built_at=snapshot_at,
            )
        )

    report = NormalizeReport(
        available_by_neighborhood=available,
        selected_by_neighborhood=chosen,
        coverage_tier_by_neighborhood=tiers,
        hours_parsed=outcomes.get(HoursParseOutcome.PARSED, 0),
        hours_partial=outcomes.get(HoursParseOutcome.PARTIAL, 0),
        hours_unparsed=outcomes.get(HoursParseOutcome.UNPARSED, 0),
        hours_absent=outcomes.get(HoursParseOutcome.EMPTY, 0),
    )
    logger.info(
        "normalize: selected %d of %d available; tiers=%s",
        report.total_selected,
        report.total_available,
        {h: t.value for h, t in sorted(tiers.items())},
    )
    return restaurants, report
