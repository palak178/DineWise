"""Google Places live-verification adapter — fetched per request, used, discarded.

This module is the project's answer to the brief's question about what happens when *a
source's terms forbid bulk collection*. Google's Places API terms permit using a response to
serve the request that triggered it and forbid building a competing database out of it; a few
fields (a place id, and some cached data for a bounded period) are excepted, and we do not
rely on those exceptions. So the answer here is structural rather than procedural:

**Nothing this module returns is ever persisted.** There is no write path. No function takes
an `AsyncSession`, nothing is imported from `dinewise.db`, and no cache survives the call — not
even the place id, because a stored place id is the first row of the database the terms forbid.
A verification is fetched for one request, used to answer that request, and dropped with the
response object. The test suite asserts the absence of a database import rather than trusting
this paragraph, because a paragraph is not an enforcement mechanism.

That constraint is why this adapter sits beside `osm.py` and `site.py` in `kb/sources/` and is
nevertheless *not* part of `make kb`: `kb/build.py` does not import it and must not. Its real
callers are the verifier and researcher nodes, during a run, when a stored value needs
checking against something more current than the snapshot.

Two consequences worth stating plainly:

1. **Every value comes back with `source=PLACES`, which makes `redistributable` False.** The
   KB sample exporter refuses any value whose provenance says that, so even a mistaken attempt
   to persist one fails loudly at the next export instead of quietly shipping. A validator on
   `PlacesVerification` asserts the invariant at construction, so a value mislabelled as OSM
   cannot escape this module either.

2. **No key configured is a degradation, not an error.** Like every other optional capability
   here (hard rule 10), the absence comes back as a `Degradation` the run reports to the user,
   not as an exception that fails the request. Live verification is an enhancement over the
   snapshot; losing it should cost confidence in a field, not the whole answer.

The HTTP call is bounded by a timeout and a small retry budget (hard rule 9). The trace event
is emitted by the caller, which holds the run context this module deliberately does not —
`result_digest` and `preview()` exist for exactly that, the same split `tools/web_fetch.py`
uses.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dinewise.config import Settings
from dinewise.schemas import Confidence, Degradation, PriceBand, Provenanced, SourceKind

log = logging.getLogger(__name__)

__all__ = [
    "PLACES_FIELD_MASK",
    "PLACES_SEARCH_URL",
    "PRICE_LEVEL_TO_BAND",
    "PlacesClient",
    "PlacesVerification",
    "build_text_query",
    "parse_place",
]

PLACES_SEARCH_URL: Final = "https://places.googleapis.com/v1/places:searchText"
"""Text Search (New). One call per verification: a search-then-details pair would double the
quota cost and the latency for a field mask Text Search already serves."""

PLACES_FIELD_MASK: Final = ",".join(
    (
        "places.id",
        "places.displayName",
        "places.formattedAddress",
        "places.googleMapsUri",
        "places.nationalPhoneNumber",
        "places.websiteUri",
        "places.rating",
        "places.priceLevel",
        "places.currentOpeningHours.openNow",
        "places.currentOpeningHours.weekdayDescriptions",
    )
)
"""Places (New) bills by the fields requested, and an absent `X-Goog-FieldMask` is rejected
outright. Narrow on purpose: we ask for what verification needs and nothing we would then have
to be careful not to store."""

DEFAULT_TIMEOUT_S: Final = 10.0
"""Shorter than the crawler's. This runs inside a user-facing request, and a verification that
arrives after the answer has to be sent is worth nothing."""

MAX_ATTEMPTS: Final = 3
RETRYABLE_STATUS: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
"""Retried with backoff. A 400 (bad field mask) or 403 (bad key, API not enabled) is a
configuration fault that another identical request cannot fix."""

PRICE_LEVEL_TO_BAND: Final[Mapping[str, PriceBand]] = {
    "PRICE_LEVEL_INEXPENSIVE": PriceBand.BUDGET,
    "PRICE_LEVEL_MODERATE": PriceBand.MODERATE,
    "PRICE_LEVEL_EXPENSIVE": PriceBand.UPSCALE,
    "PRICE_LEVEL_VERY_EXPENSIVE": PriceBand.FINE,
}
"""`PRICE_LEVEL_FREE` and `PRICE_LEVEL_UNSPECIFIED` are deliberately unmapped: neither is a
restaurant price band, and mapping them onto `BUDGET` would invent a budget claim out of a
missing one."""

type NowFn = Callable[[], dt.datetime]
type Sleeper = Callable[[float], Awaitable[None]]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class PlacesVerification(BaseModel):
    """What one live Places lookup established. Never stored, never redistributed.

    A result object rather than a raw payload so the licence constraint is checkable: every
    field that can carry a fact is `Provenanced`, and the validator below refuses to construct
    one whose provenance claims anything other than `PLACES`. Mislabelling a Places value as
    OSM is the single mistake that would let it through the exporter's licence check, so it is
    rejected here, at the only place such a value is created.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    query: str = Field(description="The text query sent, verbatim, so the trace can show it.")
    fetched_at: dt.datetime
    matched: bool = Field(
        default=False,
        description="Whether Places returned a place at all. False with no degradation means "
        "the API answered and had nothing — an honest absence, not a failure.",
    )
    place_id: str | None = None
    display_name: str | None = None
    formatted_address: str | None = None
    maps_url: str | None = None

    phone: Provenanced[str] | None = None
    website: Provenanced[str] | None = None
    rating: Provenanced[float] | None = None
    price_band: Provenanced[PriceBand] | None = None
    open_now: Provenanced[bool] | None = None
    weekday_hours: tuple[Provenanced[str], ...] = ()

    degradation: Degradation | None = Field(
        default=None,
        description="Set when the lookup could not be made or failed. The run reports it; "
        "nothing here raises for an unavailable capability.",
    )

    @field_validator("fetched_at")
    @classmethod
    def _require_tz(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _every_value_is_marked_non_redistributable(self) -> PlacesVerification:
        """The licence invariant, enforced where the values are made.

        Checked against `Provenanced.redistributable` rather than against `source` directly, so
        this module and the exporter are reading the same definition of the boundary. If
        `REDISTRIBUTABLE_SOURCES` ever changed to include Places, this assertion would fail
        here rather than the sample silently becoming publishable.
        """
        values: list[Provenanced[Any]] = [
            v
            for v in (
                self.phone,
                self.website,
                self.rating,
                self.price_band,
                self.open_now,
                *self.weekday_hours,
            )
            if v is not None
        ]
        for value in values:
            if value.source is not SourceKind.PLACES:
                raise ValueError(
                    f"a Places value claims source={value.source!r}; Places values must be "
                    "labelled PLACES or they would pass the exporter's licence check"
                )
            if value.redistributable:
                raise ValueError(
                    "Places values must not be redistributable; REDISTRIBUTABLE_SOURCES and "
                    "this adapter disagree"
                )
        return self

    @property
    def ok(self) -> bool:
        return self.degradation is None and self.matched

    @property
    def result_digest(self) -> str:
        """For `ToolCallEvent.result_digest`, computed by the caller's recorder."""
        material = "|".join(
            [
                self.place_id or "",
                str(self.open_now.value if self.open_now else ""),
                str(self.rating.value if self.rating else ""),
                self.degradation.what_failed if self.degradation else "",
            ]
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def preview(self) -> str:
        """For `ToolCallEvent.result_preview`. Short by design — the trace is read by a human."""
        if self.degradation is not None:
            return f"degraded: {self.degradation.what_failed}"
        if not self.matched:
            return f"no match for {self.query!r}"
        bits = [self.display_name or self.place_id or "match"]
        if self.open_now is not None:
            bits.append("open now" if self.open_now.value else "closed now")
        if self.rating is not None:
            bits.append(f"rating {self.rating.value}")
        return ", ".join(bits)


def build_text_query(name: str, *, address: str | None = None, city: str = "San Francisco") -> str:
    """Compose the Text Search query for one restaurant.

    The address is included when known because a name alone matches chains and namesakes, and
    verifying the hours of the wrong branch is worse than not verifying them — it produces a
    confident claim about a restaurant the user is not going to. The city is appended when no
    address is available for the same reason.
    """
    stripped = name.strip()
    if not stripped:
        raise ValueError("a Places query needs a restaurant name")
    if address and address.strip():
        return f"{stripped}, {address.strip()}"
    return f"{stripped}, {city}"


def _provenanced(
    value: Any, *, fetched_at: dt.datetime, maps_url: str | None, note: str | None = None
) -> Provenanced[Any]:
    """Wrap a Places value with its provenance.

    `HIGH` confidence: unlike an OSM community edit, this is the operator-maintained record
    and it is what the user would see on Google Maps. High confidence in the *value* says
    nothing about whether it may be republished — that is `source`, which is why the two are
    separate fields.
    """
    return Provenanced[Any](
        value=value,
        source=SourceKind.PLACES,
        source_url=maps_url,
        fetched_at=fetched_at,
        confidence=Confidence.HIGH,
        note=note,
    )


def parse_place(
    place: Mapping[str, Any], *, query: str, fetched_at: dt.datetime
) -> PlacesVerification:
    """Convert one Places result into a provenanced verification.

    Tolerant of missing keys and intolerant of wrong ones: a field the field mask asked for
    may legitimately be absent (not every restaurant publishes a website), but a value of an
    unexpected type is dropped rather than coerced, because a coerced rating is a fact nobody
    stated. Unmapped price levels are dropped for the same reason.
    """
    maps_url = place.get("googleMapsUri")
    maps_url = maps_url if isinstance(maps_url, str) and maps_url.startswith("http") else None

    def wrap(value: Any, note: str | None = None) -> Provenanced[Any]:
        return _provenanced(value, fetched_at=fetched_at, maps_url=maps_url, note=note)

    phone = place.get("nationalPhoneNumber")
    website = place.get("websiteUri")
    rating = place.get("rating")
    price_level = place.get("priceLevel")
    hours = place.get("currentOpeningHours")
    hours = hours if isinstance(hours, dict) else {}
    open_now = hours.get("openNow")
    descriptions = hours.get("weekdayDescriptions")

    band = PRICE_LEVEL_TO_BAND.get(price_level) if isinstance(price_level, str) else None
    if isinstance(price_level, str) and band is None:
        log.debug("places: price level %r has no price band; dropped", price_level)

    display = place.get("displayName")
    display_text = display.get("text") if isinstance(display, dict) else None

    return PlacesVerification(
        query=query,
        fetched_at=fetched_at,
        matched=True,
        place_id=place.get("id") if isinstance(place.get("id"), str) else None,
        display_name=display_text if isinstance(display_text, str) else None,
        formatted_address=(
            place["formattedAddress"] if isinstance(place.get("formattedAddress"), str) else None
        ),
        maps_url=maps_url,
        phone=wrap(phone) if isinstance(phone, str) and phone.strip() else None,
        website=(
            wrap(website) if isinstance(website, str) and website.startswith("http") else None
        ),
        # `bool` is excluded explicitly: in Python `True` is an instance of `int`, and a
        # rating of `True` would otherwise become 1.0.
        rating=(
            wrap(float(rating))
            if isinstance(rating, int | float) and not isinstance(rating, bool)
            else None
        ),
        price_band=(
            wrap(band, note=f"mapped from Places priceLevel={price_level}") if band else None
        ),
        open_now=wrap(open_now) if isinstance(open_now, bool) else None,
        weekday_hours=tuple(
            wrap(line) for line in (descriptions or []) if isinstance(line, str) and line.strip()
        )
        if isinstance(descriptions, list)
        else (),
    )


class PlacesClient:
    """Live verification against Google Places. Holds no state between calls on purpose."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_attempts: int = MAX_ATTEMPTS,
        now: NowFn = _utcnow,
        sleep: Sleeper = asyncio.sleep,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._settings = settings
        self._client = client
        self._timeout_s = timeout_s
        self._max_attempts = max_attempts
        self._now = now
        self._sleep = sleep

    @property
    def configured(self) -> bool:
        """Whether a key is present. Read through `Settings`, never from `os.environ`."""
        return bool(self._settings.google_places_api_key)

    def _degraded(self, query: str, what_failed: str, consequence: str) -> PlacesVerification:
        now = self._now()
        log.info("places: degraded for %r: %s", query, what_failed)
        return PlacesVerification(
            query=query,
            fetched_at=now,
            matched=False,
            degradation=Degradation(
                stage="places_verification",
                what_failed=what_failed,
                consequence=consequence,
                occurred_at=now,
            ),
        )

    async def verify(self, name: str, *, address: str | None = None) -> PlacesVerification:
        """Look one restaurant up live. Returns a result; raises only on a programming error.

        Nothing is written anywhere. The caller uses the values to decide what it may say
        about this restaurant *now* and then lets the object go; persisting any part of it
        would breach the terms this module exists to respect.
        """
        query = build_text_query(name, address=address)

        if not self.configured:
            # The honest degradation, and the common one: there is no key in this checkout.
            return self._degraded(
                query,
                "GOOGLE_PLACES_API_KEY is not configured",
                "Hours, rating and phone could not be checked against a live source, so the "
                "stored snapshot is all we have and is reported with its age.",
            )

        payload = await self._search(query)
        if isinstance(payload, PlacesVerification):
            return payload

        places = payload.get("places")
        if not isinstance(places, list) or not places:
            # Not a degradation: the API answered and had nothing. "We checked and found no
            # such place" is information, and dressing it up as a failure would hide it.
            log.info("places: no match for %r", query)
            return PlacesVerification(query=query, fetched_at=self._now(), matched=False)

        first = places[0]
        if not isinstance(first, dict):
            return self._degraded(
                query,
                "Places returned a result that was not an object",
                "Live verification was skipped for this restaurant; the stored snapshot "
                "stands, with its age reported.",
            )
        return parse_place(first, query=query, fetched_at=self._now())

    async def _search(self, query: str) -> dict[str, Any] | PlacesVerification:
        """One bounded, retried HTTP call. Returns the payload, or a degradation to pass on."""
        headers = {
            "Content-Type": "application/json",
            # Sent as a header rather than a query parameter so the key cannot end up in a
            # proxy or server access log alongside the URL.
            "X-Goog-Api-Key": self._settings.google_places_api_key or "",
            "X-Goog-FieldMask": PLACES_FIELD_MASK,
        }
        body = {"textQuery": query, "maxResultCount": 1, "languageCode": "en"}

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self._timeout_s)
        try:
            for attempt in range(1, self._max_attempts + 1):
                try:
                    response = await client.post(
                        PLACES_SEARCH_URL,
                        json=body,
                        headers=headers,
                        timeout=self._timeout_s,
                    )
                    if response.status_code in RETRYABLE_STATUS:
                        raise httpx.HTTPStatusError(
                            f"HTTP {response.status_code}",
                            request=response.request,
                            response=response,
                        )
                    if response.status_code >= 400:
                        # A configuration fault. Degrade immediately: retrying a rejected key
                        # three times only delays the same answer.
                        return self._degraded(
                            query,
                            f"Places returned HTTP {response.status_code}",
                            "Live verification was unavailable for this restaurant; the "
                            "stored snapshot stands, with its age reported.",
                        )
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise ValueError("Places response was not a JSON object")
                except (httpx.HTTPError, ValueError) as exc:
                    if attempt >= self._max_attempts:
                        return self._degraded(
                            query,
                            f"Places lookup failed after {attempt} attempt(s) "
                            f"({type(exc).__name__})",
                            "Live verification was unavailable for this restaurant; the "
                            "stored snapshot stands, with its age reported.",
                        )
                    delay = 0.5 * 2 ** (attempt - 1)
                    log.warning(
                        "places: attempt %d/%d failed (%s); retrying in %.1fs",
                        attempt,
                        self._max_attempts,
                        type(exc).__name__,
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                return payload
        finally:
            if owns_client:
                await client.aclose()

        raise AssertionError("unreachable: the retry loop always returns")  # pragma: no cover
