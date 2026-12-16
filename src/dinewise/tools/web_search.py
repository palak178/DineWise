"""Web search for the researcher node.

Search here means *links with snippets*, never an answer. The tool returns a ranked list of
`SearchResult` and nothing else, because the moment a provider's synthesized answer is
allowed into the pipeline, the evidence ladder in `safety/dietary.py` is grading prose
written by a third party instead of a quoted first-party statement. Tavily will happily
return an `answer` field; this module asks it not to, and ignores it if it arrives anyway.

Four decisions are worth recording:

1. **Provider-agnostic, with a keyless fallback.** Tavily when a key is configured,
   DuckDuckGo when not. The brief's reviewer may have no Tavily key, and a capability that
   disappears without a key is a capability that cannot be assessed. The fallback is worse —
   fewer results, no relevance scoring — so it is reported as a `Degradation` on every
   response rather than being quietly equivalent (hard rule 10).
2. **The model writes the query; the tool does not rewrite it.** Query rewriting inside the
   tool would make the trace lie about what was searched for.
3. **Caps truncate, they do not raise.** Exceeding the result cap, the query cap or the
   wall-clock budget returns what was gathered with `truncated=True` and a reason. A raise
   would discard evidence already paid for; silently returning less would misreport coverage.
4. **Nothing is persisted.** Search results are evidence handed to the verifier, not KB rows:
   they are not first-party, so they can never satisfy an allergy claim on their own, and
   writing them to the KB would launder that distinction away.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import time
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup
from bs4.element import Tag
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dinewise.config import Settings
from dinewise.schemas import Confidence, Degradation, Provenanced, SourceKind
from dinewise.tools.cassette import was_replayed

log = logging.getLogger(__name__)

__all__ = [
    "DUCKDUCKGO_ENDPOINT",
    "TAVILY_ENDPOINT",
    "SearchBackend",
    "SearchLimits",
    "SearchResponse",
    "SearchResult",
    "WebSearchTool",
    "web_search_tool_definition",
]

TAVILY_ENDPOINT: Final = "https://api.tavily.com/search"

# The keyless HTML endpoint. The JSON "Instant Answer" API returns no organic results at
# all, so there is no keyless JSON option to prefer; scraping this page is the honest cost
# of having a fallback that needs no account.
DUCKDUCKGO_ENDPOINT: Final = "https://html.duckduckgo.com/html/"

_PREVIEW_RESULTS: Final = 3

type NowFn = Callable[[], dt.datetime]
type Clock = Callable[[], float]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class SearchBackend(StrEnum):
    """Which provider produced a result. Recorded per result, not just per run, so a mixed
    response (one query degraded mid-run) still says where each row came from."""

    TAVILY = "tavily"
    DUCKDUCKGO = "duckduckgo"


class SearchResult(BaseModel):
    """One search hit. Frozen: a result is evidence, and evidence does not get edited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    url: str
    snippet: str = Field(
        default="",
        max_length=600,
        description="The provider's extract. Not a claim — it is only ever a pointer to a "
        "page the fetcher may then read first-party.",
    )
    rank: int = Field(ge=1, description="1-based position within its query's result list.")
    source: SearchBackend
    fetched_at: dt.datetime

    @field_validator("fetched_at")
    @classmethod
    def _require_tz(cls, v: dt.datetime) -> dt.datetime:
        if v.tzinfo is None:
            raise ValueError("fetched_at must be timezone-aware")
        return v

    @field_validator("url")
    @classmethod
    def _http_only(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"search result url must be http(s), got {v!r}")
        return v

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()

    def to_provenance(self) -> Provenanced[str]:
        """The snippet as a provenanced value.

        `LOW` confidence and `WEB_SEARCH`, always: a search snippet is a third party's
        paraphrase of a page. `REDISTRIBUTABLE_SOURCES` excludes `WEB_SEARCH`, so this value
        can be used as evidence within a run and still never reach the committed KB.
        """
        return Provenanced[str](
            value=self.snippet,
            source=SourceKind.WEB_SEARCH,
            source_url=self.url,
            fetched_at=self.fetched_at,
            confidence=Confidence.LOW,
        )


class SearchLimits(BaseModel):
    """Hard caps on one researcher pass. Frozen so a budget cannot be raised mid-run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_results_per_query: int = Field(default=5, ge=1, le=20)
    max_results_total: int = Field(default=15, ge=1, le=100)
    max_queries: int = Field(
        default=6, ge=1, le=20, description="Across the whole run, not per call."
    )
    timeout_s: float = Field(default=20.0, gt=0.0, description="Per provider call.")
    total_budget_s: float = Field(
        default=45.0,
        gt=0.0,
        description="Wall clock across all queries. A slow provider must not be able to "
        "spend the whole request deadline one timeout at a time.",
    )

    @classmethod
    def from_settings(cls, settings: Settings) -> SearchLimits:
        return cls(
            max_queries=settings.web_search_max_calls,
            timeout_s=float(settings.web_timeout_s),
            total_budget_s=float(settings.web_timeout_s) * 3,
        )


class SearchResponse(BaseModel):
    """What the tool hands back: results, what it could not do, and why."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    results: tuple[SearchResult, ...] = ()
    queries: tuple[str, ...] = Field(
        default=(), description="Queries actually executed, in order. Never rewritten."
    )
    backend: SearchBackend
    truncated: bool = False
    truncation_reason: str | None = Field(
        default=None,
        description="Set whenever a cap bit, so partial coverage is never mistaken for an "
        "exhaustive search.",
    )
    degradations: tuple[Degradation, ...] = ()
    from_cassette: bool = False
    elapsed_ms: int = Field(default=0, ge=0)

    @property
    def result_digest(self) -> str:
        """Digest for `ToolCallEvent.result_digest`.

        Over the (rank, url) pairs rather than the whole payload: snippets differ run to run
        in wording while the retrieved set is what a replay must reproduce.
        """
        material = "\n".join(f"{r.rank}:{r.url}" for r in self.results)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def preview(self) -> str:
        """Short human-readable summary for `ToolCallEvent.result_preview`."""
        if not self.results:
            return f"{self.backend}: no results"
        head = "; ".join(f"{r.rank}. {r.host}" for r in self.results[:_PREVIEW_RESULTS])
        suffix = (
            f" (+{len(self.results) - _PREVIEW_RESULTS} more)"
            if len(self.results) > _PREVIEW_RESULTS
            else ""
        )
        return f"{self.backend}: {head}{suffix}"

    @property
    def urls(self) -> tuple[str, ...]:
        """The URLs the search step actually returned.

        This is the input to the fetch allowlist in `tools.web_fetch`, and the reason the
        allowlist is derived rather than configured: the agent may fetch what the search
        returned, and nothing else.
        """
        return tuple(dict.fromkeys(r.url for r in self.results))


def web_search_tool_definition(limits: SearchLimits | None = None) -> dict[str, Any]:
    """The JSON-schema tool definition the model sees.

    OpenAI function shape because the gateway is LiteLLM, which normalises to it. The
    description is deliberately tight about two things the model gets wrong by default:
    that this returns links rather than answers, and that one well-formed query beats three
    vague ones when the query budget is small.
    """
    caps = limits or SearchLimits()
    return {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the public web for pages that might carry a fact the knowledge base "
                "is missing (holiday hours, a current menu, an allergen statement). Returns "
                "a ranked list of {title, url, snippet} — links only, never an answer, and a "
                "snippet is never sufficient evidence on its own. Follow up with web_fetch "
                "to read the restaurant's own page. Prefer the restaurant's official domain. "
                f"At most {caps.max_queries} searches are permitted per run, so write one "
                "specific query (include the restaurant name and the city) rather than "
                "several broad ones."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 300,
                        "description": (
                            "The search query, used verbatim. Include the restaurant name "
                            "and 'San Francisco'."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": caps.max_results_per_query,
                        "description": (
                            f"Results to return, at most {caps.max_results_per_query}."
                        ),
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    }


def _unwrap_duckduckgo_href(href: str) -> str | None:
    """DuckDuckGo wraps outbound links as `/l/?uddg=<encoded target>`.

    Unwrapped here rather than fetched-through, because a redirector URL in a `Citation` is
    not a resolvable citation of the source, and the fetch allowlist is built from these
    URLs — an allowlist full of `duckduckgo.com` would allow nothing useful and everything
    DuckDuckGo chose to proxy.
    """
    if href.startswith("//"):
        href = f"https:{href}"
    parts = urlsplit(href)
    if "duckduckgo.com" in (parts.hostname or "") and parts.path.startswith("/l/"):
        target = parse_qs(parts.query).get("uddg", [])
        if not target:
            return None
        href = target[0]
        parts = urlsplit(href)
    if parts.scheme not in ("http", "https"):
        return None
    return href


class WebSearchTool:
    """Provider-agnostic search. Backend chosen by configuration, never by the caller."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.AsyncClient,
        limits: SearchLimits | None = None,
        now: NowFn = _utcnow,
        clock: Clock = time.monotonic,
    ) -> None:
        self._settings = settings
        self._client = client
        self.limits = limits or SearchLimits.from_settings(settings)
        self._now = now
        self._clock = clock
        self._queries_used = 0
        self.backend = (
            SearchBackend.TAVILY if settings.web_search_configured else SearchBackend.DUCKDUCKGO
        )
        self._startup_degradations: tuple[Degradation, ...] = ()
        #: Degradations from individual queries, kept for the whole run.
        #:
        #: `search_many` already builds one per failed provider call and hangs it on the
        #: `SearchResponse` it returns. Nothing read it: `agents/researcher.py` drains the
        #: `degradations` property, which returned only the startup entries, so a query that
        #: failed was visible for exactly as long as the tool result string. F-01 injects a
        #: `web_search` timeout and then asks whether the user is told; it failed its
        #: `degradation_reported` check for four runs because of this line, and the check was
        #: right - the answer said Bayview is thinly covered and never said the live look did
        #: not happen. Accumulated on the instance because the researcher reads the tool once,
        #: after its loop, and a per-call value would be gone by then.
        self._call_degradations: list[Degradation] = []
        if self.backend is SearchBackend.DUCKDUCKGO:
            # Reported, not swallowed: a reviewer reading the trace has to be able to tell
            # "we searched and found nothing" from "we searched with the weaker backend".
            self._startup_degradations = (
                Degradation(
                    stage="web_search",
                    what_failed="TAVILY_API_KEY is not configured",
                    consequence=(
                        "Searching with the keyless DuckDuckGo fallback: fewer results and "
                        "no relevance scoring, so live gap-filling may be less complete."
                    ),
                    occurred_at=self._now(),
                ),
            )
            log.info("web search degraded to DuckDuckGo: no Tavily key configured")

    @property
    def degradations(self) -> tuple[Degradation, ...]:
        """Everything that went wrong with searching in this run, startup and per query."""
        return (*self._startup_degradations, *self._call_degradations)

    @property
    def queries_remaining(self) -> int:
        return max(0, self.limits.max_queries - self._queries_used)

    async def search(self, query: str, *, max_results: int | None = None) -> SearchResponse:
        """Run one query. The query string is used verbatim."""
        return await self.search_many([query], max_results=max_results)

    async def search_many(
        self, queries: Sequence[str], *, max_results: int | None = None
    ) -> SearchResponse:
        """Run several queries sequentially, stopping at the first cap that bites.

        Sequential rather than concurrent on purpose: the providers rate limit, the wall
        clock budget is the thing being defended, and a concurrent burst makes the trace
        harder to read for no latency win at these volumes.
        """
        started = self._clock()
        per_query = min(
            max_results or self.limits.max_results_per_query, self.limits.max_results_per_query
        )
        wanted = [q.strip() for q in queries if q.strip()]

        truncated = False
        reason: str | None = None
        if len(wanted) > self.queries_remaining:
            truncated = True
            reason = (
                f"query cap: {len(wanted)} requested, {self.queries_remaining} of "
                f"{self.limits.max_queries} remaining this run"
            )
            wanted = wanted[: self.queries_remaining]

        results: list[SearchResult] = []
        executed: list[str] = []
        degradations = list(self._startup_degradations)
        replayed = False

        for query in wanted:
            if self._clock() - started > self.limits.total_budget_s:
                truncated = True
                reason = (
                    f"wall-clock budget of {self.limits.total_budget_s:.0f}s exhausted after "
                    f"{len(executed)} of {len(wanted)} queries"
                )
                break

            self._queries_used += 1
            executed.append(query)
            try:
                hits, from_cassette = await self._run_backend(query, per_query)
                replayed = replayed or from_cassette
            # `HTTPError` covers timeouts, transport failures and a non-2xx status alike;
            # `ValueError` covers a provider that answered with something that is not the
            # shape it documents. A `CassetteMiss` is deliberately *not* caught: an eval that
            # cannot replay must fail, not degrade.
            except (httpx.HTTPError, ValueError) as exc:
                # Hard rule 10: a failed provider call degrades visibly. It never becomes an
                # empty result set that reads like "there is nothing out there".
                log.warning("web search failed for %r: %s", query, type(exc).__name__)
                failure = Degradation(
                    stage="web_search",
                    what_failed=f"{self.backend} search for {query!r} "
                    f"failed ({type(exc).__name__})",
                    consequence="That gap was not filled from the live web.",
                    occurred_at=self._now(),
                )
                degradations.append(failure)
                # Also on the instance, so it is still there when the researcher drains the
                # tool after its loop. Without this the degradation lived and died inside
                # one response object.
                self._call_degradations.append(failure)
                continue

            for hit in hits:
                if len(results) >= self.limits.max_results_total:
                    truncated = True
                    reason = reason or (
                        f"result cap: {self.limits.max_results_total} results returned, "
                        "later hits discarded"
                    )
                    break
                results.append(hit)
            if len(results) >= self.limits.max_results_total:
                truncated = True
                reason = reason or (
                    f"result cap: {self.limits.max_results_total} results returned, "
                    "later hits discarded"
                )
                break

        return SearchResponse(
            results=tuple(results),
            queries=tuple(executed),
            backend=self.backend,
            truncated=truncated,
            truncation_reason=reason,
            degradations=tuple(degradations),
            from_cassette=replayed,
            elapsed_ms=max(0, int((self._clock() - started) * 1000)),
        )

    async def _run_backend(self, query: str, max_results: int) -> tuple[list[SearchResult], bool]:
        if self.backend is SearchBackend.TAVILY:
            return await self._tavily(query, max_results)
        return await self._duckduckgo(query, max_results)

    async def _tavily(self, query: str, max_results: int) -> tuple[list[SearchResult], bool]:
        key = self._settings.tavily_api_key
        if key is None:  # pragma: no cover - backend selection makes this unreachable
            raise ValueError("Tavily backend selected without a key")
        response = await self._client.post(
            TAVILY_ENDPOINT,
            json={
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
                # Explicitly off. An LLM-written answer from the search provider is exactly
                # the ungrounded prose this pipeline exists to avoid.
                "include_answer": False,
                "include_raw_content": False,
            },
            headers={"Authorization": f"Bearer {key}"},
            timeout=self.limits.timeout_s,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Tavily returned {type(payload).__name__}, expected an object")
        fetched_at = self._now()
        hits: list[SearchResult] = []
        for raw in payload.get("results") or []:
            if not isinstance(raw, dict):
                continue
            url = str(raw.get("url") or "")
            if not url.startswith(("http://", "https://")):
                continue
            hits.append(
                SearchResult(
                    title=str(raw.get("title") or url),
                    url=url,
                    snippet=str(raw.get("content") or "")[:600],
                    rank=len(hits) + 1,
                    source=SearchBackend.TAVILY,
                    fetched_at=fetched_at,
                )
            )
            if len(hits) >= max_results:
                break
        return hits, was_replayed(response)

    async def _duckduckgo(self, query: str, max_results: int) -> tuple[list[SearchResult], bool]:
        response = await self._client.get(
            DUCKDUCKGO_ENDPOINT,
            params={"q": query},
            headers={"Accept": "text/html"},
            timeout=self.limits.timeout_s,
        )
        response.raise_for_status()
        fetched_at = self._now()
        soup = BeautifulSoup(response.text, "lxml")
        hits: list[SearchResult] = []
        seen: set[str] = set()
        for anchor in soup.select("a.result__a"):
            if not isinstance(anchor, Tag):
                continue
            raw_href = anchor.get("href")
            if not isinstance(raw_href, str):
                continue
            url = _unwrap_duckduckgo_href(raw_href.strip())
            if url is None or url in seen:
                continue
            seen.add(url)
            hits.append(
                SearchResult(
                    title=anchor.get_text(" ", strip=True) or url,
                    url=url,
                    snippet=_duckduckgo_snippet(anchor)[:600],
                    rank=len(hits) + 1,
                    source=SearchBackend.DUCKDUCKGO,
                    fetched_at=fetched_at,
                )
            )
            if len(hits) >= max_results:
                break
        return hits, was_replayed(response)


def _duckduckgo_snippet(anchor: Tag) -> str:
    """The snippet that belongs to one result link.

    Walks up to the enclosing result block rather than using a global index, because the
    page interleaves ads and 'related searches' and pairing by position silently attaches
    the wrong snippet to the wrong URL.
    """
    block: Tag | None = anchor
    for _ in range(4):
        if block is None:
            break
        found = block.select_one(".result__snippet")
        if found is not None:
            return found.get_text(" ", strip=True)
        parent = block.parent
        block = parent if isinstance(parent, Tag) else None
    return ""
