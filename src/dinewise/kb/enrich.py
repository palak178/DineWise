"""Fetch each restaurant's own website and extract what it states.

This is where `EvidenceLevel.VERIFIED` can first be earned. It is also the step with real
obligations to other people's servers, so the posture is written down rather than implied:

- `robots.txt` is honoured and **fails closed** - a 5xx or a timeout from robots.txt means
  "do not fetch", not "assume allowed".
- One request at a time per host, with a minimum delay between them, under a global
  concurrency cap. 121 restaurants is not a crawl, and it should not look like one.
- The user agent identifies the project and says what it is for.
- Pages are cached on disk, so a re-run of the extractor costs nobody a request.
- At most five pages per restaurant, ranked by how likely they are to carry an allergen or
  menu statement. There is no spidering.

What it refuses to do: fill a gap by guessing. A site that is unreachable, robots-disallowed,
or silent about allergens leaves the row exactly as the OSM ingest left it - and the dietary
ladder turns that absence into "I cannot confirm, here is the number and the question", which
is the honest answer rather than a missing one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import pathlib
from collections.abc import Mapping  # runtime import: Pydantic resolves field annotations
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.kb.extract import extract_page, merge_pages
from dinewise.kb.sources.site import (
    FetchPolicy,
    SiteFetcher,
    discover_candidate_pages,
    max_age_for,
)
from dinewise.schemas import DietarySupport, EvidenceLevel

if TYPE_CHECKING:
    from collections.abc import Sequence

    from dinewise.kb.extract import ExtractedPage
    from dinewise.schemas import Restaurant

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_ENRICHMENT_PATH",
    "EnrichReport",
    "PageTally",
    "enrich_one",
    "enrich_restaurants",
    "load_enrichment",
    "save_enrichment",
]

DEFAULT_ENRICHMENT_PATH = pathlib.Path("data/raw/enrichment.json")
"""Where a crawl's extractions are saved so a rebuild can replay them.

The same reasoning as `kb/build.py`'s raw Overpass snapshot, and for a sharper reason here:
allergen statements are the safety-critical evidence in this system, and an eval result that
cites a KB version has to be reproducible from stored inputs. A rebuild that re-crawls can
silently disagree with the run being graded, because a restaurant may have edited its page in
between. Gitignored under `data/raw/`: it contains verbatim snippets of third-party pages.
"""


def save_enrichment(
    extractions: Mapping[str, ExtractedPage], path: pathlib.Path = DEFAULT_ENRICHMENT_PATH
) -> None:
    """Persist extractions by restaurant id."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "saved_at": dt.datetime.now(dt.UTC).isoformat(),
        "extractions": {
            rid: json.loads(page.model_dump_json()) for rid, page in extractions.items()
        },
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    logger.info("saved %d extraction(s) to %s", len(extractions), path)


def load_enrichment(
    path: pathlib.Path = DEFAULT_ENRICHMENT_PATH,
) -> dict[str, ExtractedPage]:
    """Replay a saved crawl. Raises if the file is absent, rather than returning nothing.

    An empty result and a missing file are different facts: the first says every site was
    unreachable, the second says nobody has crawled yet. Quietly conflating them would let a
    build report honest-looking zero dietary coverage when the real cause was a typo in a path.
    """
    from dinewise.kb.extract import ExtractedPage as _ExtractedPage

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or "extractions" not in payload:
        raise ValueError(f"{path}: not a saved enrichment snapshot")
    return {
        rid: _ExtractedPage.model_validate(blob) for rid, blob in payload["extractions"].items()
    }


class EnrichReport(BaseModel):
    """What the pass achieved and, more usefully, what it did not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attempted: int = 0
    reachable: int = 0
    unreachable: int = 0
    robots_disallowed: int = 0
    #: Pages, not restaurants. Both of these were wrong until a re-extraction run: `pages_fetched`
    #: was incremented once per reachable restaurant, so it silently equalled `reachable`, and
    #: `pages_from_cache` was never incremented at all and so always read zero. A reported zero
    #: is a claim - it says the cache served nothing - and I drew that wrong conclusion from it
    #: once before checking the code. A metric nobody computes is worse than a metric nobody has.
    pages_fetched: int = 0
    pages_from_cache: int = 0
    with_dietary: int = 0
    with_menu_text: int = 0
    with_hours_lines: int = 0
    dietary_by_level: Mapping[str, int] = Field(default_factory=dict)
    skipped_reasons: Mapping[str, int] = Field(default_factory=dict)

    @property
    def dietary_coverage(self) -> float:
        return round(self.with_dietary / self.attempted, 4) if self.attempted else 0.0


class PageTally(BaseModel):
    """How many pages one restaurant cost, split by where they came from.

    Separate from `EnrichReport` because this is per-restaurant and that is per-run, and
    because the distinction between a network fetch and a cache hit is the thing that tells you
    whether a re-extraction actually re-crawled 121 restaurant websites or merely re-read what
    was already on disk. That question has a politeness answer attached, not only a speed one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    fetched: int = 0
    from_cache: int = 0

    @property
    def total(self) -> int:
        return self.fetched + self.from_cache


async def enrich_one(
    restaurant: Restaurant,
    fetcher: SiteFetcher,
    *,
    max_pages: int = 5,
    max_age: dt.timedelta | None = None,
) -> tuple[ExtractedPage | None, list[str], PageTally]:
    """Fetch and extract one restaurant. Returns (merged extraction, skip reasons, page tally).

    The landing page is fetched first and its links are used to find candidate sub-pages, so
    page discovery is driven by what the site actually publishes rather than by guessing at
    URL patterns like `/allergens`. Guessed URLs mostly produce 404s, which is noise for us
    and load for them.

    `max_age` is the cache freshness window, defaulting to the dietary TTL because allergen
    and menu pages are what this crawl is for. The first full crawl passed nothing and so
    bypassed the disk cache entirely, which meant every rebuild re-fetched all 121 sites - a
    few minutes of our time and an unnecessary request to every restaurant in the KB.
    """
    home = restaurant.website.value
    window = max_age if max_age is not None else max_age_for("dietary")
    skips: list[str] = []

    first = await fetcher.fetch(home, max_age=window)
    if first.skipped_reason is not None:
        return None, [first.skipped_reason], PageTally()
    if first.html is None or first.status != 200:
        return None, [f"status_{first.status}"], PageTally()

    pages = [first]
    base = first.final_url or home
    for url in discover_candidate_pages(first.html, base)[: max_pages - 1]:
        result = await fetcher.fetch(url, max_age=window)
        if result.skipped_reason is not None:
            skips.append(result.skipped_reason)
            continue
        if result.html is not None and result.status == 200:
            pages.append(result)

    cached = sum(1 for p in pages if p.from_cache)
    tally = PageTally(fetched=len(pages) - cached, from_cache=cached)
    extracted = [p for p in (extract_page(r) for r in pages) if p is not None]
    return merge_pages(extracted), skips, tally


async def enrich_restaurants(
    restaurants: Sequence[Restaurant],
    *,
    policy: FetchPolicy | None = None,
    max_pages: int = 5,
    max_age: dt.timedelta | None = None,
    progress_every: int = 10,
) -> tuple[dict[str, ExtractedPage], EnrichReport]:
    """Enrich a batch. Returns a map of restaurant id → extraction, plus the report.

    Restaurants are processed sequentially rather than fanned out. `SiteFetcher` already
    serialises per host, and 121 sites finish in a few minutes either way; the extra
    concurrency would buy little and makes the traffic pattern look far more aggressive than
    it is.
    """
    fetch_policy = policy or FetchPolicy()
    fetcher = SiteFetcher(policy=fetch_policy)

    results: dict[str, ExtractedPage] = {}
    reachable = unreachable = robots_blocked = 0
    with_dietary = with_menu = with_hours = 0
    levels: dict[str, int] = {}
    reasons: dict[str, int] = {}
    pages_fetched = pages_cached = 0

    try:
        for index, restaurant in enumerate(restaurants, start=1):
            try:
                extracted, skips, tally = await enrich_one(
                    restaurant, fetcher, max_pages=max_pages, max_age=max_age
                )
            except Exception as exc:
                # Logged with the id so it can be re-run individually, and counted rather
                # than swallowed. A silent failure here would look like "this restaurant
                # publishes nothing", which is a different claim entirely.
                #
                # `exc_info` is not optional here, learned the hard way: the first full crawl
                # reported six `UnicodeEncodeError`s with a character offset and no frame, and
                # the offset was consistent with four different theories about where it came
                # from. An exception type without a stack is a rumour.
                logger.warning(
                    "enrich: %s (%s) failed: %s: %s",
                    restaurant.id,
                    restaurant.website.value if restaurant.website else "no website",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                reasons[f"error_{type(exc).__name__}"] = (
                    reasons.get(f"error_{type(exc).__name__}", 0) + 1
                )
                unreachable += 1
                continue

            for reason in skips:
                reasons[reason] = reasons.get(reason, 0) + 1
                if "robots" in reason:
                    robots_blocked += 1

            pages_fetched += tally.fetched
            pages_cached += tally.from_cache

            if extracted is None:
                unreachable += 1
            else:
                reachable += 1
                results[restaurant.id] = extracted
                if extracted.dietary:
                    with_dietary += 1
                    for support in extracted.dietary:
                        levels[support.level.value] = levels.get(support.level.value, 0) + 1
                if extracted.menu_text:
                    with_menu += 1
                if extracted.hours_lines:
                    with_hours += 1

            if progress_every and index % progress_every == 0:
                logger.info(
                    "enrich: %d/%d done (%d reachable, %d with dietary evidence)",
                    index,
                    len(restaurants),
                    reachable,
                    with_dietary,
                )
    finally:
        await fetcher.aclose()

    report = EnrichReport(
        attempted=len(restaurants),
        reachable=reachable,
        unreachable=unreachable,
        robots_disallowed=robots_blocked,
        pages_fetched=pages_fetched,
        pages_from_cache=pages_cached,
        with_dietary=with_dietary,
        with_menu_text=with_menu,
        with_hours_lines=with_hours,
        dietary_by_level=levels,
        skipped_reasons=reasons,
    )
    logger.info(
        "enrich: %d/%d reachable; %d have first-party dietary evidence (%s)",
        reachable,
        len(restaurants),
        with_dietary,
        levels,
    )
    return results, report


def _merge_contradictions(extracted: ExtractedPage) -> tuple[DietarySupport, ...]:
    """Fold `extracted.contradictions` into the dietary list as unsupported statements.

    This function exists because the chain was broken in the middle. `find_contradictions`
    computed refusals, `merge_pages` carried them, `safety.dietary.resolve_need` already knew
    how to turn one into `ConstraintStatus.FAILS` - and `apply_enrichment` wrote only
    `extracted.dietary`, so the refusal was dropped on the floor between the extractor and the
    database. The effect was that a restaurant whose own site says "we do not offer
    gluten-free bread" was stored, retrieved and rendered identically to one that had never
    been asked: both came back as "call to confirm".

    That is the wrong answer in a specific and avoidable way. "They have said no in writing"
    is worth telling a diner before they phone; "nobody knows" is worth the phone call.

    A positive statement wins where both exist for the same axis. A page that says both is
    usually a menu with a gluten-free section and a cross-contamination disclaimer, and the
    section is the more specific claim; the disclaimer is already handled by the extractor's
    hedge rules, which downgrade rather than negate.
    """
    if not extracted.contradictions:
        return extracted.dietary

    positive = {support.kind for support in extracted.dietary}
    refusals = tuple(
        DietarySupport(
            kind=kind,
            # VERIFIED, not a new level: an explicit refusal is a first-party statement with a
            # quoted snippet, which is exactly what `verified` means. The negative value lives
            # in `supported`.
            level=EvidenceLevel.VERIFIED,
            supported=False,
            evidence=(evidence,),
        )
        for kind, evidence in sorted(extracted.contradictions.items(), key=lambda kv: kv[0].value)
        if kind not in positive
    )
    return (*extracted.dietary, *refusals)


def apply_enrichment(
    restaurant: Restaurant,
    extracted: ExtractedPage | None,
    *,
    now: dt.datetime | None = None,
) -> Restaurant:
    """Return a copy of `restaurant` carrying what its website stated.

    Only two fields are written: `dietary` and `menu_text`. Website hours are deliberately not
    promoted into the structured `hours` field - see `extract.find_hours_lines` for why - and
    price, rating and capacity are not inferred from page text at all.
    """
    if extracted is None:
        return restaurant

    updates: dict[str, object] = {}
    dietary = _merge_contradictions(extracted)
    if dietary:
        updates["dietary"] = dietary
    if extracted.menu_text:
        from dinewise.schemas import Confidence, Provenanced, SourceKind

        updates["menu_text"] = Provenanced[str](
            value=extracted.menu_text,
            source=SourceKind.SITE,
            source_url=extracted.url,
            fetched_at=extracted.fetched_at,
            # MEDIUM, not HIGH: this is scraped page text, reliable as a search surface and
            # not as a statement about any individual dish.
            confidence=Confidence.MEDIUM,
            snippet=extracted.menu_text[:200],
        )
    if not updates:
        return restaurant
    _ = now
    return restaurant.model_copy(update=updates)


async def _amain(limit: int | None, max_pages: int, ids: Sequence[str] | None) -> int:
    import json

    from dinewise.kb.build import DEFAULT_RAW_PATH, load_raw_snapshot
    from dinewise.kb.normalize import normalize_records
    from dinewise.kb.sources.osm import build_osm_records, load_ingest_config

    config = load_ingest_config()
    elements, fetched_at = load_raw_snapshot(DEFAULT_RAW_PATH)
    records, _ = build_osm_records(elements, config, fetched_at=fetched_at)
    restaurants, _ = normalize_records(records, config, built_at=fetched_at)
    if ids:
        wanted = set(ids)
        restaurants = [r for r in restaurants if r.id in wanted]
        missing = wanted - {r.id for r in restaurants}
        if missing:
            logger.warning(
                "enrich: %d requested id(s) are not in the snapshot: %s",
                len(missing),
                sorted(missing),
            )
    if limit:
        restaurants = restaurants[:limit]

    extractions, report = await enrich_restaurants(restaurants, max_pages=max_pages)
    if ids or limit:
        # A partial crawl must not overwrite a full snapshot with a handful of rows: the file
        # is an input to `make kb`, and a build that silently lost 115 restaurants' evidence
        # would still look like a successful build.
        logger.info(
            "partial run (%d restaurant(s)): not writing the enrichment snapshot", len(restaurants)
        )
    else:
        merged = load_enrichment() if DEFAULT_ENRICHMENT_PATH.exists() else {}
        merged.update(extractions)
        save_enrichment(merged)
    print(json.dumps(report.model_dump(), indent=2, default=str))
    return 0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None, help="Only the first N restaurants.")
    parser.add_argument("--max-pages", type=int, default=5, help="Pages per restaurant.")
    parser.add_argument(
        "--id",
        dest="ids",
        action="append",
        default=None,
        help="Only this restaurant id; repeatable. The failure log names the id precisely so "
        "that a single bad site can be re-run in seconds instead of re-crawling 121.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_amain(args.limit, args.max_pages, args.ids))


if __name__ == "__main__":
    raise SystemExit(main())
