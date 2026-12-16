"""First-party restaurant website fetcher.

This module *fetches and caches*. It does not extract: parsing hours, menus and dietary
statements out of the HTML is a separate concern (WS-2b) and lives elsewhere. The output of
everything here is bytes plus metadata, which keeps the politeness and caching policy in one
auditable place and keeps the parsers free of network concerns.

Three decisions are worth recording:

1. **Robots failures fail closed.** A missing or 4xx ``robots.txt`` means the site has no
   opinion, so fetching is allowed. A 5xx or a timeout means we could not learn the site's
   opinion — and we are a guest on these servers, so we do not fetch. The asymmetry is
   deliberate: the cost of not fetching is a missing row, the cost of fetching against a
   disallow we failed to read is someone else's bandwidth.
2. **A failure produces a `FetchResult`, never a silent absence.** Hard rule 10: failures
   degrade honestly. Every skip carries a `skipped_reason`, every batch logs a summary of
   reasons, and nothing in here ever invents content for a page it could not read. If the
   fetch failed there is no HTML, full stop.
3. **`max_age` is a parameter, not a constant.** `FIELD_TTL` in `schemas.provenance` is the
   single source of truth for what "fresh" means per field; hours (7 days) and menus
   (30 days) want the same fetcher with different freshness, so the caller supplies it.

The disk cache under ``data/html_cache/`` is gitignored: raw crawl artifacts are large,
regenerable, and some pages' terms discourage redistribution.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from http import cookiejar
from pathlib import Path
from typing import Final, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from bs4.element import Tag
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dinewise.config import Settings
from dinewise.schemas import FIELD_TTL

# Ingest-time logging goes to stdlib logging, not `dinewise.trace`: the trace records an
# agent *run*, and a KB build is not one. Fetches made during a run are recorded as tool
# calls by the caller, which has the run context this module deliberately does not.
log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CACHE_DIR",
    "DEFAULT_USER_AGENT",
    "FetchPolicy",
    "FetchResult",
    "RobotsCache",
    "SiteFetcher",
    "SkippedReason",
    "discover_candidate_pages",
    "max_age_for",
    "no_cookies",
]

SkippedReason = Literal[
    "robots_disallowed",
    "not_html",
    "too_large",
    "http_error",
    "timeout",
    "network_error",
]

# Identifying, contactable through the project, and carrying no personal data. A crawler
# that will not say who it is has no business on someone else's server.
DEFAULT_USER_AGENT: Final = "DineWiseBot/0.1 (restaurant-assessment-project; non-commercial)"

DEFAULT_CACHE_DIR: Final = Path("data/html_cache")

HTML_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"text/html", "application/xhtml+xml"})

_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({429})

# Clock, sleep and "now" are injected so the per-host delay can be tested without a test
# that actually sleeps for two seconds.
type Clock = Callable[[], float]
type Sleeper = Callable[[float], Awaitable[None]]
type NowFn = Callable[[], dt.datetime]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _origin(url: str) -> str:
    """Scheme + host + non-default port. The unit that robots.txt and same-origin apply to."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    port = parts.port
    default = {"http": 80, "https": 443}.get(parts.scheme)
    netloc = host if port is None or port == default else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_content_type(raw: str | None) -> tuple[str | None, str | None]:
    """Split a Content-Type header into (lowercased mime type, charset)."""
    if not raw:
        return None, None
    parts = [p.strip() for p in raw.split(";")]
    mime = parts[0].lower() or None
    charset: str | None = None
    for param in parts[1:]:
        if param.lower().startswith("charset="):
            charset = param.split("=", 1)[1].strip().strip('"') or None
    return mime, charset


def _retry_after_seconds(raw: str | None, now: dt.datetime) -> float | None:
    """`Retry-After` as seconds, accepting both the delta and HTTP-date forms."""
    if not raw:
        return None
    value = raw.strip()
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    return max(0.0, (when - now).total_seconds())


class FetchPolicy(BaseModel):
    """How politely we crawl. Frozen so a policy cannot drift mid-crawl."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_agent: str = DEFAULT_USER_AGENT
    min_delay_s: float = Field(
        default=2.0,
        ge=0.0,
        description="Per-host floor between requests. Independent of robots' Crawl-delay; "
        "the larger of the two wins.",
    )
    max_concurrency: int = Field(
        default=4, ge=1, le=32, description="Global in-flight cap across all hosts."
    )
    timeout_s: float = Field(default=20.0, gt=0.0)
    max_bytes: int = Field(
        default=2_000_000,
        ge=1_000,
        description="Bodies larger than this are rejected. Checked against Content-Length "
        "first so an oversized page is usually never read at all.",
    )
    allowed_content_types: frozenset[str] = HTML_CONTENT_TYPES
    max_attempts: int = Field(
        default=3, ge=1, le=6, description="Total attempts, not retries. 1 disables retrying."
    )
    backoff_base_s: float = Field(default=1.0, ge=0.0)
    backoff_max_s: float = Field(
        default=30.0,
        gt=0.0,
        description="Caps computed backoff, and also caps how long a `Retry-After` we will "
        "honour: a server asking for five minutes is telling us to go away.",
    )
    robots_timeout_s: float = Field(default=10.0, gt=0.0)

    @field_validator("user_agent")
    @classmethod
    def _no_personal_data(cls, v: str) -> str:
        """Outbound headers must identify the project, not a person.

        Enforced rather than documented because a User-Agent is exactly the kind of string
        someone pastes an email address into to be helpful.
        """
        if not v.strip():
            raise ValueError("user_agent must not be blank")
        if "@" in v:
            raise ValueError("user_agent must not contain an email address")
        return v

    @classmethod
    def from_settings(cls, settings: Settings) -> FetchPolicy:
        """Build a policy from existing settings, never below the politeness floor.

        `crawl_delay_s` is shared with other ingest paths and may legitimately be lower;
        first-party site crawling takes the stricter of the two.
        """
        return cls(
            user_agent=settings.crawl_user_agent,
            min_delay_s=max(settings.crawl_delay_s, 2.0),
            timeout_s=float(settings.crawl_timeout_s),
            max_bytes=settings.crawl_max_bytes,
        )

    def backoff_s(self, attempt: int) -> float:
        """Exponential, capped. Deterministic — no jitter, because the per-host delay
        already separates our requests and determinism makes retries testable."""
        return min(self.backoff_base_s * 2.0 ** (attempt - 1), self.backoff_max_s)


class FetchResult(BaseModel):
    """The outcome of one fetch attempt — success or skip, never absence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    requested_url: str
    final_url: str = Field(description="After redirects. What provenance should cite.")
    status: int | None = None
    content_type: str | None = None
    html: str | None = None
    fetched_at: dt.datetime
    from_cache: bool = False
    skipped_reason: SkippedReason | None = None
    elapsed_ms: int = Field(default=0, ge=0)
    sha256: str | None = Field(
        default=None, description="Digest of the response body, for change detection."
    )

    @field_validator("fetched_at")
    @classmethod
    def _require_tz(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @property
    def ok(self) -> bool:
        return self.skipped_reason is None and self.html is not None

    def is_fresh(self, max_age: dt.timedelta, *, now: dt.datetime | None = None) -> bool:
        return (now or _utcnow()) - self.fetched_at <= max_age


class _RobotsEntry(BaseModel):
    """One origin's robots.txt verdict, already resolved to the three cases that matter."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    parser: RobotFileParser | None = None
    allow_all: bool = False
    disallow_all: bool = False
    reason: str = ""


class RobotsCache:
    """Fetches, parses and caches ``/robots.txt`` per origin.

    In-memory only and for the lifetime of the crawl: robots.txt changes rarely, and a stale
    *allow* that outlives the process is exactly the mistake worth avoiding.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_s: float = 10.0,
    ) -> None:
        self._client = client
        self._timeout_s = timeout_s
        self._entries: dict[str, _RobotsEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, origin: str) -> asyncio.Lock:
        lock = self._locks.get(origin)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[origin] = lock
        return lock

    async def _entry_for(self, url: str, user_agent: str) -> _RobotsEntry:
        origin = _origin(url)
        cached = self._entries.get(origin)
        if cached is not None:
            return cached
        # Per-origin lock so a burst of concurrent URLs on one host fetches robots.txt once.
        async with self._lock_for(origin):
            cached = self._entries.get(origin)
            if cached is not None:
                return cached
            entry = await self._load(origin, user_agent)
            self._entries[origin] = entry
            return entry

    async def _load(self, origin: str, user_agent: str) -> _RobotsEntry:
        robots_url = f"{origin}/robots.txt"
        try:
            response = await self._client.get(
                robots_url,
                headers={"User-Agent": user_agent, "Accept": "text/plain,*/*;q=0.5"},
                timeout=self._timeout_s,
                follow_redirects=True,
            )
        except httpx.TimeoutException:
            log.warning("robots.txt timeout for %s; failing closed (host disallowed)", origin)
            return _RobotsEntry(disallow_all=True, reason="robots_timeout")
        except httpx.RequestError as exc:
            log.warning(
                "robots.txt network error for %s (%s); failing closed (host disallowed)",
                origin,
                type(exc).__name__,
            )
            return _RobotsEntry(disallow_all=True, reason="robots_network_error")

        if response.status_code >= 500:
            log.warning(
                "robots.txt returned %s for %s; failing closed (host disallowed)",
                response.status_code,
                origin,
            )
            return _RobotsEntry(disallow_all=True, reason=f"robots_{response.status_code}")

        if response.status_code >= 400:
            # No robots.txt is not a prohibition; it is the absence of one.
            log.debug("robots.txt %s for %s; treating as allow-all", response.status_code, origin)
            return _RobotsEntry(allow_all=True, reason=f"robots_{response.status_code}")

        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())
        return _RobotsEntry(parser=parser, reason="robots_parsed")

    async def can_fetch(self, url: str, user_agent: str) -> bool:
        entry = await self._entry_for(url, user_agent)
        if entry.disallow_all:
            return False
        if entry.allow_all or entry.parser is None:
            return entry.allow_all
        return entry.parser.can_fetch(user_agent, url)

    async def crawl_delay(self, url: str, user_agent: str) -> float | None:
        """The host's declared `Crawl-delay`, if any."""
        entry = await self._entry_for(url, user_agent)
        if entry.parser is None:
            return None
        raw = entry.parser.crawl_delay(user_agent)
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None


def no_cookies() -> cookiejar.CookieJar:
    """A cookie jar that refuses to store anything, for two independent reasons.

    **Correctness.** Cookies made the crawl crash. A site set a cookie whose value contained
    `ā` (U+0101), which RFC 6265 does not permit in a cookie-octet; `httpx` stored it anyway
    and then ASCII-encoded it into a `Cookie` header on the next request to that host, raising
    `UnicodeEncodeError` before the request left the process. Six of 121 restaurants were lost
    to this on the first full crawl - fetched by `robots.txt`, killed on the landing page -
    and because the exception was logged without a traceback it looked like a parser bug for
    some time.

    **Reproducibility, which is the better reason.** A crawler reading public pages has no
    session to maintain. With a jar, page N's content can depend on what page N-1 set, so two
    runs over the same URLs need not agree, and a site can vary what it serves based on state
    we accumulated. The eval suite replays these fetches from cassettes and compares them
    against stored expectations, so a crawl that is not a pure function of its URL list is a
    crawl whose recordings cannot be trusted.

    The trade-off, stated: a site that serves content only to cookie-accepting clients will
    now fail or redirect-loop instead of being read. That shows up as a skip reason in the
    enrichment report rather than as a wrong answer, which is the right way round.
    Returns the bare `CookieJar`, not an `httpx.Cookies` wrapping it, and that distinction is
    load-bearing: given another `Cookies` instance, `httpx.Cookies.__init__` builds a *fresh*
    `CookieJar` and copies the cookies across, silently dropping the policy. Handed a plain
    jar it adopts the object. The first version of this function returned the wrapper, so the
    fix looked applied and changed nothing - which is why the test below asserts on the
    request headers rather than on the jar.
    """
    policy = cookiejar.DefaultCookiePolicy(allowed_domains=[])
    return cookiejar.CookieJar(policy=policy)


class SiteFetcher:
    """Polite async fetcher for first-party restaurant pages, with an on-disk HTML cache."""

    def __init__(
        self,
        *,
        policy: FetchPolicy | None = None,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        client: httpx.AsyncClient | None = None,
        robots: RobotsCache | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleeper = asyncio.sleep,
        now: NowFn = _utcnow,
    ) -> None:
        self.policy = policy or FetchPolicy()
        self.cache_dir = cache_dir
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(self.policy.timeout_s),
            headers={"User-Agent": self.policy.user_agent},
            cookies=no_cookies(),
        )
        self.robots = robots or RobotsCache(self._client, timeout_s=self.policy.robots_timeout_s)
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._semaphore = asyncio.Semaphore(self.policy.max_concurrency)
        # Per-host lock + next-allowed timestamp: hosts are rate limited independently, so
        # concurrent requests to *different* hosts still parallelise.
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_next_allowed: dict[str, float] = {}

    async def __aenter__(self) -> SiteFetcher:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    # ---- cache -----------------------------------------------------------------------

    def cache_key(self, url: str) -> str:
        """Cache key for a URL. Keyed by the *final* URL for stored entries."""
        return _sha256_hex(url.encode("utf-8"))

    def _body_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.html"

    def _meta_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _alias_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.alias.json"

    def _read_cache(self, requested_url: str) -> FetchResult | None:
        """Look up by requested URL, following the alias a redirect left behind.

        Entries are stored under ``sha256(final_url)``, but a caller only has the URL it
        means to request, so a redirect writes a small alias pointing at the real entry.
        """
        key = self.cache_key(requested_url)
        alias = self._alias_path(key)
        if not self._meta_path(key).exists() and alias.exists():
            try:
                key = str(json.loads(alias.read_text("utf-8"))["final_key"])
            except (OSError, ValueError, KeyError):
                return None
        meta_path, body_path = self._meta_path(key), self._body_path(key)
        if not (meta_path.exists() and body_path.exists()):
            return None
        try:
            meta = json.loads(meta_path.read_text("utf-8"))
            html = body_path.read_text("utf-8")
            return FetchResult.model_validate({**meta, "html": html, "from_cache": True})
        except (OSError, ValueError) as exc:
            log.warning("discarding unreadable cache entry %s: %s", key, exc)
            return None

    def _write_cache(self, result: FetchResult) -> None:
        if result.html is None:
            return
        key = self.cache_key(result.final_url)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._body_path(key).write_text(result.html, "utf-8")
            meta = result.model_dump(mode="json", exclude={"html", "from_cache"})
            self._meta_path(key).write_text(json.dumps(meta, indent=2, sort_keys=True), "utf-8")
            if result.final_url != result.requested_url:
                self._alias_path(self.cache_key(result.requested_url)).write_text(
                    json.dumps({"final_key": key}), "utf-8"
                )
        except OSError as exc:
            # A cache we cannot write is a performance problem, not a correctness one.
            log.warning("could not cache %s: %s", result.final_url, exc)

    # ---- politeness ---------------------------------------------------------------------

    def _host_lock(self, host: str) -> asyncio.Lock:
        lock = self._host_locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._host_locks[host] = lock
        return lock

    async def _wait_for_host_slot(self, host: str, delay_s: float) -> None:
        """Hold the host's lock only long enough to claim the next slot."""
        async with self._host_lock(host):
            now = self._clock()
            next_allowed = self._host_next_allowed.get(host)
            if next_allowed is not None and next_allowed > now:
                wait = next_allowed - now
                log.debug("per-host delay: sleeping %.2fs before next request to %s", wait, host)
                await self._sleep(wait)
                now = self._clock()
            self._host_next_allowed[host] = now + delay_s

    async def _effective_delay(self, url: str) -> float:
        declared = await self.robots.crawl_delay(url, self.policy.user_agent)
        if declared is None:
            return self.policy.min_delay_s
        return max(self.policy.min_delay_s, declared)

    # ---- fetching ---------------------------------------------------------------------

    def _skip(
        self,
        requested_url: str,
        final_url: str,
        reason: SkippedReason,
        *,
        status: int | None = None,
        content_type: str | None = None,
        elapsed_ms: int = 0,
    ) -> FetchResult:
        log.info("skipping %s: %s (status=%s)", requested_url, reason, status)
        return FetchResult(
            requested_url=requested_url,
            final_url=final_url,
            status=status,
            content_type=content_type,
            html=None,
            fetched_at=self._now(),
            skipped_reason=reason,
            elapsed_ms=elapsed_ms,
        )

    async def fetch(self, url: str, *, max_age: dt.timedelta | None = None) -> FetchResult:
        """Fetch one page, honouring robots, the cache, and the per-host delay.

        `max_age` is the freshness window for the cache; pass the `FIELD_TTL` entry for the
        field you are about to extract. `None` bypasses the cache read entirely.
        """
        if max_age is not None:
            cached = self._read_cache(url)
            if cached is not None and cached.is_fresh(max_age, now=self._now()):
                log.debug("cache hit for %s (age within %s)", url, max_age)
                return cached

        if not await self.robots.can_fetch(url, self.policy.user_agent):
            # The acceptance criterion: disallowed means no HTTP request to the path at all.
            return self._skip(url, url, "robots_disallowed")

        host = (urlsplit(url).hostname or "").lower()
        delay = await self._effective_delay(url)

        async with self._semaphore:
            result = await self._fetch_with_retries(url, host, delay)

        if result.ok:
            self._write_cache(result)
        return result

    async def _fetch_with_retries(self, url: str, host: str, delay: float) -> FetchResult:
        last: FetchResult | None = None
        for attempt in range(1, self.policy.max_attempts + 1):
            await self._wait_for_host_slot(host, delay)
            outcome, wait_s = await self._attempt(url, attempt)
            last = outcome
            if wait_s is None:
                return outcome
            log.info(
                "retrying %s in %.2fs (attempt %d/%d, reason=%s status=%s)",
                url,
                wait_s,
                attempt,
                self.policy.max_attempts,
                outcome.skipped_reason,
                outcome.status,
            )
            await self._sleep(wait_s)
        assert last is not None  # max_attempts >= 1, so the loop always ran
        return last

    async def _attempt(self, url: str, attempt: int) -> tuple[FetchResult, float | None]:
        """One HTTP attempt. Returns the result and, if it should be retried, how long to wait."""
        started = self._clock()

        def elapsed() -> int:
            return max(0, int((self._clock() - started) * 1000))

        try:
            async with self._client.stream(
                "GET",
                url,
                headers={
                    "User-Agent": self.policy.user_agent,
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                },
                timeout=self.policy.timeout_s,
                follow_redirects=True,
            ) as response:
                final_url = str(response.url)
                status = response.status_code
                mime, charset = _parse_content_type(response.headers.get("content-type"))

                def give_up(reason: SkippedReason) -> tuple[FetchResult, None]:
                    return (
                        self._skip(
                            url,
                            final_url,
                            reason,
                            status=status,
                            content_type=mime,
                            elapsed_ms=elapsed(),
                        ),
                        None,
                    )

                if status in _RETRYABLE_STATUSES or status >= 500:
                    retry_after = _retry_after_seconds(
                        response.headers.get("retry-after"), self._now()
                    )
                    exhausted = attempt >= self.policy.max_attempts
                    too_long = retry_after is not None and retry_after > self.policy.backoff_max_s
                    if too_long:
                        log.info(
                            "not retrying %s: Retry-After %.0fs exceeds the %.0fs cap",
                            url,
                            retry_after,
                            self.policy.backoff_max_s,
                        )
                    if exhausted or too_long:
                        return give_up("http_error")
                    wait = (
                        retry_after if retry_after is not None else self.policy.backoff_s(attempt)
                    )
                    return self._skip(
                        url,
                        final_url,
                        "http_error",
                        status=status,
                        content_type=mime,
                        elapsed_ms=elapsed(),
                    ), wait

                if status >= 400:
                    return give_up("http_error")

                if mime is not None and mime not in self.policy.allowed_content_types:
                    # Bail before reading: a PDF menu is not something this module handles,
                    # and there is no reason to pull it down to discover that.
                    return give_up("not_html")

                declared_length = response.headers.get("content-length")
                if (
                    declared_length is not None
                    and declared_length.isdigit()
                    and int(declared_length) > self.policy.max_bytes
                ):
                    return give_up("too_large")

                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > self.policy.max_bytes:
                        # Servers lie about (or omit) Content-Length; stop as soon as the
                        # stream proves oversized rather than buffering the whole thing.
                        return give_up("too_large")

        except httpx.TimeoutException:
            result = self._skip(url, url, "timeout", elapsed_ms=elapsed())
            if attempt >= self.policy.max_attempts:
                return result, None
            return result, self.policy.backoff_s(attempt)
        except httpx.RequestError as exc:
            # Not retried: a DNS or TLS failure is rarely transient, and hard rule 9 wants a
            # *bounded* retry, not an optimistic one.
            log.warning("network error fetching %s: %s", url, type(exc).__name__)
            return self._skip(url, url, "network_error", elapsed_ms=elapsed()), None

        raw = bytes(body)
        html = raw.decode(charset or "utf-8", errors="replace")
        return (
            FetchResult(
                requested_url=url,
                final_url=final_url,
                status=status,
                content_type=mime,
                html=html,
                fetched_at=self._now(),
                from_cache=False,
                skipped_reason=None,
                elapsed_ms=elapsed(),
                sha256=_sha256_hex(raw),
            ),
            None,
        )

    async def fetch_many(
        self,
        urls: Iterable[str],
        *,
        max_age: dt.timedelta | None = None,
    ) -> list[FetchResult]:
        """Fetch many pages concurrently. Never raises for an individual failure.

        A failure comes back as a `FetchResult` with a `skipped_reason`, in the same order as
        the input, so a caller can see exactly which pages are unfetched rather than finding
        them quietly missing.
        """
        ordered = list(urls)
        if not ordered:
            return []

        async def guarded(target: str) -> FetchResult:
            try:
                return await self.fetch(target, max_age=max_age)
            # Broad by design: a batch must not die because one URL misbehaved.
            except Exception as exc:
                log.exception("unexpected error fetching %s: %s", target, exc)
                return self._skip(target, target, "network_error")

        results = await asyncio.gather(*(guarded(u) for u in ordered))
        summary = Counter(r.skipped_reason or "ok" for r in results)
        log.info(
            "fetch_many: %d urls, %d ok, reasons=%s",
            len(results),
            summary.get("ok", 0),
            dict(sorted((k, v) for k, v in summary.items() if k != "ok")),
        )
        return list(results)


# Ranked, not merely matched: the cap is 5, so a menu page must beat an about page when a
# homepage links to both. Allergen and nutrition pages rank highest because they are the
# only first-party evidence that can support a `verified` dietary claim.
_CANDIDATE_KEYWORDS: Final[Sequence[tuple[int, tuple[str, ...]]]] = (
    (0, ("allergen", "allergy", "allergies", "nutrition", "nutritional", "dietary", "gluten")),
    (1, ("menu", "menus", "food", "dinner", "lunch", "brunch")),
    (2, ("hours", "opening", "open-hours", "schedule")),
    (3, ("contact", "visit", "location", "locations", "find-us")),
    (4, ("about", "our-story", "story")),
)

_MAX_CANDIDATES: Final = 5


def _candidate_rank(href: str, text: str) -> int | None:
    haystack = f"{href.lower()} {text.lower()}"
    for rank, keywords in _CANDIDATE_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return rank
    return None


def discover_candidate_pages(html: str, base_url: str) -> list[str]:
    """Same-origin links from a homepage that are likely to carry extractable facts.

    Same-origin is a security boundary, not a tidiness preference: following an off-site
    link would turn "we fetched the restaurant's own statement" into "we fetched something a
    page told us to", which is exactly the provenance claim the evidence ladder rests on. A
    delivery aggregator's allergen page is not the restaurant's first-party statement.

    Returns at most five absolute URLs, deduped and ranked by how useful the page is likely
    to be.
    """
    base_origin = _origin(base_url)
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    ranked: list[tuple[int, int, str]] = []

    for index, anchor in enumerate(soup.find_all("a", href=True)):
        if not isinstance(anchor, Tag):
            continue
        raw_href = anchor.get("href")
        if not isinstance(raw_href, str):
            continue
        href = raw_href.strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue

        absolute = urljoin(base_url, href)
        parts = urlsplit(absolute)
        if parts.scheme not in ("http", "https"):
            continue
        if _origin(absolute) != base_origin:
            continue

        # Fragments address a position in one document, not a different page.
        normalised = urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))
        if normalised in seen or normalised.rstrip("/") == base_url.rstrip("/"):
            continue

        rank = _candidate_rank(href, anchor.get_text(" ", strip=True))
        if rank is None:
            continue

        seen.add(normalised)
        ranked.append((rank, index, normalised))

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [url for _, _, url in ranked[:_MAX_CANDIDATES]]


def max_age_for(field: str) -> dt.timedelta:
    """Freshness window for a KB field, from the single source of truth in `provenance`.

    A convenience so callers write `max_age_for("hours")` instead of importing `FIELD_TTL`
    and getting the key wrong; unknown fields raise rather than defaulting to something
    permissive.
    """
    try:
        return FIELD_TTL[field]
    except KeyError as exc:
        raise KeyError(f"no TTL defined for field {field!r}; add it to FIELD_TTL") from exc
