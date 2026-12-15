"""OpenStreetMap ingest adapter (WS-1).

Fetches San Francisco food venues from the Overpass API and converts raw OSM elements into
validated intermediate records (`OsmRecord`) that the KB build step turns into
`dinewise.schemas.Restaurant` rows. Nothing here touches a database.

Three decisions are worth recording, because each one is a place where the easy
implementation would be wrong:

1. **A venue without BOTH a usable website and a parseable phone is dropped.** The brief
   requires verifiable contact details so a reviewer can check them, so a guessed, inferred
   or placeholder value is worse than a missing row. The coverage spike
   (`docs/osm_coverage_spike.md`) measured 1,071 SF venues carrying both against a KB target
   of ~150, so the mandatory fields shape *selection* and never require filling a gap.
   `IngestReport` records how many elements went, and why, so the loss is visible rather
   than quiet.

2. **`opening_hours` is passed through untouched.** It is stored on the record as
   `raw_opening_hours` and deliberately not parsed: hours feed the hardest constraint in the
   product ("open at the requested datetime") and the parser is owned separately by the
   integration owner. A half-correct parse here would silently weaken that constraint.

3. **Unmapped cuisine values are kept verbatim but kept *separate*.** `cuisine` is free text
   with no controlled vocabulary, so `CuisineNormalization` distinguishes values that
   reached the closed alias set (safe to filter on) from values that did not (a lexical
   signal only). Collapsing the two would let an unvalidated free-text token act as a hard
   filter.

Overpass mirrors are frequently overloaded, so the mirror fallback list from
`scripts/spike_osm_coverage.py` is reused here; every mirror failure is logged and, if all
of them fail, raised. The ingest is a batch job that runs outside a request trace, so it
logs rather than emitting trace events; wiring it to `dinewise.trace` is the integration
owner's call.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Any, NamedTuple

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dinewise.neighborhoods import (
    DEFAULT_CONFIG_PATH,
    Neighborhood,
    NeighborhoodConfig,
    assign_neighborhood,
    load_neighborhood_config,
)
from dinewise.schemas.provenance import Confidence, Provenanced, SourceKind

# Re-exported under the names this adapter and its tests already use. Same objects, one
# definition: `dinewise.neighborhoods` owns them because retrieval and the KB build need
# the same neighborhood boundaries, and a disagreement between ingest and retrieval about
# where a neighborhood ends would break the product's primary hard filter invisibly.
OsmIngestConfig = NeighborhoodConfig
load_ingest_config = load_neighborhood_config

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "FOOD_AMENITIES",
    "OVERPASS_MIRRORS",
    "PHONE_TAGS",
    "SF_BBOX",
    "STYLE_DERIVATION_TARGETS",
    "WEBSITE_TAGS",
    "BBox",
    "CuisineNormalization",
    "DropReason",
    "IngestReport",
    "Neighborhood",
    "OsmIngestConfig",
    "OsmRecord",
    "OverpassError",
    "assign_neighborhood",
    "build_osm_records",
    "build_overpass_query",
    "derive_style_tags",
    "extract_contact",
    "extract_osm3s_error",
    "fetch_osm_venues",
    "load_ingest_config",
    "normalize_cuisines",
    "normalize_phone",
    "normalize_website",
]


# ---------------------------------------------------------------------------
# Overpass constants (kept identical to the WS-0 spike so coverage numbers stay comparable)
# ---------------------------------------------------------------------------

OVERPASS_MIRRORS: tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
"""Tried in order. A single instance is unreliable enough that one endpoint would make the
KB rebuild fail for reasons unrelated to our code."""

OVERPASS_USER_AGENT = (
    "DineWise/0.1 (restaurant KB for a technical assessment; contact via repository)"
)
"""Overpass asks clients to identify themselves; an anonymous bulk query is rate-limited
harder and is simply rude."""

OVERPASS_TIMEOUT_S = 180.0
"""Generous on purpose: a city-wide query against a loaded mirror routinely takes a minute
or more, and a short timeout turns a slow success into a spurious failure."""

SF_BBOX_TIMEOUT_S = 180
"""The server-side budget declared inside the query itself, in seconds."""

_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
"""Statuses the public instance itself tells clients to retry with exponential backoff.
A 400 or 404 is excluded deliberately: those mean the query is wrong, and retrying a wrong
query just makes us a worse citizen on a free service."""

FOOD_AMENITIES: frozenset[str] = frozenset({"restaurant", "cafe", "fast_food"})

WEBSITE_TAGS: tuple[str, ...] = ("website", "contact:website", "url")
PHONE_TAGS: tuple[str, ...] = ("phone", "contact:phone", "contact:mobile")
"""Alias tags OSM genuinely uses interchangeably. Checking only `website`/`phone` would
discard real contact details, which the drop rule makes expensive."""


class BBox(NamedTuple):
    """Bounding box in Overpass order. Named because `(37.7, -122.5, 37.8, -122.3)` is
    exactly the kind of tuple that gets silently transposed."""

    south: float
    west: float
    north: float
    east: float


SF_BBOX = BBox(south=37.700, west=-122.525, north=37.835, east=-122.350)
"""San Francisco peninsula; excludes the Farallones and the Treasure Island edge."""


class OverpassError(RuntimeError):
    """Every mirror failed. Raised rather than returning an empty list, because an empty
    result and an unreachable API are different facts and must not look alike."""


# ---------------------------------------------------------------------------
# Ingest configuration (config/neighborhoods.yaml)
# ---------------------------------------------------------------------------


# Configuration models and the neighborhood lookup live in `dinewise.neighborhoods`, which
# this module re-exports from (see the top of the file).


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


def build_overpass_query(bbox: tuple[float, float, float, float] = SF_BBOX) -> str:
    """Overpass QL for food venues in `bbox`, nodes and ways.

    `out tags center` gives ways a single representative coordinate, which is what
    neighborhood assignment needs; without `center` every way would be dropped for missing
    coordinates.
    """
    box = BBox(*bbox)
    area = f"{box.south},{box.west},{box.north},{box.east}"
    amenity = "|".join(sorted(FOOD_AMENITIES))
    return (
        f"[out:json][timeout:{SF_BBOX_TIMEOUT_S}];\n"
        "(\n"
        f'  node["amenity"~"^({amenity})$"]({area});\n'
        f'  way["amenity"~"^({amenity})$"]({area});\n'
        ");\n"
        "out tags center;\n"
    )


def extract_osm3s_error(body: str) -> str | None:
    """Pull the error message out of an Overpass XHTML error page.

    Overpass returns some failures as **HTTP 200 with an XHTML body**, which is the worst
    shape a failure can take: `raise_for_status()` passes, and the only symptom is
    `JSONDecodeError: Expecting value: line 1 column 1`. That message sent an earlier
    investigation looking for a parsing bug in our code when the real answer was
    `runtime error: open64: 2 No such file or directory /opt/osm/db//osm3s_osm_base` — two
    mirrors with a broken database.

    Returning the server's own words means the next failure is diagnosable from the log.
    """
    head = body.lstrip()[:400]

    # A JSON payload is never an error page. Checked first and explicitly, because the
    # success body *contains the string* `"osm3s"` as an object key - the first version of
    # this function keyed off that substring and so classified every successful response as
    # an error, taking the one working mirror out of service. It then returned the whole
    # body when no error text was found, which made the log unreadable as well as wrong.
    if head.startswith(("{", "[")):
        return None

    lowered = head.lower()
    if "<html" not in lowered and "osm3s response" not in lowered:
        return None

    stripped = re.sub(r"<[^>]+>", " ", body)
    stripped = re.sub(r"\s+", " ", stripped).strip()

    # Require the literal "Error:" label. No label means this is some other non-JSON body,
    # and letting JSON parsing fail on it reports that more accurately than a guess.
    match = re.search(r"[Ee]rror\s*:\s*(.+?)(?:$|\s{2,})", stripped)
    if match is None:
        return None
    return match.group(1).strip()[:300] or None


def fetch_osm_venues(
    bbox: tuple[float, float, float, float] = SF_BBOX,
    *,
    mirrors: Sequence[str] = OVERPASS_MIRRORS,
    timeout_s: float = OVERPASS_TIMEOUT_S,
    client: httpx.Client | None = None,
    max_attempts_per_mirror: int = 4,
    backoff_s: float = 5.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Fetch raw OSM elements for food venues in `bbox`, trying each mirror in order.

    Two failure modes are handled differently, because they call for different responses:

    **Transient (502/503/504/429, timeouts).** The public instance answers a 502 with
    "This Overpass API server is currently at capacity... Retry your request using
    exponential backoff", so that is exactly what happens: up to
    `max_attempts_per_mirror` attempts with a doubling delay. Moving straight to the next
    mirror would skip the instance most likely to have the data.

    **Permanent (a broken database, a malformed query).** No amount of retrying fixes it, so
    the mirror is abandoned immediately and the server's own error text is carried into the
    log and the exception.

    If every mirror fails, `OverpassError` is raised with all collected errors — an ingest
    that quietly returned `[]` would look like "San Francisco has no restaurants", which is
    the kind of empty result that silently becomes a knowledge base with no rows in it.

    Returns raw `dict` elements on purpose: this is the untyped outside world, and
    validation happens in `build_osm_records`, which is the boundary that matters.
    """
    if not mirrors:
        raise ValueError("at least one Overpass mirror is required")
    if max_attempts_per_mirror < 1:
        raise ValueError("max_attempts_per_mirror must be at least 1")

    query = build_overpass_query(bbox)
    failures: list[str] = []
    owns_client = client is None
    http = client if client is not None else httpx.Client(timeout=timeout_s)
    try:
        for mirror in mirrors:
            for attempt in range(1, max_attempts_per_mirror + 1):
                retryable = True
                try:
                    logger.info(
                        "overpass: querying %s (attempt %d/%d)",
                        mirror,
                        attempt,
                        max_attempts_per_mirror,
                    )
                    response = http.post(
                        mirror,
                        data={"data": query},
                        timeout=timeout_s,
                        headers={"User-Agent": OVERPASS_USER_AGENT},
                    )

                    # Checked before raise_for_status, because the 200-with-an-error-page
                    # case never reaches an HTTP exception at all.
                    osm3s_error = extract_osm3s_error(response.text)
                    if osm3s_error is not None:
                        # A broken server-side database or a rejected query. Retrying a
                        # missing file on the server accomplishes nothing.
                        retryable = False
                        raise OverpassError(f"server reported: {osm3s_error}")

                    if response.status_code in _RETRYABLE_STATUS:
                        raise OverpassError(
                            f"HTTP {response.status_code} (at capacity or overloaded)"
                        )
                    if response.status_code >= 400:
                        # Any other 4xx/5xx: the query is wrong or the server is broken in a
                        # way another identical request will not fix. Set the flag *before*
                        # raising, or the generic handler below treats it as transient and
                        # hammers a free public API with a request it already rejected.
                        retryable = False
                    response.raise_for_status()
                    payload = response.json()
                    elements = payload.get("elements") if isinstance(payload, dict) else None
                    if not isinstance(elements, list):
                        retryable = False
                        raise OverpassError("response contained no 'elements' list")

                # Broad on purpose: a timeout, a gateway page and malformed JSON are the
                # same event here. `retryable` is what distinguishes them, not the type.
                except Exception as exc:
                    last = attempt == max_attempts_per_mirror
                    if retryable and not last:
                        delay = backoff_s * (2 ** (attempt - 1))
                        logger.warning(
                            "overpass: %s attempt %d failed (%s); retrying in %.0fs",
                            mirror,
                            attempt,
                            exc,
                            delay,
                        )
                        sleeper(delay)
                        continue
                    failures.append(f"{mirror}: {type(exc).__name__}: {exc}")
                    logger.warning(
                        "overpass: mirror %s failed%s: %s",
                        mirror,
                        "" if retryable else " (not retryable)",
                        exc,
                    )
                    break

                logger.info("overpass: %s returned %d elements", mirror, len(elements))
                return [el for el in elements if isinstance(el, dict)]
    finally:
        if owns_client:
            http.close()

    raise OverpassError("all Overpass mirrors failed: " + "; ".join(failures))


# ---------------------------------------------------------------------------
# Contact details
# ---------------------------------------------------------------------------


def extract_contact(tags: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Return the raw `(website, phone)` values, checking the alias tags OSM actually uses.

    Raw rather than normalized: the caller distinguishes "no contact tag at all" from "a tag
    that could not be used", and that distinction is what makes the drop report diagnostic
    instead of a single opaque number.
    """

    def first_present(keys: Iterable[str]) -> str | None:
        for key in keys:
            value = tags.get(key)
            if value and value.strip():
                return value.strip()
        return None

    return first_present(WEBSITE_TAGS), first_present(PHONE_TAGS)


_PLACEHOLDERS: frozenset[str] = frozenset({"n/a", "na", "none", "unknown", "tbd", "-", "null"})
"""Mirrors the placeholder set in `schemas/restaurant.py`. A value that looks verified but
is not is the exact failure mode the brief's mandatory fields are testing for."""


def normalize_website(raw: str | None) -> str | None:
    """Return a resolvable http(s) URL, or None.

    A scheme is required rather than assumed. Prefixing `https://` onto a bare host would be
    a guess about the host's TLS support, and a reviewer clicking a link that fails is worse
    than a row we never claimed to have.
    """
    if raw is None:
        return None
    candidate = raw.split(";")[0].strip()
    if not candidate or candidate.lower() in _PLACEHOLDERS:
        return None
    if not candidate.lower().startswith(("http://", "https://")):
        return None
    parsed = urllib.parse.urlparse(candidate)
    if not parsed.netloc or "." not in parsed.netloc:
        return None
    return candidate


_NANP = re.compile(r"[2-9]\d{2}[2-9]\d{6}")
"""North American numbering plan: area code and exchange both start 2-9. This rejects the
truncated and obviously-fake values that appear in OSM (`415`, `555-1234`) rather than
padding them into something that looks dialable."""


def normalize_phone(raw: str | None) -> str | None:
    """Normalize an OSM phone tag to E.164 (`+14155517827`), or return None.

    Real SF values look like `+1-415-921-2867`, `+1 415 6545089` and `(415) 551-7827`, so
    punctuation and spacing are stripped. Anything that cannot be resolved into a plausible
    US number returns None and the venue is dropped: never a guess, never a partial, never
    a padded fragment. Letters are rejected outright, which also discards vanity numbers and
    `... ext 4` — losing a real number is cheap when 1,071 venues qualify; publishing an
    unverifiable one is not.
    """
    if raw is None:
        return None
    # OSM stores multiple numbers separated by ';' (and occasionally ',' or '/'). The first
    # is the primary line.
    candidate = re.split(r"[;,/]", raw)[0].strip()
    if not candidate or candidate.lower() in _PLACEHOLDERS:
        return None
    if any(ch.isalpha() for ch in candidate):
        return None

    digits = re.sub(r"\D", "", candidate)
    if candidate.lstrip().startswith("+"):
        if not digits.startswith("1"):
            return None  # a non-US country code in an SF dataset is a data error, not a hint
        national = digits[1:]
    elif len(digits) == 11 and digits.startswith("1"):
        national = digits[1:]
    else:
        national = digits

    if len(national) != 10 or not _NANP.fullmatch(national):
        return None
    return f"+1{national}"


# ---------------------------------------------------------------------------
# Cuisine
# ---------------------------------------------------------------------------


class CuisineNormalization(BaseModel):
    """Cuisine values split by whether they reached the closed alias vocabulary.

    The split is the point. `canonical` values may be used as a filter; `verbatim` values
    are uncontrolled free text (`new_american`, `pinsa`, `regional`) kept because they are a
    real lexical signal for retrieval, and nothing more.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    canonical: tuple[str, ...] = Field(
        default=(),
        description="Values inside the closed alias vocabulary, either by mapping "
        "(`steak` -> `steakhouse`) or by already being an alias target (`italian`).",
    )
    verbatim: tuple[str, ...] = Field(
        default=(), description="Uncontrolled free text, kept as a lexical signal only."
    )

    @property
    def values(self) -> tuple[str, ...]:
        """Everything, canonical first. What lands on `Restaurant.cuisines`."""
        return self.canonical + self.verbatim


def _dedupe(values: Iterable[str]) -> tuple[str, ...]:
    """Order-preserving dedupe; `italian;pizza` must not yield `italian` twice."""
    return tuple(dict.fromkeys(values))


def normalize_cuisines(raw_tag: str | None, aliases: Mapping[str, str]) -> CuisineNormalization:
    """Split a free-text OSM `cuisine` tag and apply `cuisine_aliases`.

    `steak;seafood` becomes canonical `("steakhouse", "seafood")`. Values with no alias are
    returned in `verbatim`, so the caller can tell which ones are filterable.

    Deviates from the brief's `-> tuple[str, ...]` sketch deliberately: the requirement that
    the function "make clear which were mapped" cannot be met by a flat tuple, and a bare
    tuple crossing a module boundary would also breach the Pydantic-at-every-boundary rule.
    `.values` gives the flat form.
    """
    if not raw_tag or not raw_tag.strip():
        return CuisineNormalization()

    # A value that is already an alias *target* (`italian`) is canonical even though the YAML
    # has no identity entry for it; only the targets form the closed, filterable set.
    targets = frozenset(aliases.values())

    canonical: list[str] = []
    verbatim: list[str] = []
    for part in raw_tag.split(";"):
        key = part.strip().lower().replace(" ", "_").replace("-", "_")
        if not key:
            continue
        mapped = aliases.get(key)
        if mapped:
            canonical.append(mapped)
        elif key in targets:
            canonical.append(key)
        else:
            verbatim.append(key)

    canonical_values = _dedupe(canonical)
    # A value that is both mapped and unmapped elsewhere in the tag (`italian;pizza`) is
    # canonical; it must not reappear as unvalidated free text.
    verbatim_values = tuple(v for v in _dedupe(verbatim) if v not in canonical_values)
    return CuisineNormalization(canonical=canonical_values, verbatim=verbatim_values)


# ---------------------------------------------------------------------------
# Geography
# ---------------------------------------------------------------------------


# `haversine_m` and `assign_neighborhood` live in `dinewise.neighborhoods` so that ingest,
# the KB build and retrieval all answer "which neighborhood is this point in" identically.


# ---------------------------------------------------------------------------
# Style tags
# ---------------------------------------------------------------------------

_STYLE_FROM_AMENITY: Mapping[str, tuple[str, ...]] = {
    "cafe": ("casual", "counter_service"),
    "fast_food": ("casual", "counter_service"),
}

_STYLE_FROM_TAG: tuple[tuple[str, frozenset[str], tuple[str, ...]], ...] = (
    ("outdoor_seating", frozenset({"yes"}), ("outdoor_seating",)),
    ("takeaway", frozenset({"only"}), ("counter_service",)),
    ("self_service", frozenset({"yes"}), ("counter_service",)),
    ("highchair", frozenset({"yes"}), ("family_friendly",)),
    ("kids_area", frozenset({"yes"}), ("family_friendly",)),
    ("bar", frozenset({"yes"}), ("lively",)),
    ("cocktails", frozenset({"yes"}), ("lively",)),
    ("live_music", frozenset({"yes"}), ("lively",)),
)
"""Only tags whose OSM meaning maps onto the style vocabulary without inference.

Deliberately absent: `cosy`, `romantic`, `celebratory`, `quiet_conversation` and `upscale`
have no honest OSM equivalent and come from first-party copy (WS-2a). `late_night` would
require parsing `opening_hours`, which this module does not do.
"""

STYLE_DERIVATION_TARGETS: frozenset[str] = frozenset(
    tag
    for tags in (*_STYLE_FROM_AMENITY.values(), *(t[2] for t in _STYLE_FROM_TAG))
    for tag in tags
)
"""Every style this module can emit. A test asserts it is a subset of the YAML vocabulary,
so adding a derivation that retrieval cannot match fails in CI rather than silently."""


def derive_style_tags(
    tags: Mapping[str, str], vocabulary: Collection[str] | None = None
) -> tuple[str, ...]:
    """Map OSM tags onto the closed style vocabulary.

    Only vocabulary members are emitted. `vocabulary` is the authoritative closed set from
    `config/neighborhoods.yaml`; when given, anything outside it is discarded, so a drift
    between this module and the config can never put an unmatchable style into the KB.
    Output order follows the vocabulary (or the derivation order) for determinism.
    """
    derived: list[str] = []
    derived.extend(_STYLE_FROM_AMENITY.get(tags.get("amenity", ""), ()))
    for key, accepted, styles in _STYLE_FROM_TAG:
        value = tags.get(key)
        if value is not None and value.strip().lower() in accepted:
            derived.extend(styles)

    if vocabulary is None:
        return _dedupe(derived)
    allowed = list(vocabulary)
    present = set(_dedupe(derived)) & set(allowed)
    return tuple(style for style in allowed if style in present)


# ---------------------------------------------------------------------------
# Records and report
# ---------------------------------------------------------------------------


class DropReason(StrEnum):
    """Why an element did not become a record.

    Exactly one reason is attributed per dropped element (first failure wins), which is what
    lets the report's counts sum to the number dropped and makes the sum assertable.
    """

    NOT_FOOD_AMENITY = "not_food_amenity"
    MISSING_NAME = "missing_name"
    MISSING_COORDS = "missing_coords"
    DUPLICATE_OSM_ID = "duplicate_osm_id"
    NO_WEBSITE_TAG = "no_website_tag"
    WEBSITE_NOT_A_URL = "website_not_a_url"
    NO_PHONE_TAG = "no_phone_tag"
    PHONE_UNPARSEABLE = "phone_unparseable"
    OUTSIDE_TARGET_NEIGHBORHOODS = "outside_target_neighborhoods"
    INVALID_RECORD = "invalid_record"


class OsmRecord(BaseModel):
    """One OSM venue, validated and ready for the KB build step.

    Intermediate and pre-database: it carries the raw material the build step needs
    (including `raw_opening_hours`, unparsed) rather than being a `Restaurant`. `website` and
    `phone` are `Provenanced` and non-optional, so a record that exists has both — the drop
    rule is enforced by the type, not by a convention.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kb_id: str = Field(min_length=1, description="Stable KB id: `osm:<type>:<id>`.")
    osm_type: str
    osm_id: int
    amenity: str
    name: str = Field(min_length=1)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    neighborhood: str = Field(min_length=1, description="Slug from config/neighborhoods.yaml.")
    address: str | None = Field(
        default=None, description="Composed from the element's own addr:* tags, or None."
    )
    website: Provenanced[str]
    phone: Provenanced[str]
    cuisines: CuisineNormalization = CuisineNormalization()
    style_tags: tuple[str, ...] = ()
    raw_opening_hours: str | None = Field(
        default=None,
        description="The `opening_hours` tag verbatim. NOT parsed here: hours drive a hard "
        "constraint and the parser is owned by the integration owner.",
    )
    diet_tags: Mapping[str, str] = Field(
        default_factory=dict,
        description="Raw `diet:*` tags. Unsourced community edits, admitted downstream only "
        "as `likely`-tier hints for preferences, never as allergy evidence.",
    )
    fetched_at: dt.datetime

    @field_validator("fetched_at")
    @classmethod
    def _tz_aware(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @field_validator("website", "phone")
    @classmethod
    def _contact_is_real(cls, v: Provenanced[str]) -> Provenanced[str]:
        """Same guard as `schemas/restaurant.py`, applied one step earlier so a bad value
        never even reaches the build step."""
        raw = v.value.strip()
        if not raw or raw.lower() in _PLACEHOLDERS | {"+1"}:
            raise ValueError(f"contact field has no real value: {v.value!r}")
        return v

    @property
    def osm_url(self) -> str:
        return f"https://www.openstreetmap.org/{self.osm_type}/{self.osm_id}"


class IngestReport(BaseModel):
    """Counts for one conversion pass, including every drop and its reason.

    The report is the honesty mechanism for the drop rule: `make kb-stats` prints it, so the
    cost of requiring verifiable contact details is a published number rather than an
    unexplained gap between "3,232 SF venues" and the rows we kept.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_elements: int = Field(ge=0)
    kept: int = Field(ge=0)
    dropped: int = Field(ge=0)
    dropped_by_reason: Mapping[DropReason, int] = Field(default_factory=dict)
    kept_by_neighborhood: Mapping[str, int] = Field(default_factory=dict)
    fetched_at: dt.datetime

    @field_validator("fetched_at")
    @classmethod
    def _tz_aware(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _counts_reconcile(self) -> IngestReport:
        """A report whose numbers do not add up is worse than no report."""
        if self.kept + self.dropped != self.total_elements:
            raise ValueError(
                f"kept ({self.kept}) + dropped ({self.dropped}) "
                f"!= total_elements ({self.total_elements})"
            )
        reason_total = sum(self.dropped_by_reason.values())
        if reason_total != self.dropped:
            raise ValueError(f"drop reasons sum to {reason_total} but dropped is {self.dropped}")
        neighborhood_total = sum(self.kept_by_neighborhood.values())
        if neighborhood_total != self.kept:
            raise ValueError(
                f"per-neighborhood counts sum to {neighborhood_total} but kept is {self.kept}"
            )
        return self

    def drop_rate(self) -> float:
        return self.dropped / self.total_elements if self.total_elements else 0.0


def _element_coords(element: Mapping[str, Any]) -> tuple[float, float] | None:
    """Nodes carry lat/lon directly; ways carry them under `center` (from `out ... center`)."""
    lat, lon = element.get("lat"), element.get("lon")
    if lat is None or lon is None:
        center = element.get("center")
        if isinstance(center, dict):
            lat, lon = center.get("lat"), center.get("lon")
    if isinstance(lat, int | float) and isinstance(lon, int | float):
        return float(lat), float(lon)
    return None


def _compose_address(tags: Mapping[str, str]) -> str | None:
    """Join the element's own addr:* tags. Composition, not invention: every part is a real
    tag value and the result is None when the tags are absent."""
    house = (tags.get("addr:housenumber") or "").strip()
    street = (tags.get("addr:street") or "").strip()
    city = (tags.get("addr:city") or "").strip()
    if not street:
        return None
    line = f"{house} {street}".strip()
    return f"{line}, {city}" if city else line


def _osm_provenanced(value: str, osm_url: str, observed_at: dt.datetime) -> Provenanced[str]:
    """Wrap an OSM tag value with its provenance.

    `MEDIUM`, not `HIGH`: OSM contact tags are community edits of unknown age. The element
    permalink is carried so a reviewer can open the exact edit the value came from.
    """
    return Provenanced[str](
        value=value,
        source=SourceKind.OSM,
        source_url=osm_url,
        fetched_at=observed_at,
        confidence=Confidence.MEDIUM,
    )


def build_osm_records(
    elements: Iterable[Mapping[str, Any]],
    config: OsmIngestConfig,
    *,
    fetched_at: dt.datetime | None = None,
) -> tuple[list[OsmRecord], IngestReport]:
    """Convert raw OSM elements into validated records, with a report of every drop.

    `fetched_at` should be the time of the Overpass call; it defaults to now so that a
    record always carries a real observation time (there is no default inside `Provenanced`,
    deliberately).
    """
    observed_at = fetched_at or dt.datetime.now(dt.UTC)
    if observed_at.tzinfo is None:
        raise ValueError("fetched_at must be timezone-aware")

    records: list[OsmRecord] = []
    dropped: dict[DropReason, int] = {}
    kept_by_neighborhood: dict[str, int] = {}
    seen: set[str] = set()
    total = 0

    def drop(reason: DropReason, element: Mapping[str, Any]) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1
        logger.debug(
            "osm: dropped %s/%s (%s)", element.get("type"), element.get("id"), reason.value
        )

    for element in elements:
        total += 1
        raw_tags = element.get("tags")
        tags: Mapping[str, str] = (
            {str(k): str(v) for k, v in raw_tags.items()} if isinstance(raw_tags, dict) else {}
        )

        amenity = tags.get("amenity", "")
        if amenity not in FOOD_AMENITIES:
            drop(DropReason.NOT_FOOD_AMENITY, element)
            continue

        name = (tags.get("name") or "").strip()
        if not name:
            # An unnamed venue cannot be recommended or verified by a reviewer.
            drop(DropReason.MISSING_NAME, element)
            continue

        coords = _element_coords(element)
        osm_type = str(element.get("type") or "")
        osm_id = element.get("id")
        if coords is None or not osm_type or not isinstance(osm_id, int):
            drop(DropReason.MISSING_COORDS, element)
            continue
        lat, lon = coords

        kb_id = f"osm:{osm_type}:{osm_id}"
        if kb_id in seen:
            drop(DropReason.DUPLICATE_OSM_ID, element)
            continue

        raw_website, raw_phone = extract_contact(tags)
        if raw_website is None:
            drop(DropReason.NO_WEBSITE_TAG, element)
            continue
        website = normalize_website(raw_website)
        if website is None:
            drop(DropReason.WEBSITE_NOT_A_URL, element)
            continue
        if raw_phone is None:
            drop(DropReason.NO_PHONE_TAG, element)
            continue
        phone = normalize_phone(raw_phone)
        if phone is None:
            drop(DropReason.PHONE_UNPARSEABLE, element)
            continue

        neighborhood = assign_neighborhood(lat, lon, config.neighborhoods)
        if neighborhood is None:
            drop(DropReason.OUTSIDE_TARGET_NEIGHBORHOODS, element)
            continue

        osm_url = f"https://www.openstreetmap.org/{osm_type}/{osm_id}"

        try:
            record = OsmRecord(
                kb_id=kb_id,
                osm_type=osm_type,
                osm_id=osm_id,
                amenity=amenity,
                name=name,
                lat=lat,
                lon=lon,
                neighborhood=neighborhood,
                address=_compose_address(tags),
                website=_osm_provenanced(website, osm_url, observed_at),
                phone=_osm_provenanced(phone, osm_url, observed_at),
                cuisines=normalize_cuisines(tags.get("cuisine"), config.cuisine_aliases),
                style_tags=derive_style_tags(tags, config.style_vocabulary),
                raw_opening_hours=tags.get("opening_hours"),
                diet_tags={k: v for k, v in tags.items() if k.startswith("diet:")},
                fetched_at=observed_at,
            )
        except ValueError as exc:
            # Reaching here means a value passed the checks above and still failed
            # validation; dropping is the honest outcome, but it is worth a warning because
            # it means one of the checks above is incomplete.
            logger.warning("osm: %s failed record validation: %s", kb_id, exc)
            drop(DropReason.INVALID_RECORD, element)
            continue

        seen.add(kb_id)
        records.append(record)
        kept_by_neighborhood[neighborhood] = kept_by_neighborhood.get(neighborhood, 0) + 1

    report = IngestReport(
        total_elements=total,
        kept=len(records),
        dropped=sum(dropped.values()),
        dropped_by_reason=dict(dropped),
        kept_by_neighborhood=kept_by_neighborhood,
        fetched_at=observed_at,
    )
    logger.info(
        "osm: kept %d of %d elements (drop rate %.1f%%); reasons: %s",
        report.kept,
        report.total_elements,
        100 * report.drop_rate(),
        {r.value: n for r, n in report.dropped_by_reason.items()},
    )
    return records, report
