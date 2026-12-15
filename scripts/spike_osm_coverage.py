"""WS-0 coverage spike: how many SF restaurants in OpenStreetMap carry website + phone?

This answers the single question that gates the KB design: the brief requires a real
website AND contact number for every restaurant, so if OSM's coverage is thin we must
close the gap from the restaurants' own sites (WS-2a/2b) rather than from OSM alone.

Run:  .venv/bin/python scripts/spike_osm_coverage.py
Writes: docs/osm_coverage_spike.md
"""

from __future__ import annotations

import collections
import json
import pathlib
import sys

import httpx

# Overpass instances are frequently overloaded; try mirrors in order.
# WS-1 (the real ingest adapter) reuses this same fallback list.
OVERPASS_MIRRORS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)

# San Francisco peninsula bounding box (excludes Farallones / Treasure Island edges).
SF_BBOX = (37.700, -122.525, 37.835, -122.350)  # south, west, north, east

QUERY = f"""
[out:json][timeout:120];
(
  node["amenity"~"^(restaurant|cafe|fast_food)$"]({SF_BBOX[0]},{SF_BBOX[1]},{SF_BBOX[2]},{SF_BBOX[3]});
  way["amenity"~"^(restaurant|cafe|fast_food)$"]({SF_BBOX[0]},{SF_BBOX[1]},{SF_BBOX[2]},{SF_BBOX[3]});
);
out tags center;
"""

# Tag aliases OSM uses interchangeably.
WEBSITE_TAGS = ("website", "contact:website", "url")
PHONE_TAGS = ("phone", "contact:phone", "contact:mobile")


def has_any(tags: dict[str, str], keys: tuple[str, ...]) -> bool:
    return any(tags.get(k) for k in keys)


def main() -> int:
    print(f"Querying Overpass for SF restaurants in bbox {SF_BBOX} ...", file=sys.stderr)
    resp = None
    for mirror in OVERPASS_MIRRORS:
        try:
            print(f"  trying {mirror} ...", file=sys.stderr)
            resp = httpx.post(
                mirror,
                data={"data": QUERY},
                timeout=180.0,
                headers={
                    "User-Agent": "DineWise-assessment/0.1 (coverage spike; contact via repo)"
                },
            )
            resp.raise_for_status()
            break
        except Exception as exc:
            print(f"  failed: {exc}", file=sys.stderr)
            resp = None

    if resp is None:
        print("All Overpass mirrors failed.", file=sys.stderr)
        return 1

    elements = resp.json().get("elements", [])
    total = len(elements)
    if total == 0:
        print("No elements returned; cannot assess coverage.", file=sys.stderr)
        return 1

    n_website = n_phone = n_both = 0
    n_cuisine = n_hours = n_diet = 0
    amenity_counts: collections.Counter[str] = collections.Counter()
    diet_tag_counts: collections.Counter[str] = collections.Counter()

    for el in elements:
        tags = el.get("tags", {})
        amenity_counts[tags.get("amenity", "?")] += 1
        w = has_any(tags, WEBSITE_TAGS)
        p = has_any(tags, PHONE_TAGS)
        n_website += w
        n_phone += p
        n_both += w and p
        n_cuisine += bool(tags.get("cuisine"))
        n_hours += bool(tags.get("opening_hours"))
        diet_keys = [k for k in tags if k.startswith("diet:")]
        n_diet += bool(diet_keys)
        for k in diet_keys:
            diet_tag_counts[k] += 1

    def pct(n: int) -> str:
        return f"{n} ({100 * n / total:.1f}%)"

    lines = [
        "# OSM coverage spike (WS-0)",
        "",
        f"Source: Overpass API, bbox `{SF_BBOX}` (south, west, north, east).",
        "Query: `amenity in (restaurant, cafe, fast_food)`, nodes + ways.",
        "",
        f"**Total elements returned: {total}**",
        "",
        "| Field | Elements carrying it |",
        "|---|---|",
        f"| `website` (incl. `contact:website`, `url`) | {pct(n_website)} |",
        f"| `phone` (incl. `contact:phone`, `contact:mobile`) | {pct(n_phone)} |",
        f"| **both website AND phone** | **{pct(n_both)}** |",
        f"| `cuisine` | {pct(n_cuisine)} |",
        f"| `opening_hours` | {pct(n_hours)} |",
        f"| any `diet:*` tag | {pct(n_diet)} |",
        "",
        "## By amenity type",
        "",
        "| amenity | count |",
        "|---|---|",
        *[f"| `{k}` | {v} |" for k, v in amenity_counts.most_common()],
        "",
        "## diet:* tag breakdown",
        "",
        "| tag | count |",
        "|---|---|",
        *[f"| `{k}` | {v} |" for k, v in diet_tag_counts.most_common()],
        "",
        "## Interpretation",
        "",
        "The KB requires a real website AND phone for every retained row. OSM supplies both",
        f"for {pct(n_both)} of SF food venues, so OSM alone is **not** sufficient — the",
        "restaurant's own site (WS-2a/2b) must close the gap, and rows where neither source",
        "yields both fields are dropped rather than guessed.",
        "",
        f"`diet:*` coverage at {pct(n_diet)} confirms the design assumption that dietary",
        "support cannot come from OSM tags: it has to be extracted from first-party pages",
        "with quoted snippets, which is exactly what the evidence ladder requires.",
    ]

    out = pathlib.Path("docs/osm_coverage_spike.md")
    out.write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:20]))
    print(f"\nWrote {out}", file=sys.stderr)

    pathlib.Path("data/raw").mkdir(parents=True, exist_ok=True)
    pathlib.Path("data/raw/osm_spike_sample.json").write_text(json.dumps(elements[:50], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
