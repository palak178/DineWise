"""`make kb-stats` — coverage reporting that is allowed to look bad.

This module exists to answer, in numbers a reviewer can check, the question the brief asks of
the data: how much ground does the knowledge base actually cover, and what did the mandatory
verifiable-contact rule cost? The honest answer for several fields is "almost none", and the
whole point of the module is that it says so.

**A fill rate of 0.0 is printed, not omitted.** Every field in `FILL_RATE_FIELDS` appears in
the report whether or not any row carries it, and every dietary axis appears with its count at
each evidence level whether or not any restaurant evidences it. A stats module that drops a
zero is worse than no stats module at all: it converts "we never collected this" into "we did
not mention this", and the reader has no way to tell the two apart. The same reasoning applies
to the neighborhoods — a *target* neighborhood that ended up with no rows is reported at zero
rather than being quietly absent from the group-by, because its absence is the finding.

Three further decisions worth recording:

1. **The numbers are measured from the rows, not read back from the snapshot.**
   `kb_snapshots.field_fill_rates` records what a build *claimed* at the time it ran;
   this module recomputes from `restaurants` as it stands now. When the two disagree,
   something has changed the table since the build, and that is exactly the disagreement a
   coverage report should be able to expose rather than inherit.

2. **Counting happens in Python over fetched rows, not in SQL.** The KB is ~150 rows, so
   loading them costs nothing, and it removes a class of bug that bit this project once
   already: `hours` stored as the JSONB scalar `null` makes `hours IS NULL` false, so a SQL
   `COUNT(*) WHERE hours IS NOT NULL` once reported a 100% hours fill rate over rows with no
   usable hours. Both SQL NULL and JSONB `null` arrive in Python as `None`, so the Python
   predicate cannot make that mistake.

3. **`collect_stats` returns `dinewise.schemas.KBStats` exactly.** It is the frozen contract
   `GET /api/kb/stats` serves, so this module adds no fields to it. The breakdowns the
   contract does not carry — the snapshot's row id, and dietary counts at the `likely` and
   `unknown` levels — are collected separately as `DietaryEvidence`/`SnapshotRef` and printed
   by `make kb-stats`. They are deliberately *not* smuggled into `KBStats`.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import sys
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from dinewise.db.engine import get_sessionmaker
from dinewise.db.models import KBSnapshotRow, RestaurantRow
from dinewise.neighborhoods import load_neighborhood_config
from dinewise.schemas import CoverageTier, DietKind, EvidenceLevel, KBStats

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "FILL_RATE_FIELDS",
    "DietaryEvidence",
    "EmptyKnowledgeBaseError",
    "SnapshotRef",
    "collect_stats",
    "counts_by_neighborhood",
    "coverage_tier_by_neighborhood",
    "dietary_evidence",
    "field_fill_rates",
    "load_rows",
    "main",
    "render",
    "resolve_snapshot",
    "summarize",
]


FILL_RATE_FIELDS: Final[tuple[str, ...]] = (
    # The two the brief makes mandatory come first, because they are the two a reviewer will
    # check by hand. They are 1.0 by construction (NOT NULL in the database and required in
    # `schemas.Restaurant`) and are still measured rather than asserted — a report that
    # hard-codes its own invariants cannot detect their violation.
    "website",
    "phone",
    "address",
    "hours",
    "menu_text",
    "price_band",
    "rating",
    "accepts_large_parties",
    "reservation_url",
    "embedding",
)
"""Every field whose presence is reported. Adding a nullable column to `RestaurantRow`
without adding it here is how a coverage gap becomes invisible, so the test suite asserts
this tuple against the model's nullable columns."""


class EmptyKnowledgeBaseError(RuntimeError):
    """There is no KB to report on: no snapshot row and no restaurants.

    Raised rather than returning a `KBStats` with an invented `snapshot_at`, because the
    contract has no nullable snapshot time and inventing one would make "nothing has ever
    been built here" indistinguishable from "a build produced nothing".
    """


class SnapshotRef(BaseModel):
    """Which build the numbers belong to.

    Separate from `KBStats` because the contract carries `snapshot_at` but not the row id,
    and an eval result that cites "snapshot 7" needs the id. `from_rows` is true when no
    snapshot row existed and the time was taken from the rows themselves, so a report can
    never imply a stamped build that does not exist.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: int | None = None
    snapshot_at: dt.datetime
    from_rows: bool = False
    source_notes: str | None = Field(
        default=None,
        description="The build's own account of what it kept and dropped, written by "
        "`kb.build`. Carried through and printed verbatim because the drop counts behind the "
        "mandatory-contact rule exist only at build time — `kb/sources/osm.py` says "
        "`make kb-stats` publishes them, and this is where that promise is kept.",
    )


class DietaryEvidence(BaseModel):
    """Dietary support counts at every level of the evidence ladder.

    `KBStats.dietary_verified_counts` carries only the `verified` tier, which is the tier
    that may answer an allergy. That is the right thing for the HTTP contract and the wrong
    thing for a coverage report: "zero verified gluten-free statements" and "zero verified
    but forty inferred" describe very different knowledge bases, and only one of them
    suggests the crawl is working at all.

    Every `DietKind` × `EvidenceLevel` cell is present, including the zeros.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    by_kind_and_level: dict[str, dict[str, int]] = Field(
        default_factory=dict, description="Diet kind -> evidence level -> number of rows."
    )
    by_level: dict[str, int] = Field(
        default_factory=dict, description="Evidence level -> number of rows, across all axes."
    )
    restaurants_with_verified: int = Field(
        default=0,
        ge=0,
        description="Distinct restaurants carrying at least one verified statement. The "
        "number that matters for the product: it is the ceiling on how many allergy "
        "questions the KB alone can answer.",
    )


# ---------------------------------------------------------------------------
# Pure measurement over fetched rows
# ---------------------------------------------------------------------------


def _is_filled(row: RestaurantRow, field: str) -> bool:
    """Whether this row actually carries `field`.

    `None` is absent, and so are a blank string and an empty array or object: a zero-length
    embedding or an empty address string is an absence wearing a value's clothes, and
    counting it as coverage is the specific dishonesty this module exists to avoid. Anything
    else is present — notably `False` and `0.0`, which are real answers and must not be
    collapsed into "missing" by a truthiness test.
    """
    value = getattr(row, field)
    if value is None:
        return False
    if isinstance(value, str | list | dict):
        return bool(value)
    return True


def field_fill_rates(rows: Sequence[RestaurantRow]) -> dict[str, float]:
    """Fraction of rows carrying each field in `FILL_RATE_FIELDS`, in that order.

    Every field is present in the result even when the rate is 0.0, and with no rows at all
    every field reports 0.0 rather than being dropped. Zero rows makes the ratio vacuous
    rather than zero, so `render` states the row count beside the table and the reader can
    see which of the two they are looking at; a missing key would give them nothing.
    """
    total = len(rows)
    if not total:
        return dict.fromkeys(FILL_RATE_FIELDS, 0.0)
    return {
        field: round(sum(1 for row in rows if _is_filled(row, field)) / total, 4)
        for field in FILL_RATE_FIELDS
    }


def counts_by_neighborhood(
    rows: Sequence[RestaurantRow], targets: Sequence[str] = ()
) -> dict[str, int]:
    """Rows per neighborhood, including targets that kept none.

    `targets` is the configured neighborhood list. A target with no rows is reported at zero
    instead of being absent, because "we aimed at the Mission and got nothing" is a coverage
    finding and a group-by cannot express it. Neighborhoods present in the data but not in
    the config are still reported — that disagreement is a build bug worth seeing.
    """
    counts: dict[str, int] = dict.fromkeys(targets, 0)
    for row in rows:
        counts[row.neighborhood] = counts.get(row.neighborhood, 0) + 1
    return counts


def coverage_tier_by_neighborhood(
    rows: Sequence[RestaurantRow], targets: Sequence[str] = ()
) -> dict[str, str]:
    """Per-neighborhood coverage tier, as stored on the rows.

    `coverage_tier` is a per-row copy of a per-neighborhood fact, so in a coherent build every
    row in a neighborhood agrees. When they disagree the neighborhood is reported as `thin`
    and the disagreement is logged: understating coverage sends the agent to live web search,
    while overstating it suppresses the escalation, so the safe direction is not symmetric.
    A target neighborhood with no rows is `thin` for the same reason — no rows is the thinnest
    coverage there is.
    """
    tiers: dict[str, set[str]] = {slug: set() for slug in targets}
    for row in rows:
        tiers.setdefault(row.neighborhood, set()).add(row.coverage_tier)

    resolved: dict[str, str] = {}
    for slug, observed in tiers.items():
        if len(observed) > 1:
            logger.warning(
                "neighborhood %s carries mixed coverage tiers %s; reporting 'thin'",
                slug,
                sorted(observed),
            )
        resolved[slug] = next(iter(observed)) if len(observed) == 1 else CoverageTier.THIN.value
    return resolved


def dietary_evidence(rows: Sequence[RestaurantRow]) -> DietaryEvidence:
    """Dietary support counts for every axis at every evidence level, zeros included."""
    levels = [level.value for level in EvidenceLevel]
    by_kind_and_level: dict[str, dict[str, int]] = {
        kind.value: dict.fromkeys(levels, 0) for kind in DietKind
    }
    by_level: dict[str, int] = dict.fromkeys(levels, 0)
    with_verified = 0

    for row in rows:
        supports = list(row.dietary)
        if any(support.level == EvidenceLevel.VERIFIED.value for support in supports):
            with_verified += 1
        for support in supports:
            # A kind or level the enums do not know about is a storage-level violation of the
            # CHECK constraints rather than a stat; it is counted under its literal name so
            # the report shows it instead of silently discarding it.
            cell = by_kind_and_level.setdefault(support.kind, dict.fromkeys(levels, 0))
            cell[support.level] = cell.get(support.level, 0) + 1
            by_level[support.level] = by_level.get(support.level, 0) + 1

    return DietaryEvidence(
        by_kind_and_level=by_kind_and_level,
        by_level=by_level,
        restaurants_with_verified=with_verified,
    )


def summarize(
    rows: Sequence[RestaurantRow],
    *,
    snapshot_at: dt.datetime,
    snapshot_id: int | None = None,
    targets: Sequence[str] = (),
) -> KBStats:
    """Build the HTTP contract's stats object from fetched rows.

    Pure and session-free so the measurement can be tested against detached `RestaurantRow`
    objects without a database — the arithmetic is the part that can be wrong, and it should
    not need PostgreSQL to be checked.
    """
    if snapshot_at.tzinfo is None:
        raise ValueError("snapshot_at must be timezone-aware")
    evidence = dietary_evidence(rows)
    return KBStats(
        snapshot_at=snapshot_at,
        snapshot_id=snapshot_id,
        total_restaurants=len(rows),
        by_neighborhood=counts_by_neighborhood(rows, targets),
        coverage_tier=coverage_tier_by_neighborhood(rows, targets),
        field_fill_rates=field_fill_rates(rows),
        # Every diet kind, zeros included - deliberately wider than the identically-named
        # `kb_snapshots.dietary_verified_counts`, which the build writes with only the kinds
        # it found. An axis with no verified statement anywhere in San Francisco's KB is the
        # single most important number on this report for someone with an allergy, and
        # omitting the key is how it stops being visible.
        dietary_verified_counts={
            kind: cells[EvidenceLevel.VERIFIED.value]
            for kind, cells in evidence.by_kind_and_level.items()
        },
        dietary_counts_by_level=dict(evidence.by_level),
    )


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------


async def load_rows(session: AsyncSession) -> list[RestaurantRow]:
    """Every restaurant with its dietary rows, ordered for a reproducible report.

    One query for a ~150-row table, with the dietary rows eager-loaded by the relationship's
    `selectin` strategy. Ordered by id so two runs over an unchanged KB render byte-identical
    output; a report whose row order wanders is a report nobody can diff.
    """
    result = await session.execute(select(RestaurantRow).order_by(RestaurantRow.id))
    return list(result.scalars().unique().all())


async def resolve_snapshot(session: AsyncSession, rows: Sequence[RestaurantRow]) -> SnapshotRef:
    """Which build these rows belong to.

    Prefers the active `kb_snapshots` row, because that is the version an eval result cites.
    Falls back to the newest `built_at` on the rows themselves when no snapshot has been
    stamped — rows can exist without a snapshot (a seed load, or a build that failed before
    its final step), and reporting their real build time is more useful than refusing. The
    fallback is flagged rather than disguised.
    """
    snapshot = (
        (
            await session.execute(
                select(KBSnapshotRow)
                .where(KBSnapshotRow.is_active)
                .order_by(KBSnapshotRow.snapshot_at.desc())
            )
        )
        .scalars()
        .first()
    )
    if snapshot is not None:
        return SnapshotRef(
            snapshot_id=int(snapshot.id),
            snapshot_at=snapshot.snapshot_at,
            source_notes=snapshot.source_notes,
        )

    built = [row.built_at for row in rows if row.built_at is not None]
    if not built:
        raise EmptyKnowledgeBaseError(
            "no active kb_snapshots row and no restaurants: nothing has been built here. "
            "Run `make kb` (or `make db-seed` for the committed snapshot) first."
        )
    logger.warning("no active kb_snapshots row; dating the report from the rows' built_at")
    return SnapshotRef(snapshot_at=max(built), from_rows=True)


async def collect_stats(session: AsyncSession) -> KBStats:
    """Measure the knowledge base as it currently stands.

    This is what `GET /api/kb/stats` serves, which is why it returns the frozen contract model
    and nothing wider: the endpoint, `make kb-stats` and any eval result that cites coverage
    all have to be describing the same object, or "coverage" means three things.
    """
    rows = await load_rows(session)
    snapshot = await resolve_snapshot(session, rows)
    return summarize(
        rows,
        snapshot_at=snapshot.snapshot_at,
        snapshot_id=snapshot.snapshot_id,
        targets=load_neighborhood_config().slugs,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]], *, right: Sequence[int]) -> str:
    """Fixed-width table. `right` lists the column indexes to right-align (the numbers)."""
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows)) if rows else len(headers[i])
        for i in range(len(headers))
    ]

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if i in right else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        ).rstrip()

    out = [line(headers), "  ".join("-" * w for w in widths)]
    out.extend(line(row) for row in rows)
    return "\n".join(out)


def _pct(rate: float) -> str:
    return f"{100 * rate:.1f}%"


def render(
    stats: KBStats,
    *,
    snapshot: SnapshotRef | None = None,
    dietary: DietaryEvidence | None = None,
) -> str:
    """Render the coverage report `make kb-stats` prints.

    Takes the contract model so the printed table and the API response cannot drift apart.
    `snapshot` and `dietary` carry the two things the contract does not — the snapshot row id
    and the `likely`/`unknown` tiers — and are optional so a caller holding only a `KBStats`
    (the API, say) can still render it.

    Deliberately plain text with no colour and no truncation: this output gets pasted into
    `VERIFICATION_STATUS.md` as evidence, and evidence should survive a copy-paste.
    """
    total = stats.total_restaurants
    head = f"snapshot_at {stats.snapshot_at.isoformat()}"
    if snapshot is not None and snapshot.snapshot_id is not None:
        head = f"snapshot #{snapshot.snapshot_id} · {head}"
    if snapshot is not None and snapshot.from_rows:
        head += " (no snapshot row; dated from the rows' built_at)"

    parts = [
        "DineWise knowledge base — coverage as measured",
        head,
        f"{total} restaurant row(s)",
        "",
        "Neighborhoods",
        _table(
            ("neighborhood", "rows", "tier"),
            [
                (slug, str(count), stats.coverage_tier.get(slug, "unknown"))
                for slug, count in sorted(stats.by_neighborhood.items())
            ],
            right=(1,),
        ),
        "",
        f"Field fill rates (n = {total})",
        _table(
            ("field", "fill rate"),
            # Report order follows FILL_RATE_FIELDS, with anything unexpected appended rather
            # than dropped, so an unknown key is visible instead of silently filtered out.
            [
                (field, _pct(stats.field_fill_rates[field]))
                for field in FILL_RATE_FIELDS
                if field in stats.field_fill_rates
            ]
            + [
                (field, _pct(rate))
                for field, rate in sorted(stats.field_fill_rates.items())
                if field not in FILL_RATE_FIELDS
            ],
            right=(1,),
        ),
        "",
    ]

    if dietary is None:
        parts += [
            "Dietary support, verified tier only",
            _table(
                ("diet kind", "verified"),
                [(kind, str(n)) for kind, n in sorted(stats.dietary_verified_counts.items())]
                or [("(none)", "0")],
                right=(1,),
            ),
        ]
    else:
        parts += [
            "Dietary support by evidence level",
            _table(
                ("diet kind", *(level.value for level in EvidenceLevel)),
                [
                    (kind, *(str(cells.get(level.value, 0)) for level in EvidenceLevel))
                    for kind, cells in sorted(dietary.by_kind_and_level.items())
                ],
                right=tuple(range(1, len(EvidenceLevel) + 1)),
            ),
            "",
            f"{dietary.restaurants_with_verified} of {total} restaurant(s) carry at least one "
            "verified first-party statement.",
            "Only the verified tier may answer an allergy; `likely` and `unknown` never can.",
        ]

    if snapshot is not None and snapshot.source_notes:
        # The cost of the mandatory-contact rule, in the build's own words. Those counts exist
        # only while the build is running, so printing them here is the only place a reviewer
        # can see what the rule dropped without re-running the ingest.
        parts += ["", "Source notes (from the build)", snapshot.source_notes]

    parts += [
        "",
        "Every field and every dietary axis above is reported as measured, including the",
        "zeros. A 0.0 here means we did not collect it, not that it does not exist.",
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def _run(json_out: bool) -> str:
    async with get_sessionmaker()() as session:
        rows = await load_rows(session)
        snapshot = await resolve_snapshot(session, rows)
        stats = summarize(
            rows, snapshot_at=snapshot.snapshot_at, targets=load_neighborhood_config().slugs
        )
        dietary = dietary_evidence(rows)
    if json_out:
        payload = {
            "snapshot": snapshot.model_dump(mode="json"),
            "stats": stats.model_dump(mode="json"),
            "dietary_by_level": dietary.model_dump(mode="json"),
        }
        return json.dumps(payload, indent=2, sort_keys=True)
    return render(stats, snapshot=snapshot, dietary=dietary)


def main() -> int:
    parser = argparse.ArgumentParser(description="Print knowledge-base coverage as measured.")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full report as JSON, including the levels the HTTP contract omits.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        print(asyncio.run(_run(args.json)))
    except EmptyKnowledgeBaseError as exc:
        # Not a crash and not a zero-filled table pretending to be a measurement: there is
        # nothing to measure, and saying so is the whole answer.
        logger.error("%s", exc)
        return 1
    except Exception as exc:
        # Broad, like `kb/build.py`'s: an unreachable database is the common case here and a
        # one-line reason reads better from `make kb-stats` than an asyncpg traceback. The
        # non-zero exit is what the caller acts on either way.
        logger.error("kb stats failed: %s: %s", type(exc).__name__, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
