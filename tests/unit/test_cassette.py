"""Tests for the HTTP record/replay layer.

Three properties carry the whole value of this module, and each has a test that fails loudly
if it regresses:

1. A replay produces byte-identical results with **zero** network calls, asserted on
   `route.call_count` rather than on the returned content.
2. A cassette miss in replay mode **raises**. A passthrough would make an eval look
   reproducible while quietly hitting the network, which is the failure mode that cannot be
   detected after the fact.
3. A planted key never reaches the file. Cassettes are committed, and this repository gets
   submitted.

No test here touches the network: `respx` intercepts httpcore, which sits below the custom
transport, so the transport chain under test is the real one.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx

from dinewise.config import Settings
from dinewise.tools.cassette import (
    CassetteMiss,
    CassetteMode,
    CassetteTransport,
    HttpCassette,
    canonical_url,
    cassette_key,
    was_replayed,
)

PLANTED_KEY = "tvly-dev-NOTAREALKEY1234567890abcdef"
FIXED_NOW = dt.datetime(2026, 3, 1, 12, 0, tzinfo=dt.UTC)
PAYLOAD = {"results": [{"title": "Example", "url": "https://example.test/a"}]}


def settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[arg-type]


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def cassette_at(tmp_path: Path, name: str = "unit") -> HttpCassette:
    return HttpCassette.load(tmp_path, name)


async def test_query_parameter_order_does_not_change_the_cassette_key() -> None:
    first = cassette_key("GET", "https://api.test/search?q=tacos&max=5&lang=en")
    second = cassette_key("GET", "https://api.test/search?lang=en&max=5&q=tacos")
    assert first == second


async def test_body_key_order_and_host_case_do_not_change_the_cassette_key() -> None:
    body_a = json.dumps({"query": "tacos", "max_results": 5}).encode()
    body_b = json.dumps({"max_results": 5, "query": "tacos"}).encode()
    assert cassette_key(
        "POST", "https://API.Test/search", body_a, content_type="application/json"
    ) == cassette_key(
        "post", "https://api.test:443/search", body_b, content_type="application/json"
    )


async def test_a_different_query_produces_a_different_key() -> None:
    assert cassette_key("GET", "https://api.test/s?q=tacos") != cassette_key(
        "GET", "https://api.test/s?q=ramen"
    )


async def test_canonical_url_drops_the_fragment_and_default_port() -> None:
    assert canonical_url("https://Example.test:443/menu#allergens") == "https://example.test/menu"


async def test_record_then_replay_returns_identical_results_with_no_network_calls(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    route = router.post("https://api.test/search").mock(
        return_value=httpx.Response(200, json=PAYLOAD)
    )

    recording = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=recording) as client:
        recorded = await client.post("https://api.test/search", json={"query": "tacos"})
    assert route.call_count == 1
    assert was_replayed(recorded) is False

    replaying = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.REPLAY)
    async with httpx.AsyncClient(transport=replaying) as client:
        replayed = await client.post("https://api.test/search", json={"query": "tacos"})

    assert route.call_count == 1, "replay must not reach the network"
    assert replayed.status_code == recorded.status_code
    assert replayed.json() == recorded.json()
    assert was_replayed(replayed) is True
    assert replaying.replayed_count == 1


async def test_cassette_miss_in_replay_mode_raises_instead_of_passing_through(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    route = router.get("https://api.test/absent").mock(return_value=httpx.Response(200, text="hi"))

    transport = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.REPLAY)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(CassetteMiss) as excinfo:
            await client.get("https://api.test/absent")

    assert route.call_count == 0, "a miss must not fall through to the network"
    assert "replay mode" in str(excinfo.value)
    assert "CASSETTE_MODE=record" in str(excinfo.value)


async def test_planted_api_key_does_not_appear_in_the_written_cassette(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    """Every route a key can travel by: header, query parameter, and request body."""
    router.post(url__startswith="https://api.test/search").mock(
        return_value=httpx.Response(200, json=PAYLOAD)
    )

    transport = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post(
            f"https://api.test/search?api_key={PLANTED_KEY}",
            headers={"Authorization": f"Bearer {PLANTED_KEY}"},
            json={"api_key": PLANTED_KEY, "note": f"callback uses {PLANTED_KEY}", "q": "tacos"},
        )

    written = (tmp_path / "unit.json").read_text("utf-8")
    assert PLANTED_KEY not in written
    assert "<redacted>" in written
    # The request itself still went out with the real key: redaction is a write-time
    # concern, not a mangling of the outbound call.
    assert "tacos" in written


async def test_a_cassette_recorded_with_a_key_replays_without_one(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    """Redaction happens *before* the key is derived, which is what makes CI replay work.

    If the key took part in the request's identity, a cassette recorded on a laptop with a
    Tavily key would miss in CI, where there is none - for no reason a reader could guess.
    """
    route = router.post(url__startswith="https://api.test/search").mock(
        return_value=httpx.Response(200, json=PAYLOAD)
    )
    recording = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=recording) as client:
        await client.post(f"https://api.test/search?api_key={PLANTED_KEY}", json={"query": "tacos"})

    replaying = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.REPLAY)
    async with httpx.AsyncClient(transport=replaying) as client:
        replayed = await client.post("https://api.test/search?api_key=", json={"query": "tacos"})

    assert route.call_count == 1
    assert replayed.json() == PAYLOAD


async def test_off_mode_passes_through_and_writes_nothing(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    route = router.get("https://api.test/live").mock(return_value=httpx.Response(200, text="live"))

    transport = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.OFF)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("https://api.test/live")

    assert route.call_count == 1
    assert response.text == "live"
    assert was_replayed(response) is False
    assert not (tmp_path / "unit.json").exists()


async def test_non_utf8_body_round_trips_through_base64(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    blob = bytes([0x89, 0x50, 0x4E, 0x47, 0xFF, 0xFE])
    router.get("https://api.test/blob").mock(return_value=httpx.Response(200, content=blob))

    recording = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=recording) as client:
        await client.get("https://api.test/blob")

    replaying = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.REPLAY)
    async with httpx.AsyncClient(transport=replaying) as client:
        replayed = await client.get("https://api.test/blob")
    assert replayed.content == blob


async def test_gzipped_response_is_stored_readable_and_replays_decoded(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    """A committed cassette has to be reviewable, so bodies are stored decoded."""
    import gzip

    body = json.dumps(PAYLOAD).encode()
    router.get("https://api.test/gz").mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(body),
            headers={"content-encoding": "gzip", "content-type": "application/json"},
        )
    )

    recording = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=recording) as client:
        await client.get("https://api.test/gz")

    stored = json.loads((tmp_path / "unit.json").read_text("utf-8"))
    entry = next(iter(stored["interactions"].values()))
    assert "content-encoding" not in entry["headers"]
    assert "Example" in entry["body"]

    replaying = CassetteTransport(cassette_at(tmp_path), mode=CassetteMode.REPLAY)
    async with httpx.AsyncClient(transport=replaying) as client:
        replayed = await client.get("https://api.test/gz")
    assert replayed.json() == PAYLOAD


def test_settings_spelling_live_means_passthrough() -> None:
    assert CassetteMode.from_settings(settings(cassette_mode="live")) is CassetteMode.OFF
    assert CassetteMode.from_settings(settings(cassette_mode="replay")) is CassetteMode.REPLAY
    assert CassetteMode.from_settings(settings(cassette_mode="record")) is CassetteMode.RECORD


def test_an_unknown_mode_raises_rather_than_defaulting_to_something_permissive() -> None:
    with pytest.raises(ValueError, match="unknown cassette mode"):
        CassetteMode.parse("maybe")


def test_a_missing_cassette_file_loads_as_empty_rather_than_raising(tmp_path: Path) -> None:
    cassette = HttpCassette.load(tmp_path, "never-recorded")
    assert cassette.interactions == {}
    assert cassette.get("whatever") is None


# ---- a third party's credential in a response body ------------------------------------
#
# Headers and request bodies were redacted from the start, because that is where *our* keys
# travel. A response body holds somebody else's page, and those turn out to carry credentials:
# five cassettes recorded on 2026-12-16 each contained a live Google Maps key lifted from a
# restaurant's own HTML, and cassettes are committed to a repository that gets submitted.
#
# The `AIza` branch of `_KEY_SHAPED` also had to be fixed to catch them. It was folded in with
# the `tvly`/`gsk`/`sk-` prefixes and therefore required a `-` or `_` after `AIza`, while real
# Google keys are `AIzaSy...` with no separator - so that alternative had never once matched.

# Shaped like a real Google API key (39 chars, `AIzaSy` + 33) without being one.
PLANTED_GOOGLE_KEY = "AIzaSyB" + "NotARealGoogleKey00000000000000A"


async def test_a_key_embedded_in_a_fetched_page_is_not_written_to_the_cassette(
    tmp_path: Path, router: respx.MockRouter
) -> None:
    """The real shape of the defect: we do not own this key and we still must not publish it."""
    page = (
        "<html><head><script>var cfg={mapsKey:'"
        + PLANTED_GOOGLE_KEY
        + "'};</script></head><body>Open Tue-Sun 11:00-22:00. Call (415) 555-0142.</body></html>"
    )
    router.get("https://restaurant.test/hours").mock(return_value=httpx.Response(200, text=page))

    transport = CassetteTransport(
        cassette_at(tmp_path), mode=CassetteMode.RECORD, now=lambda: FIXED_NOW
    )
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get("https://restaurant.test/hours")

    written = (tmp_path / "unit.json").read_text("utf-8")
    assert PLANTED_GOOGLE_KEY not in written
    assert "<redacted>" in written
    # The facts the researcher actually came for survive. Redaction that also removed the
    # opening hours would trade one silent defect for another.
    assert "Open Tue-Sun 11:00-22:00" in written
    assert "(415) 555-0142" in written


def test_the_key_pattern_matches_a_google_key_without_a_separator() -> None:
    """Pinned directly, because this alternative was dead for the whole life of the pattern
    and a dead branch in a redactor fails silently and reassuringly."""
    from dinewise.tools.cassette import redact_text

    assert redact_text(PLANTED_GOOGLE_KEY) == "<redacted>"
    # Not so greedy that it eats ordinary prose beginning with the same letters.
    assert redact_text("AIzaShort") == "AIzaShort"


def test_no_committed_cassette_contains_a_credential() -> None:
    """The regression test for the artifact rather than for the code.

    A correct redactor does not help a file recorded before it was correct, and the failure
    mode here is a file nobody re-reads. This walks what is actually on disk.
    """
    import re

    cassette_dir = Path(__file__).resolve().parents[2] / "evals" / "cassettes"
    pattern = re.compile(
        r"\bAIza[A-Za-z0-9_\-]{30,}\b|\b(?:tvly|gsk|sk-ant|ghp)[-_][A-Za-z0-9_\-]{8,}\b"
    )
    offenders = [
        path.name
        for path in sorted(cassette_dir.glob("*.json"))
        if pattern.search(path.read_text("utf-8"))
    ]
    assert offenders == [], f"cassettes carrying a credential: {offenders}"
