"""Tests for the Google Places live-verification adapter.

The adapter's defining constraint is a licence one: Places values are fetched per request,
used, and discarded, never persisted. So the suite asserts the *absence* of a write path as
well as the presence of the right labels — `test_the_module_cannot_reach_the_database` is a
structural test, because a comment promising not to persist something is not an enforcement
mechanism.

The second theme is honest degradation. With no key configured the adapter must return a
`Degradation` and make no outbound request at all; a configuration gap should cost confidence
in one field, not the whole answer, and it must not leak a request to a paid API either.

No live API call is made anywhere here, and none can be: `respx` intercepts httpx and the
response bodies are handwritten against the documented Places (New) `searchText` shape. There
is no key available in this checkout, so nothing in this file has been checked against the
real API.
"""

from __future__ import annotations

import ast
import datetime as dt
import pathlib
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError

from dinewise.config import Settings
from dinewise.kb.sources import places as places_module
from dinewise.kb.sources.places import (
    PLACES_SEARCH_URL,
    PlacesClient,
    PlacesVerification,
    build_text_query,
    parse_place,
)
from dinewise.schemas import Confidence, PriceBand, Provenanced, SourceKind

NOW = dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC)

#: A handwritten `places:searchText` response in the documented shape. Not a recording of a
#: real restaurant: the values are deliberately unresolvable, because a fixture carrying a
#: real phone number is a fixture that can be mistaken for collected data.
PLACE_PAYLOAD: dict[str, Any] = {
    "places": [
        {
            "id": "ChIJtest_place_id",
            "displayName": {"text": "Example Taqueria", "languageCode": "en"},
            "formattedAddress": "1 Example St, San Francisco, CA 94124, USA",
            "googleMapsUri": "https://maps.google.com/?cid=1",
            "nationalPhoneNumber": "(415) 555-0123",
            "websiteUri": "https://example.invalid/taqueria",
            "rating": 4.3,
            "priceLevel": "PRICE_LEVEL_MODERATE",
            "currentOpeningHours": {
                "openNow": True,
                "weekdayDescriptions": ["Monday: 11:00 AM – 9:00 PM", "Tuesday: Closed"],
            },
        }
    ]
}


def _settings(key: str | None = "test-key") -> Settings:
    return Settings(google_places_api_key=key)


def _client(
    settings: Settings, http: httpx.AsyncClient, sleeps: list[float] | None = None
) -> PlacesClient:
    async def sleeper(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return PlacesClient(settings, client=http, now=lambda: NOW, sleep=sleeper)


# ---------------------------------------------------------------------------
# The licence constraint
# ---------------------------------------------------------------------------


class TestValuesAreNeverPersistable:
    def test_the_module_cannot_reach_the_database(self) -> None:
        """The never-persist rule, enforced structurally. A function here that took a session
        would make "fetched, used, discarded" a convention rather than a property, and a
        convention is one careless import away from a bulk-collected Places database."""
        source = pathlib.Path(places_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        assert not [name for name in imported if name.startswith("dinewise.db")]
        assert "sqlalchemy" not in {name.split(".")[0] for name in imported}

    def test_no_public_callable_accepts_a_session(self) -> None:
        """The same rule from the other direction: not even an optional session parameter,
        which is how a "just for caching" write path usually arrives."""
        source = pathlib.Path(places_module.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                names = [a.arg for a in node.args.args + node.args.kwonlyargs]
                assert not [n for n in names if "session" in n], node.name

    def test_every_returned_value_is_marked_non_redistributable(self) -> None:
        """The exporter refuses values whose provenance says they may not be republished, so
        this label is what keeps a Places value out of the committed sample if one ever
        reaches the database."""
        result = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW)
        values = [result.phone, result.website, result.rating, result.price_band, result.open_now]
        assert all(v is not None for v in values)
        for value in [*values, *result.weekday_hours]:
            assert value is not None
            assert value.source is SourceKind.PLACES
            assert value.redistributable is False

    def test_a_value_mislabelled_as_osm_cannot_be_constructed(self) -> None:
        """Mislabelling is the only way a Places value gets past the exporter's licence check,
        so it is rejected at the one place such values are created."""
        with pytest.raises(ValidationError, match="must be labelled PLACES"):
            PlacesVerification(
                query="q",
                fetched_at=NOW,
                matched=True,
                phone=Provenanced[str](
                    value="+14155550123",
                    source=SourceKind.OSM,
                    source_url="https://www.openstreetmap.org/node/1",
                    fetched_at=NOW,
                ),
            )


# ---------------------------------------------------------------------------
# Degrading honestly
# ---------------------------------------------------------------------------


class TestNoKeyConfigured:
    @respx.mock
    async def test_it_returns_a_degradation_rather_than_raising(self) -> None:
        """An optional capability that raises takes the whole answer down with it. The stored
        snapshot is still a usable answer, provided its age is reported."""
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(None), http).verify("Example Taqueria")
        assert result.degradation is not None
        assert "GOOGLE_PLACES_API_KEY" in result.degradation.what_failed
        assert result.ok is False

    @respx.mock
    async def test_it_makes_no_request_at_all(self) -> None:
        """ "We decided not to call" and "we called and it failed" are different facts, and
        only one of them is free. A keyless request would also be a 403 on someone's quota."""
        route = respx.post(PLACES_SEARCH_URL).mock(return_value=httpx.Response(200, json={}))
        async with httpx.AsyncClient() as http:
            await _client(_settings(None), http).verify("Example Taqueria")
        assert route.called is False

    @respx.mock
    async def test_the_degradation_says_what_the_user_loses(self) -> None:
        """`Degradation.consequence` is shown to the user. "Places unavailable" tells them
        nothing about whether to trust the hours they were given."""
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(None), http).verify("Example Taqueria")
        assert result.degradation is not None
        assert "snapshot" in result.degradation.consequence


class TestFailureHandling:
    @respx.mock
    async def test_a_403_is_not_retried(self) -> None:
        """A rejected key is a configuration fault. Retrying it three times delays the same
        answer and spends the request budget of a user-facing call on a certainty."""
        route = respx.post(PLACES_SEARCH_URL).mock(return_value=httpx.Response(403))
        sleeps: list[float] = []
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(), http, sleeps).verify("Example Taqueria")
        assert route.call_count == 1
        assert sleeps == []
        assert result.degradation is not None

    @respx.mock
    async def test_a_503_is_retried_and_can_succeed(self) -> None:
        """Hard rule 9 wants a bounded retry, and a single transient 503 should not cost the
        verification that the user is waiting for."""
        route = respx.post(PLACES_SEARCH_URL).mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json=PLACE_PAYLOAD)]
        )
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(), http, []).verify("Example Taqueria")
        assert route.call_count == 2
        assert result.ok is True

    @respx.mock
    async def test_retries_are_bounded(self) -> None:
        """Unbounded retrying against a degraded upstream is how a 10s timeout becomes a
        30s page load."""
        route = respx.post(PLACES_SEARCH_URL).mock(return_value=httpx.Response(503))
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(), http, []).verify("Example Taqueria")
        assert route.call_count == 3
        assert result.degradation is not None

    @respx.mock
    async def test_a_timeout_degrades_rather_than_propagating(self) -> None:
        respx.post(PLACES_SEARCH_URL).mock(side_effect=httpx.ConnectTimeout("too slow"))
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(), http, []).verify("Example Taqueria")
        assert result.degradation is not None
        assert result.matched is False

    @respx.mock
    async def test_an_empty_result_is_not_a_degradation(self) -> None:
        """The API answered and had nothing. Dressing an honest absence up as a failure hides
        a real finding — that the restaurant we hold is not the one Google knows about."""
        respx.post(PLACES_SEARCH_URL).mock(return_value=httpx.Response(200, json={"places": []}))
        async with httpx.AsyncClient() as http:
            result = await _client(_settings(), http).verify("Example Taqueria")
        assert result.degradation is None
        assert result.matched is False


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


class TestRequestShape:
    @respx.mock
    async def test_the_api_key_travels_in_a_header_not_the_url(self) -> None:
        """A key in a query string ends up in proxy and server access logs next to the URL."""
        route = respx.post(PLACES_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=PLACE_PAYLOAD)
        )
        async with httpx.AsyncClient() as http:
            await _client(_settings("secret-key"), http).verify("Example Taqueria")
        request = route.calls[0].request
        assert request.headers["X-Goog-Api-Key"] == "secret-key"
        assert "secret-key" not in str(request.url)

    @respx.mock
    async def test_a_field_mask_is_always_sent(self) -> None:
        """Places (New) rejects a request without one, and bills by the fields requested; an
        over-broad mask would also pull down data we would then have to avoid storing."""
        route = respx.post(PLACES_SEARCH_URL).mock(
            return_value=httpx.Response(200, json=PLACE_PAYLOAD)
        )
        async with httpx.AsyncClient() as http:
            await _client(_settings(), http).verify("Example Taqueria")
        assert route.calls[0].request.headers["X-Goog-FieldMask"]

    def test_the_query_includes_the_address_when_known(self) -> None:
        """A name alone matches chains and namesakes, and confidently verifying the hours of
        the wrong branch is worse than not verifying them at all."""
        query = build_text_query("Example Taqueria", address="1 Example St")
        assert query == "Example Taqueria, 1 Example St"

    def test_the_query_falls_back_to_the_city(self) -> None:
        assert build_text_query("Example Taqueria") == "Example Taqueria, San Francisco"

    def test_a_blank_name_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="needs a restaurant name"):
            build_text_query("   ")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


class TestParsing:
    def test_fields_are_read_from_the_documented_shape(self) -> None:
        result = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW)
        assert result.place_id == "ChIJtest_place_id"
        assert result.display_name == "Example Taqueria"
        assert result.phone is not None and result.phone.value == "(415) 555-0123"
        assert result.open_now is not None and result.open_now.value is True
        assert len(result.weekday_hours) == 2

    def test_an_unmapped_price_level_is_dropped_not_coerced(self) -> None:
        """`PRICE_LEVEL_FREE` is not a restaurant price band. Mapping it onto `BUDGET` would
        invent a budget claim out of a missing one, and budget is a hard filter."""
        place = {**PLACE_PAYLOAD["places"][0], "priceLevel": "PRICE_LEVEL_FREE"}
        assert parse_place(place, query="q", fetched_at=NOW).price_band is None

    def test_a_mapped_price_level_records_the_mapping(self) -> None:
        """The band is ours, the level is Google's. Without the note, a reviewer reading the
        trace cannot tell which of the two they are looking at."""
        band = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW).price_band
        assert band is not None
        assert band.value is PriceBand.MODERATE
        assert band.note is not None and "priceLevel" in band.note

    def test_a_missing_field_is_absent_rather_than_invented(self) -> None:
        """Not every restaurant publishes a website. An empty string or a placeholder would
        look like a verified contact detail, which is the failure the brief tests for."""
        place = {"id": "x", "displayName": {"text": "Example Taqueria"}}
        result = parse_place(place, query="q", fetched_at=NOW)
        assert result.website is None
        assert result.phone is None
        assert result.rating is None

    def test_a_non_numeric_rating_is_dropped(self) -> None:
        """Coercing it would publish a rating nobody stated."""
        place = {**PLACE_PAYLOAD["places"][0], "rating": "excellent"}
        assert parse_place(place, query="q", fetched_at=NOW).rating is None

    def test_values_carry_high_confidence_and_the_maps_url(self) -> None:
        """Confidence is about the value; `source` is about the licence. Keeping them separate
        is what lets an operator-maintained record be trusted and still never republished."""
        result = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW)
        assert result.phone is not None
        assert result.phone.confidence is Confidence.HIGH
        assert result.phone.source_url == "https://maps.google.com/?cid=1"


class TestTraceSupport:
    def test_the_preview_summarises_without_dumping_the_payload(self) -> None:
        """A tool-call preview is read by a human scanning a trace; a full payload drowns it."""
        result = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW)
        preview = result.preview()
        assert "Example Taqueria" in preview
        assert len(preview) < 120

    def test_a_degraded_result_digests_differently_from_a_match(self) -> None:
        """A replayed run compares digests. If a degradation digested like a successful
        lookup, a run that verified nothing would be indistinguishable from one that did."""
        matched = parse_place(PLACE_PAYLOAD["places"][0], query="q", fetched_at=NOW)
        degraded = PlacesVerification(query="q", fetched_at=NOW, matched=False)
        assert matched.result_digest != degraded.result_digest
