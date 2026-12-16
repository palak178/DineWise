"""Tests for the first-party website fetcher.

The acceptance criterion for this module is the robots path: a `Disallow` must produce a
skipped result **and no HTTP request at all**, which is why several tests assert on
`route.called` rather than only on the returned object. "We decided not to fetch it" and "we
fetched it and then discarded it" look identical from the result and are not the same thing
from the server's point of view.

No test touches the network: `respx` intercepts httpx, and the clock and sleeper are
injected so the per-host delay is asserted rather than waited out.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import respx

from dinewise.config import Settings
from dinewise.kb.sources.site import (
    DEFAULT_USER_AGENT,
    FetchPolicy,
    FetchResult,
    RobotsCache,
    SiteFetcher,
    discover_candidate_pages,
    max_age_for,
    no_cookies,
)

HOURS_TTL = max_age_for("hours")
PAGE_HTML = "<html><body><h1>Dinner</h1></body></html>"
FIXED_NOW = dt.datetime(2026, 3, 1, 12, 0, tzinfo=dt.UTC)


class FakeClock:
    """A monotonic clock that only moves when something sleeps."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


class RecordingSleeper:
    """Records awaited durations and advances the fake clock instead of blocking."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        self.clock.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sleeper(clock: FakeClock) -> RecordingSleeper:
    return RecordingSleeper(clock)


@pytest.fixture
def mock_router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def build_fetcher(
    tmp_path: Path,
    clock: FakeClock,
    sleeper: RecordingSleeper,
    *,
    policy: FetchPolicy | None = None,
    now: dt.datetime = FIXED_NOW,
) -> SiteFetcher:
    return SiteFetcher(
        policy=policy or FetchPolicy(),
        cache_dir=tmp_path / "html_cache",
        clock=clock,
        sleep=sleeper,
        now=lambda: now,
    )


def allow_all_robots(router: respx.MockRouter, origin: str) -> respx.Route:
    return router.get(f"{origin}/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nAllow: /\n")
    )


# ---------------------------------------------------------------------------------------
# robots.txt — the acceptance criterion
# ---------------------------------------------------------------------------------------


async def test_disallowed_path_is_skipped_without_any_request_to_it(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /menu\n")
    )
    menu_route = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "robots_disallowed"
    assert result.html is None
    assert result.status is None
    assert not menu_route.called, "a disallowed path must never be requested"


async def test_allowed_path_on_a_site_that_disallows_another_path_is_fetched(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /menu\n")
    )
    mock_router.get("https://example.com/hours").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/hours", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.ok
    assert result.html == PAGE_HTML


async def test_missing_robots_txt_means_allowed(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(return_value=httpx.Response(404))
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason is None
    assert result.html == PAGE_HTML
    assert page.called


async def test_robots_txt_server_error_fails_closed(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(return_value=httpx.Response(503))
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "robots_disallowed"
    assert not page.called


async def test_robots_txt_timeout_fails_closed(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(side_effect=httpx.ConnectTimeout)
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "robots_disallowed"
    assert not page.called


async def test_robots_txt_is_fetched_once_per_origin(mock_router: respx.MockRouter) -> None:
    robots = allow_all_robots(mock_router, "https://example.com")
    async with httpx.AsyncClient() as client:
        cache = RobotsCache(client)
        assert await cache.can_fetch("https://example.com/a", DEFAULT_USER_AGENT)
        assert await cache.can_fetch("https://example.com/b", DEFAULT_USER_AGENT)
    assert robots.call_count == 1


# ---------------------------------------------------------------------------------------
# Politeness
# ---------------------------------------------------------------------------------------


async def test_second_fetch_to_the_same_host_waits_the_min_delay(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    mock_router.get(url__startswith="https://example.com/page").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=2.0))
    try:
        await fetcher.fetch("https://example.com/page1", max_age=HOURS_TTL)
        await fetcher.fetch("https://example.com/page2", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert sleeper.calls == [pytest.approx(2.0)]


async def test_requests_to_different_hosts_do_not_wait_for_each_other(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    for origin in ("https://a.example", "https://b.example"):
        allow_all_robots(mock_router, origin)
        mock_router.get(f"{origin}/menu").mock(return_value=httpx.Response(200, html=PAGE_HTML))

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        await fetcher.fetch("https://a.example/menu", max_age=HOURS_TTL)
        await fetcher.fetch("https://b.example/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert sleeper.calls == []


async def test_robots_crawl_delay_overrides_a_shorter_min_delay(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    mock_router.get("https://example.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nCrawl-delay: 5\nAllow: /\n")
    )
    mock_router.get(url__startswith="https://example.com/page").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=2.0))
    try:
        await fetcher.fetch("https://example.com/page1", max_age=HOURS_TTL)
        await fetcher.fetch("https://example.com/page2", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert sleeper.calls == [pytest.approx(5.0)]


def test_user_agent_may_not_carry_an_email_address() -> None:
    with pytest.raises(ValueError, match="email address"):
        FetchPolicy(user_agent="DineWiseBot/0.1 (someone@example.com)")


def test_policy_from_settings_never_goes_below_the_politeness_floor() -> None:
    policy = FetchPolicy.from_settings(Settings(crawl_delay_s=0.1))
    assert policy.min_delay_s == 2.0
    assert "@" not in policy.user_agent


# ---------------------------------------------------------------------------------------
# Content rejection
# ---------------------------------------------------------------------------------------


async def test_pdf_content_type_is_skipped_and_its_body_is_not_stored(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    mock_router.get("https://example.com/menu.pdf").mock(
        return_value=httpx.Response(
            200, content=b"%PDF-1.7 ...", headers={"Content-Type": "application/pdf"}
        )
    )

    cache_dir = tmp_path / "html_cache"
    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu.pdf", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "not_html"
    assert result.html is None
    assert result.content_type == "application/pdf"
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


async def test_oversized_content_length_is_rejected(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    mock_router.get("https://example.com/huge").mock(
        return_value=httpx.Response(
            200,
            html=PAGE_HTML,
            headers={"Content-Type": "text/html", "Content-Length": "99999999"},
        )
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(max_bytes=10_000))
    try:
        result = await fetcher.fetch("https://example.com/huge", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "too_large"
    assert result.html is None


async def test_oversized_body_is_rejected_even_without_a_content_length(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    big = b"<html>" + b"x" * 50_000
    mock_router.get("https://example.com/huge").mock(
        return_value=httpx.Response(
            200, stream=httpx.ByteStream(big), headers={"Content-Type": "text/html"}
        )
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(max_bytes=10_000))
    try:
        result = await fetcher.fetch("https://example.com/huge", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "too_large"
    assert result.html is None


async def test_client_error_is_reported_as_http_error_and_not_retried(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    route = mock_router.get("https://example.com/gone").mock(return_value=httpx.Response(404))

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/gone", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason == "http_error"
    assert result.status == 404
    assert route.call_count == 1


# ---------------------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------------------


async def test_429_with_retry_after_is_retried_once_then_succeeds(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    route = mock_router.get("https://example.com/menu").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, html=PAGE_HTML),
        ]
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=0.0))
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.ok
    assert result.status == 200
    assert route.call_count == 2
    assert pytest.approx(1.0) in sleeper.calls, "Retry-After must be honoured"


async def test_retries_are_bounded_and_the_failure_is_reported(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    route = mock_router.get("https://example.com/menu").mock(return_value=httpx.Response(503))

    fetcher = build_fetcher(
        tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=0.0, max_attempts=3)
    )
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert route.call_count == 3
    assert result.skipped_reason == "http_error"
    assert result.status == 503
    assert result.html is None


async def test_timeout_is_retried_then_reported_as_timeout(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    route = mock_router.get("https://example.com/menu").mock(side_effect=httpx.ReadTimeout)

    fetcher = build_fetcher(
        tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=0.0, max_attempts=2)
    )
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert route.call_count == 2
    assert result.skipped_reason == "timeout"


async def test_network_error_is_reported_and_not_retried(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    route = mock_router.get("https://example.com/menu").mock(
        side_effect=httpx.ConnectError("dns failure")
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=0.0))
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert route.call_count == 1
    assert result.skipped_reason == "network_error"
    assert result.html is None


# ---------------------------------------------------------------------------------------
# Redirects and caching
# ---------------------------------------------------------------------------------------


async def test_redirect_is_followed_and_the_final_url_is_recorded(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(301, headers={"Location": "https://example.com/food"})
    )
    mock_router.get("https://example.com/food").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.requested_url == "https://example.com/menu"
    assert result.final_url == "https://example.com/food"
    assert result.ok


async def test_cache_hit_within_max_age_makes_no_http_request(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    robots = allow_all_robots(mock_router, "https://example.com")
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    first = build_fetcher(tmp_path, clock, sleeper)
    try:
        fresh = await first.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await first.aclose()
    assert fresh.from_cache is False
    assert page.call_count == 1

    page.reset()
    robots.reset()
    # A day later, well inside the 7-day hours TTL.
    second = build_fetcher(tmp_path, clock, sleeper, now=FIXED_NOW + dt.timedelta(days=1))
    try:
        cached = await second.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await second.aclose()

    assert cached.from_cache is True
    assert cached.html == PAGE_HTML
    assert cached.sha256 == fresh.sha256
    assert page.call_count == 0
    assert robots.call_count == 0, "a cache hit must not even consult robots.txt"


async def test_expired_cache_entry_is_refetched(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    first = build_fetcher(tmp_path, clock, sleeper)
    try:
        await first.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await first.aclose()

    # Eight days later: past the 7-day hours TTL.
    second = build_fetcher(tmp_path, clock, sleeper, now=FIXED_NOW + dt.timedelta(days=8))
    try:
        refetched = await second.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await second.aclose()

    assert refetched.from_cache is False
    assert page.call_count == 2


async def test_a_skipped_fetch_is_never_cached(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    allow_all_robots(mock_router, "https://example.com")
    page = mock_router.get("https://example.com/menu").mock(return_value=httpx.Response(500))

    policy = FetchPolicy(min_delay_s=0.0, max_attempts=1)
    first = build_fetcher(tmp_path, clock, sleeper, policy=policy)
    try:
        await first.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await first.aclose()

    second = build_fetcher(tmp_path, clock, sleeper, policy=policy)
    try:
        again = await second.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await second.aclose()

    assert again.from_cache is False
    assert page.call_count == 2, "a failure must not be cached as if it were content"


def test_fetch_result_rejects_a_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FetchResult(
            requested_url="https://example.com/",
            final_url="https://example.com/",
            fetched_at=dt.datetime(2026, 3, 1, 12, 0),  # naive: the point of the test
        )


# ---------------------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------------------


async def test_fetch_many_returns_a_result_for_every_url_including_the_failure(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    for origin in ("https://a.example", "https://b.example", "https://c.example"):
        allow_all_robots(mock_router, origin)
    mock_router.get("https://a.example/menu").mock(return_value=httpx.Response(200, html=PAGE_HTML))
    mock_router.get("https://b.example/menu").mock(side_effect=httpx.ConnectError("boom"))
    mock_router.get("https://c.example/menu").mock(return_value=httpx.Response(200, html=PAGE_HTML))

    urls = [
        "https://a.example/menu",
        "https://b.example/menu",
        "https://c.example/menu",
    ]
    fetcher = build_fetcher(tmp_path, clock, sleeper, policy=FetchPolicy(min_delay_s=0.0))
    try:
        results = await fetcher.fetch_many(urls, max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert [r.requested_url for r in results] == urls
    assert [r.skipped_reason for r in results] == [None, "network_error", None]


async def test_fetch_many_with_no_urls_returns_no_results(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper
) -> None:
    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        assert await fetcher.fetch_many([]) == []
    finally:
        await fetcher.aclose()


# ---------------------------------------------------------------------------------------
# Candidate page discovery
# ---------------------------------------------------------------------------------------

HOMEPAGE = """
<html><body>
  <a href="/menu">Our Menu</a>
  <a href="/allergens">Allergen information</a>
  <a href="/opening-hours">Hours</a>
  <a href="/contact">Contact us</a>
  <a href="https://evil.example.com/menu">Order on Partner</a>
  <a href="/careers">Careers</a>
  <a href="#top">Back to top</a>
  <a href="mailto:hi@example.com">Email</a>
</body></html>
"""


def test_discover_candidate_pages_finds_menu_and_allergen_pages() -> None:
    found = discover_candidate_pages(HOMEPAGE, "https://example.com/")
    assert "https://example.com/menu" in found
    assert "https://example.com/allergens" in found
    assert "https://example.com/opening-hours" in found


def test_discover_candidate_pages_excludes_cross_origin_links() -> None:
    found = discover_candidate_pages(HOMEPAGE, "https://example.com/")
    assert all(url.startswith("https://example.com/") for url in found)
    assert "https://evil.example.com/menu" not in found


def test_discover_candidate_pages_excludes_irrelevant_and_non_http_links() -> None:
    found = discover_candidate_pages(HOMEPAGE, "https://example.com/")
    assert "https://example.com/careers" not in found
    assert not any(url.startswith("mailto:") for url in found)
    assert not any("#" in url for url in found)


def test_discover_candidate_pages_caps_at_five_and_prefers_dietary_pages() -> None:
    links = (
        "".join(f'<a href="/menu-{i}">Menu {i}</a>' for i in range(12))
        + '<a href="/allergen-guide">Allergens</a>'
    )
    found = discover_candidate_pages(f"<html><body>{links}</body></html>", "https://example.com/")
    assert len(found) == 5
    assert found[0] == "https://example.com/allergen-guide"


def test_discover_candidate_pages_dedupes_and_absolutises_relative_links() -> None:
    html = """
    <html><body>
      <a href="menu">Menu</a>
      <a href="/menu">Menu again</a>
      <a href="/menu#starters">Starters</a>
    </body></html>
    """
    found = discover_candidate_pages(html, "https://example.com/")
    assert found == ["https://example.com/menu"]


def test_discover_candidate_pages_on_a_page_with_no_links_returns_nothing() -> None:
    assert (
        discover_candidate_pages("<html><body><p>Hello</p></body></html>", "https://x.test/") == []
    )


# ---------------------------------------------------------------------------------------
# Cookies — a regression suite, written after the first full crawl lost six restaurants
# ---------------------------------------------------------------------------------------


async def test_a_cookie_with_a_non_ascii_value_does_not_break_the_next_request(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    """The exact failure from the first full crawl, in miniature.

    A real site set a cookie whose value contained `ā` (U+0101). `httpx` stored it, then
    ASCII-encoded it into a `Cookie` header on the next request to that host and raised
    `UnicodeEncodeError` before the request left the process. Six of 121 restaurants were lost
    this way - the `robots.txt` fetch succeeded, the landing page never happened.

    Asserted on the fetch result rather than on the jar, because what matters is that the page
    comes back, not how.
    """
    mock_router.get("https://example.com/robots.txt").mock(
        return_value=httpx.Response(
            200,
            text="User-agent: *\nAllow: /\n",
            # Raw bytes, because that is what a server sends and because httpx refuses to
            # *build* a header whose str value is non-ASCII - the asymmetry is the whole bug:
            # permissive decoding on the way in, strict encoding on the way out.
            headers=[(b"Set-Cookie", "sess=kāore; Path=/".encode())],
        )
    )
    mock_router.get("https://example.com/").mock(return_value=httpx.Response(200, html=PAGE_HTML))

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        result = await fetcher.fetch("https://example.com/", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert result.skipped_reason is None
    assert result.status == 200
    assert result.html is not None


async def test_no_cookie_is_ever_sent_back_to_the_site_that_set_it(
    tmp_path: Path, clock: FakeClock, sleeper: RecordingSleeper, mock_router: respx.MockRouter
) -> None:
    """Reproducibility, the better of the two reasons for dropping cookies.

    With a jar, what a site serves on page 2 can depend on what it set on page 1, so two runs
    over the same URL list need not agree - and the eval suite replays these fetches from
    cassettes against stored expectations.
    """
    mock_router.get("https://example.com/robots.txt").mock(
        return_value=httpx.Response(
            200, text="User-agent: *\nAllow: /\n", headers={"Set-Cookie": "sess=abc123; Path=/"}
        )
    )
    page = mock_router.get("https://example.com/menu").mock(
        return_value=httpx.Response(200, html=PAGE_HTML)
    )

    fetcher = build_fetcher(tmp_path, clock, sleeper)
    try:
        await fetcher.fetch("https://example.com/menu", max_age=HOURS_TTL)
    finally:
        await fetcher.aclose()

    assert page.called
    assert "cookie" not in {k.lower() for k in page.calls[0].request.headers}


def test_the_no_cookie_jar_refuses_to_store_anything() -> None:
    """A direct test of the policy, so a future change to the jar fails here with a clear
    cause rather than somewhere downstream with a confusing one."""
    cookies = httpx.Cookies(no_cookies())
    response = httpx.Response(
        200,
        headers={"Set-Cookie": "sess=abc123; Path=/"},
        request=httpx.Request("GET", "https://example.com/"),
    )
    cookies.extract_cookies(response)
    assert len(cookies.jar) == 0
