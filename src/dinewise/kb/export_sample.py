"""`make kb-sample` — export the knowledge base as a committed, redistributable JSON file.

`data/kb_sample.json` is a deliverable: it is how a reviewer inspects the shape of the data,
the provenance carried per field, and the coverage, without being handed a database. Which
makes it the one artifact in this repository where a licence mistake becomes a published
licence mistake, so the licence boundary is enforced here in code rather than in prose.

**Non-redistributable values fail the export; they are never filtered out.** Google Places
values are never persisted (`kb/sources/places.py` has no path to the database at all), so a
Places-sourced value appearing in a `restaurants` row does not mean "a field to skip" — it
means the never-persist rule has already been broken somewhere upstream, and the export is the
last place that can say so. Silently dropping it would produce a clean-looking sample and leave
the real defect in the database, which is the worst of the available outcomes. Every
provenanced value is therefore re-validated through `schemas.Provenanced` and checked against
its own `redistributable` property — the schema's definition of the boundary, not a second
copy of it — and the first violation raises `NonRedistributableValueError`.

Three further decisions:

1. **`--limit` samples across neighborhoods, not off the top.** Taking the first N rows by id
   would hand a reviewer a sample from whichever neighborhoods sort first, which misrepresents
   a knowledge base whose whole coverage story is per-neighborhood. Selection is round-robin
   over neighborhoods and deterministic, so re-running produces a byte-identical file and the
   committed deliverable does not churn in diffs.

2. **Menu text is exported as a capped quote.** First-party pages are redistributable "as a
   short quoted snippet with attribution" (see `SourceKind.SITE`); a full menu dump is not
   that. The cap is applied visibly — `menu_text_truncated` and the original length are both
   exported — because a silently shortened value is a changed value.

3. **Embeddings are reported as present/absent, not exported.** 384 floats per row would
   dominate the file and are regenerable from `embedding_source`; the fill rate is the fact a
   reader actually wants, and `make kb-stats` reports it.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import pathlib
import sys
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dinewise.db.engine import get_sessionmaker
from dinewise.db.models import RestaurantRow
from dinewise.kb.stats import load_rows, resolve_snapshot
from dinewise.schemas import Provenanced

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_OUTPUT_PATH",
    "MENU_TEXT_SAMPLE_CHARS",
    "PROVENANCED_FIELDS",
    "KbSample",
    "NonRedistributableValueError",
    "SampleDietarySupport",
    "SampleLicense",
    "SampleRestaurant",
    "build_sample",
    "export_sample",
    "main",
    "select_rows",
    "write_sample",
]

DEFAULT_OUTPUT_PATH: Final = pathlib.Path("data/kb_sample.json")

DEFAULT_LIMIT: Final = 25
"""Rows in the committed sample. Enough to show every neighborhood and the variety of
provenance; small enough that a reviewer reads it rather than scrolling past it. `--limit 0`
exports everything."""

MENU_TEXT_SAMPLE_CHARS: Final = 1200

PROVENANCED_FIELDS: Final[tuple[str, ...]] = (
    "website",
    "phone",
    "hours",
    "price_band",
    "rating",
    "accepts_large_parties",
    "reservation_url",
    "menu_text",
)
"""The keys `kb.build._provenance_blob` writes, in report order. A field the build starts
provenancing without adding here would be exported without its provenance, so the test suite
asserts the two lists agree."""

ODBL_ATTRIBUTION: Final = (
    "Base data © OpenStreetMap contributors, available under the Open Database License "
    "(ODbL) v1.0. See https://www.openstreetmap.org/copyright and "
    'https://opendatacommons.org/licenses/odbl/1-0/. Values carrying source="osm" are '
    "derived from OpenStreetMap and are redistributed here under that licence."
)


class NonRedistributableValueError(RuntimeError):
    """A value in the database may not be republished.

    Raised, never caught by the export: reaching this means a value whose terms forbid
    persistence was persisted, which is an upstream bug that a successfully-written sample
    file would hide.
    """


class SampleLicense(BaseModel):
    """Licence and attribution for the exported document.

    Part of the document rather than a sibling README, because a JSON file gets copied around
    on its own and an attribution requirement that travels separately is one that gets lost.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    attribution: str = ODBL_ATTRIBUTION
    first_party_quotes: str = (
        'Values carrying source="site" are short verbatim quotations from the '
        "restaurant's own website, each with the URL and the time it was read, retained as "
        "evidence for the claim they support."
    )
    excluded_sources: tuple[str, ...] = (
        "google_places: fetched live per request for verification, never persisted and never "
        'redistributed. No value in this document may carry source="places"; the exporter '
        "fails rather than stripping one.",
    )
    derived_values: str = (
        'Values carrying source="derived" were computed by us from other provenanced '
        "values; each carries the derivation in its `note`."
    )


class SampleDietarySupport(BaseModel):
    """One restaurant's evidenced support for one dietary axis, as exported."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    level: str
    evidence: tuple[Provenanced[Any], ...] = ()


class SampleRestaurant(BaseModel):
    """One exported restaurant: the queryable columns, plus provenance per field.

    `fields` is keyed by field name so the document shows provenance *beside* the value it
    belongs to. Flattening the values out of their provenance would produce a prettier file
    that proves nothing, and proving the data is checkable is the file's only job.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    neighborhood: str
    coverage_tier: str
    address: str | None = None
    lat: float
    lon: float
    cuisines: tuple[str, ...] = ()
    style_tags: tuple[str, ...] = ()
    osm_url: str | None = Field(
        default=None,
        description="Permalink to the OSM element every unprovenanced identity field "
        "(name, coordinates, cuisines) came from, so they are checkable too.",
    )
    fields: dict[str, Provenanced[Any]] = Field(default_factory=dict)
    dietary: tuple[SampleDietarySupport, ...] = ()
    has_embedding: bool = False
    menu_text_truncated: bool = False
    menu_text_chars: int | None = Field(
        default=None, description="Length of the stored menu snapshot before any capping."
    )
    built_at: dt.datetime


class KbSample(BaseModel):
    """The exported document."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    license: SampleLicense = SampleLicense()
    generated_at: dt.datetime
    snapshot_at: dt.datetime
    total_in_kb: int = Field(ge=0)
    exported: int = Field(ge=0)
    limit: int | None = Field(
        default=None, description="null means the full knowledge base was exported."
    )
    note: str = (
        "A sample, selected round-robin across neighborhoods for representativeness. "
        "`total_in_kb` is the full row count; `make kb-stats` reports coverage."
    )
    restaurants: tuple[SampleRestaurant, ...] = ()


# ---------------------------------------------------------------------------
# The licence check
# ---------------------------------------------------------------------------


def _checked(blob: object, *, restaurant_id: str, field: str) -> Provenanced[Any]:
    """Re-validate one stored provenance record and refuse it if it may not be republished.

    Validation is through `Provenanced` itself rather than by reading `blob["source"]`, for
    two reasons: `extra="forbid"` turns a drifted storage shape into a loud failure here
    instead of a malformed deliverable, and `redistributable` stays the schema's single
    definition of the boundary rather than a second copy that can disagree with it.
    """
    try:
        value = Provenanced[Any].model_validate(blob)
    except ValidationError as exc:
        raise ValueError(
            f"{restaurant_id}.{field}: stored provenance does not match Provenanced[T]; "
            f"the export refuses to publish a record it cannot validate ({exc.error_count()} "
            "error(s))"
        ) from exc
    if not value.redistributable:
        raise NonRedistributableValueError(
            f"{restaurant_id}.{field} carries source={value.source!r}, which may not be "
            "redistributed. This value should never have been persisted — fix the ingest "
            "path that wrote it; the export will not strip it quietly."
        )
    return value


def _provenanced_fields(row: RestaurantRow) -> dict[str, Provenanced[Any]]:
    blob: Mapping[str, Any] = row.provenance or {}
    fields: dict[str, Provenanced[Any]] = {}
    for field in PROVENANCED_FIELDS:
        stored = blob.get(field)
        if stored is None:
            continue
        fields[field] = _checked(stored, restaurant_id=row.id, field=field)
    # Anything the build provenanced that this module does not know about is exported too,
    # under its own name: an unknown key is a field we are not reporting, and dropping it is
    # how provenance quietly stops being complete.
    for field, stored in sorted(blob.items()):
        if field in fields or stored is None:
            continue
        logger.warning("%s: provenance key %r is not in PROVENANCED_FIELDS", row.id, field)
        fields[field] = _checked(stored, restaurant_id=row.id, field=field)
    return fields


def _dietary(row: RestaurantRow) -> tuple[SampleDietarySupport, ...]:
    supports: list[SampleDietarySupport] = []
    for support in sorted(row.dietary, key=lambda d: d.kind):
        evidence = tuple(
            _checked(entry, restaurant_id=row.id, field=f"dietary[{support.kind}].evidence")
            for entry in (support.evidence or ())
        )
        supports.append(
            SampleDietarySupport(kind=support.kind, level=support.level, evidence=evidence)
        )
    return tuple(supports)


# ---------------------------------------------------------------------------
# Selection and document building
# ---------------------------------------------------------------------------


def select_rows(rows: Sequence[RestaurantRow], limit: int | None) -> list[RestaurantRow]:
    """Pick up to `limit` rows, spread across neighborhoods and deterministic.

    Round-robin over neighborhoods in slug order, taking rows within a neighborhood in the
    order given (`load_rows` orders by id). A sample taken off the top of an id-ordered table
    would come from one or two neighborhoods, and a reviewer would read it as the coverage
    story — the opposite of what the file is for.
    """
    if limit is None:
        return list(rows)
    if limit < 0:
        raise ValueError("limit must be non-negative, or None for the full export")

    buckets: dict[str, list[RestaurantRow]] = {}
    for row in rows:
        buckets.setdefault(row.neighborhood, []).append(row)

    picked: list[RestaurantRow] = []
    order = sorted(buckets)
    while len(picked) < limit and any(buckets[slug] for slug in order):
        for slug in order:
            if len(picked) >= limit:
                break
            if buckets[slug]:
                picked.append(buckets[slug].pop(0))
    return picked


def build_sample(
    rows: Sequence[RestaurantRow],
    *,
    snapshot_at: dt.datetime,
    generated_at: dt.datetime,
    total_in_kb: int | None = None,
    limit: int | None = DEFAULT_LIMIT,
) -> KbSample:
    """Build the exportable document from fetched rows.

    Pure and session-free so the licence check can be tested against detached
    `RestaurantRow` objects: the refusal is the behaviour that matters most here and it must
    be provable without a database standing between the test and the assertion.

    `limit` of 0 and `None` both mean "export everything"; 0 is what the CLI passes for
    `--limit 0`.
    """
    for when, label in ((snapshot_at, "snapshot_at"), (generated_at, "generated_at")):
        if when.tzinfo is None:
            raise ValueError(f"{label} must be timezone-aware")

    effective = limit or None
    selected = select_rows(rows, effective)

    exported: list[SampleRestaurant] = []
    for row in selected:
        fields = _provenanced_fields(row)
        menu = fields.get("menu_text")
        menu_chars: int | None = None
        truncated = False
        if menu is not None and isinstance(menu.value, str):
            menu_chars = len(menu.value)
            if menu_chars > MENU_TEXT_SAMPLE_CHARS:
                truncated = True
                fields["menu_text"] = menu.model_copy(
                    update={"value": menu.value[:MENU_TEXT_SAMPLE_CHARS]}
                )

        exported.append(
            SampleRestaurant(
                id=row.id,
                name=row.name,
                neighborhood=row.neighborhood,
                coverage_tier=row.coverage_tier,
                address=row.address,
                lat=row.lat,
                lon=row.lon,
                cuisines=tuple(row.cuisines or ()),
                style_tags=tuple(row.style_tags or ()),
                osm_url=(
                    f"https://www.openstreetmap.org/{row.osm_type}/{row.osm_id}"
                    if row.osm_type and row.osm_id
                    else None
                ),
                fields=fields,
                dietary=_dietary(row),
                has_embedding=bool(row.embedding is not None and len(row.embedding) > 0),
                menu_text_truncated=truncated,
                menu_text_chars=menu_chars,
                built_at=row.built_at,
            )
        )

    return KbSample(
        generated_at=generated_at,
        snapshot_at=snapshot_at,
        total_in_kb=len(rows) if total_in_kb is None else total_in_kb,
        exported=len(exported),
        limit=effective,
        restaurants=tuple(exported),
    )


def write_sample(sample: KbSample, path: pathlib.Path = DEFAULT_OUTPUT_PATH) -> pathlib.Path:
    """Write the document, formatted for review and for a readable diff.

    Indented and newline-terminated because this file is committed and will be read in a pull
    request. Keys are *not* sorted: the model's field order puts the licence and the counts
    first, which is the order a reader needs them in.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(sample.model_dump(mode="json"), indent=2, ensure_ascii=False)
    path.write_text(payload + "\n", encoding="utf-8")
    logger.info("wrote %d of %d restaurants to %s", sample.exported, sample.total_in_kb, path)
    return path


async def export_sample(
    session: AsyncSession,
    *,
    limit: int | None = DEFAULT_LIMIT,
    now: dt.datetime | None = None,
) -> KbSample:
    """Read the KB and build the document. Writes nothing to the database."""
    rows = await load_rows(session)
    snapshot = await resolve_snapshot(session, rows)
    return build_sample(
        rows,
        snapshot_at=snapshot.snapshot_at,
        generated_at=now or dt.datetime.now(dt.UTC),
        limit=limit,
    )


async def _run(limit: int | None, path: pathlib.Path) -> KbSample:
    # A read-only session rather than `session_scope`: the export has nothing to commit, and
    # a deliverable-producing command should not be able to modify the data it describes.
    async with get_sessionmaker()() as session:
        sample = await export_sample(session, limit=limit)
    write_sample(sample, path)
    return sample


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export the KB as redistributable JSON with provenance per field."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Restaurants to export, spread across neighborhoods (default {DEFAULT_LIMIT}). "
        "0 exports the whole knowledge base.",
    )
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUTPUT_PATH)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        sample = asyncio.run(_run(args.limit, args.out))
    except NonRedistributableValueError as exc:
        # Deliberately loud, deliberately fatal, and given its own exit code: a licence
        # refusal is a different event from a database being down, and a CI step should be
        # able to tell them apart. No file is written.
        logger.error("export refused: %s", exc)
        return 2
    except Exception as exc:
        logger.error("kb sample export failed: %s: %s", type(exc).__name__, exc)
        return 1
    print(
        json.dumps(
            {
                "path": str(args.out),
                "exported": sample.exported,
                "total_in_kb": sample.total_in_kb,
                "snapshot_at": sample.snapshot_at.isoformat(),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
