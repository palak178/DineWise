"""Which stored fields have gone stale, and re-crawl only those.

The brief asks how the knowledge base stays accurate "as menus and hours change". The answer
has two halves and this module is the second one.

The first half is already elsewhere and is the half that protects a diner: at query time,
`retrieval.search` ages each candidate's hours against the request's clock and raises an
`HOURS_STALE` gap past `HOURS_TTL_DAYS`, which forces the run to the live web. Staleness
therefore cannot silently reach an answer even if nobody ever runs this module - a product
that depended on a cron job having run is a product that lies after the cron job breaks.

This half is the maintenance loop: find rows whose fields have aged past their TTL and
re-fetch *only those*, rather than re-crawling 121 sites to discover that three changed.

**Per-field TTLs, and why they differ.** The cost of keeping a field accurate is one HTTP
request to someone else's server; the cost of it being wrong is what varies, and so does how
fast it actually changes:

| field | TTL | why |
|---|---|---|
| `hours` | 7 days | Changes most often and is the field most likely to send a group to a locked door. Also the only TTL enforced at query time. |
| `menu_text` | 30 days | Menus turn over seasonally. Wrong menu text costs a poor recommendation, not a wasted journey - and it only ever feeds ranking, never a safety claim. |
| `website`, `phone` | 90 days | Rarely change, and both are mandatory for every stored row, so a row that lost one is dropped rather than refreshed. |
| `lat`, `lon` | never | A building does not move. Re-fetching coordinates would spend requests to confirm a constant. |

Dietary statements have no TTL of their own: they are extracted from the same fetch as
`menu_text` and ride its 30-day cycle. That is deliberate rather than an omission - an allergy
is never answered from stored evidence alone anyway, so a stale dietary statement cannot
become a safety claim without a live check first.

**What it will not do.** It reports and re-crawls; it does not write to the database. The
crawl lands in the enrichment snapshot and `make kb` rebuilds from there, so a refresh cannot
change the evidence underneath an eval run that is already in progress. `--dry-run` reports
the work without making a single request, which is what you want before pointing it at
someone else's server.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import pathlib
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from dinewise.db.engine import session_scope
from dinewise.db.models import RestaurantRow
from dinewise.kb.enrich import (
    DEFAULT_ENRICHMENT_PATH,
    enrich_restaurants,
    load_enrichment,
    save_enrichment,
)
from dinewise.retrieval.search import HOURS_TTL_DAYS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.schemas.restaurant import Restaurant

logger = logging.getLogger(__name__)

__all__ = [
    "FIELD_TTL_DAYS",
    "FieldStaleness",
    "RefreshPlan",
    "main",
    "plan_refresh",
    "run_refresh",
]

#: Days before a field is treated as stale. A field absent from this table is never refreshed;
#: `hours` deliberately reads its TTL from the retrieval layer rather than restating it, because
#: two copies of that number would eventually disagree and the query-time one is the one a
#: diner feels.
FIELD_TTL_DAYS: Final[dict[str, int]] = {
    "hours": HOURS_TTL_DAYS,
    "menu_text": 30,
    "website": 90,
    "phone": 90,
}

#: Fields re-fetched by crawling the restaurant's own site. `website` and `phone` are not here:
#: they come from OSM and are mandatory, so a row that lost one is dropped by `make kb` rather
#: than patched by a refresh. They are still reported, because knowing they have aged past 90
#: days is the point of reporting.
CRAWLABLE: Final[frozenset[str]] = frozenset({"hours", "menu_text"})


class FieldStaleness(BaseModel):
    """One field of one restaurant, measured against its TTL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    restaurant_id: str
    name: str
    website: str
    field: str
    fetched_at: dt.datetime | None = Field(
        default=None, description="None means the field has no provenance timestamp at all."
    )
    age_days: float | None = None
    ttl_days: int

    @property
    def stale(self) -> bool:
        """A field with no timestamp counts as stale.

        The asymmetry is deliberate and matches the rest of the system: when in doubt, treat
        the evidence as weaker than it looks. A field nobody can date is a field nobody can
        vouch for, and re-fetching one page is cheaper than being wrong about closing time.
        """
        return self.age_days is None or self.age_days > self.ttl_days


class RefreshPlan(BaseModel):
    """What is stale, and which restaurants a crawl would actually visit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    computed_at: dt.datetime
    rows_examined: int = 0
    findings: tuple[FieldStaleness, ...] = ()

    @property
    def stale(self) -> tuple[FieldStaleness, ...]:
        return tuple(f for f in self.findings if f.stale)

    @property
    def crawl_ids(self) -> tuple[str, ...]:
        """Restaurants worth a request: those with a stale field a crawl could actually fix.

        One visit per restaurant, not per field. Hours and menu text come off the same pages,
        so splitting them would double the requests to fix one site.
        """
        return tuple(
            dict.fromkeys(f.restaurant_id for f in self.stale if f.field in CRAWLABLE)
        )

    def by_field(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for finding in self.stale:
            counts[finding.field] = counts.get(finding.field, 0) + 1
        return dict(sorted(counts.items()))

    def render(self) -> str:
        lines = [
            f"knowledge base: {self.rows_examined} restaurant(s) examined at "
            f"{self.computed_at.isoformat()}",
            "",
        ]
        if not self.stale:
            lines.append("every field is inside its TTL; nothing to re-crawl.")
            return "\n".join(lines)

        lines.append("stale fields by kind:")
        for field, count in self.by_field().items():
            ttl = FIELD_TTL_DAYS[field]
            fixable = " (re-crawlable)" if field in CRAWLABLE else " (not re-crawlable here)"
            lines.append(f"  {field:<12} {count:>4}  TTL {ttl}d{fixable}")
        lines.append("")
        lines.append(f"restaurants a crawl would visit: {len(self.crawl_ids)}")
        oldest = sorted(
            (f for f in self.stale if f.age_days is not None),
            key=lambda f: f.age_days or 0.0,
            reverse=True,
        )[:10]
        if oldest:
            lines.append("")
            lines.append("oldest stale fields:")
            for finding in oldest:
                lines.append(
                    f"  {finding.age_days:>7.1f}d  {finding.field:<10} {finding.name}"
                )
        undated = [f for f in self.stale if f.age_days is None]
        if undated:
            lines.append("")
            lines.append(
                f"{len(undated)} field(s) carry no fetch timestamp and are treated as stale"
            )
        return "\n".join(lines)


def _provenance_fetched_at(provenance: dict[str, Any], field: str) -> dt.datetime | None:
    """Read one field's fetch time out of the stored provenance blob.

    Returns None rather than raising on anything unexpected. This runs over data written by
    an older build of this code as readily as by the current one, and a maintenance report
    that crashes on one malformed row tells you less than one that calls that row stale.
    """
    entry = provenance.get(field)
    if not isinstance(entry, dict):
        return None
    raw = entry.get("fetched_at")
    if not isinstance(raw, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.UTC)


def _fetched_at_for(row: RestaurantRow, field: str) -> dt.datetime | None:
    """`hours` has its own indexed column; everything else lives in the provenance blob.

    The column exists so the stale-hours query is an index scan rather than a JSONB walk, and
    it is preferred here so this module and that query cannot disagree about one row.
    """
    if field == "hours":
        return row.hours_fetched_at
    return _provenance_fetched_at(row.provenance or {}, field)


def plan_refresh(rows: Sequence[RestaurantRow], *, now: dt.datetime) -> RefreshPlan:
    """Measure every TTL-bearing field of every row. Pure, so it is testable without a crawl."""
    findings: list[FieldStaleness] = []
    for row in rows:
        for field, ttl in FIELD_TTL_DAYS.items():
            # A field that holds nothing is not stale, it is absent, and absence is reported
            # by `make kb-stats` as a fill rate. Refreshing it would be a fresh crawl dressed
            # up as maintenance.
            if field == "hours":
                present = row.hours is not None
            else:
                present = getattr(row, field, None) is not None
            if not present:
                continue
            fetched_at = _fetched_at_for(row, field)
            age = None if fetched_at is None else (now - fetched_at).total_seconds() / 86400.0
            findings.append(
                FieldStaleness(
                    restaurant_id=row.id,
                    name=row.name,
                    website=row.website,
                    field=field,
                    fetched_at=fetched_at,
                    age_days=None if age is None else round(age, 3),
                    ttl_days=ttl,
                )
            )
    return RefreshPlan(computed_at=now, rows_examined=len(rows), findings=tuple(findings))


async def load_refresh_plan(session: AsyncSession, *, now: dt.datetime | None = None) -> RefreshPlan:
    rows = list((await session.execute(select(RestaurantRow).order_by(RestaurantRow.id))).scalars())
    return plan_refresh(rows, now=now or dt.datetime.now(dt.UTC))


def _restaurants_from_raw() -> list[Restaurant]:
    """The normalised restaurant set, rebuilt from the committed raw OSM snapshot."""
    from dinewise.kb.build import DEFAULT_RAW_PATH, load_raw_snapshot
    from dinewise.kb.normalize import normalize_records
    from dinewise.kb.sources.osm import build_osm_records, load_ingest_config

    config = load_ingest_config()
    elements, fetched_at = load_raw_snapshot(DEFAULT_RAW_PATH)
    records, _ = build_osm_records(elements, config, fetched_at=fetched_at)
    restaurants, _ = normalize_records(records, config, built_at=fetched_at)
    return list(restaurants)


async def run_refresh(
    *,
    dry_run: bool = True,
    limit: int | None = None,
    max_pages: int = 5,
    enrichment_path: pathlib.Path = DEFAULT_ENRICHMENT_PATH,
) -> dict[str, Any]:
    """Report what is stale and, unless `dry_run`, re-crawl the restaurants worth visiting.

    `dry_run` defaults to **True**. This is the one entry point in the project that makes
    outbound requests to other people's servers on the strength of a database query, and a
    tool like that should need to be asked twice.
    """
    async with session_scope() as session:
        plan = await load_refresh_plan(session)

    print(plan.render())

    ids = plan.crawl_ids[:limit] if limit else plan.crawl_ids
    summary: dict[str, Any] = {
        "computed_at": plan.computed_at.isoformat(),
        "rows_examined": plan.rows_examined,
        "stale_by_field": plan.by_field(),
        "crawl_candidates": len(plan.crawl_ids),
        "crawled": 0,
        "dry_run": dry_run,
    }
    if dry_run:
        summary["note"] = "no request was made; re-run with --no-dry-run to crawl"
        return summary
    if not ids:
        return summary

    # `Restaurant` objects are built from the raw OSM snapshot by the same two functions
    # `make kb` and `python -m dinewise.kb.enrich` use, rather than reconstructed from the
    # database rows. A second row-to-Restaurant path would be a second place for the
    # normalisation rules to live, and the one that ran less often would be the wrong one.
    targets = [r for r in _restaurants_from_raw() if r.id in set(ids)]
    missing = set(ids) - {r.id for r in targets}
    if missing:
        # The database holds a row the raw snapshot does not. Reported rather than skipped
        # quietly: it means the snapshot and the database have diverged, which is a build
        # problem, not a freshness one.
        logger.warning(
            "refresh: %d stale id(s) are not in the raw snapshot and cannot be re-crawled: %s",
            len(missing),
            sorted(missing),
        )
        summary["not_in_raw_snapshot"] = sorted(missing)

    extractions, report = await enrich_restaurants(targets, max_pages=max_pages)
    merged = load_enrichment(enrichment_path) if enrichment_path.exists() else {}
    # Merged, never replaced. The snapshot is an input to `make kb`, and a partial refresh
    # that overwrote it would silently drop the evidence for every restaurant it did not
    # visit while still looking like a successful run.
    merged.update(extractions)
    save_enrichment(merged, enrichment_path)

    summary["crawled"] = len(targets)
    summary["enrichment"] = report.model_dump(mode="json")
    summary["next_step"] = "run `make kb` to rebuild the knowledge base from the refreshed crawl"
    return summary


async def _amain(args: Any) -> int:
    summary = await run_refresh(
        dry_run=args.dry_run,
        limit=args.limit,
        max_pages=args.max_pages,
    )
    print()
    print(json.dumps(summary, indent=2, default=str))
    return 0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Report and re-crawl fields past their TTL.")
    parser.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="actually crawl. Without it, the stale set is reported and nothing is fetched.",
    )
    parser.add_argument("--limit", type=int, default=None, help="crawl at most N restaurants")
    parser.add_argument("--max-pages", type=int, default=5, help="pages per restaurant")
    parser.set_defaults(dry_run=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
