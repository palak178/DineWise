"""Tests for the provider-agnostic web search tool.

The properties under test are the ones the rest of the pipeline depends on: that a provider's
synthesized *answer* can never become evidence, that a missing key degrades visibly instead
of silently, and that every cap truncates-and-reports rather than raising or quietly
returning less.

One test is marked `needs_network` and skips without a Tavily key. Everything else runs
offline against `respx`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Iterator

import httpx
import pytest
import respx

from dinewise.config import Settings
from dinewise.schemas import Confidence, SourceKind
from dinewise.tools.web_search import (
    DUCKDUCKGO_ENDPOINT,
    TAVILY_ENDPOINT,
    SearchBackend,
    SearchLimits,
    WebSearchTool,
    web_search_tool_definition,
)

FIXED_NOW = dt.datetime(2026, 3, 1, 12, 0, tzinfo=dt.UTC)
FAKE_KEY = "tvly-dev-NOTAREALKEY1234567890abcdef"

# Shaped on a real Tavily response, including the fields we deliberately ignore.
TAVILY_PAYLOAD = {
    "query": "Example Noodle House San Francisco hours",
    "follow_up_questions": None,
    "answer": "Example Noodle House is open daily from 11am and is entirely peanut free.",
    "images": [],
    "results": [
        {
            "title": "Example Noodle House - Hours & Location",
            "url": "https://example.test/hours",
            "content": "Open Tuesday to Sunday, 11:00am - 10:00pm. Closed Mondays.",
            "score": 0.97,
            "raw_content": None,
        },
        {
            "title": "Example Noodle House - Menu",
            "url": "https://example.test/menu",
            "content": "Hand-pulled noodles, dumplings, cold plates.",
            "score": 0.81,
            "raw_content": None,
        },
        {
            "title": "Example Noodle House on a directory site",
            "url": "https://directory.test/example-noodle-house",
            "content": "Reviews and photos.",
            "score": 0.42,
            "raw_content": None,
        },
    ],
    "response_time": 1.31,
}

DUCKDUCKGO_HTML = """
<html><body>
  <div class="results">
    <div class="result results_links results_links_deep web-result">
      <div class="links_main links_deep result__body">
        <h2 class="result__title">
          <a rel="nofollow" class="result__a"
             href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.test%2Fhours&amp;rut=abc">
             Example Noodle House - Hours</a>
        </h2>
        <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.test%2Fhours">
          Open Tuesday to Sunday, 11:00am - 10:00pm.</a>
      </div>
    </div>
    <div class="result results_links results_links_deep web-result">
      <div class="links_main links_deep result__body">
        <h2 class="result__title">
          <a rel="nofollow" class="result__a" href="https://directory.test/example">Directory listing</a>
        </h2>
        <a class="result__snippet" href="https://directory.test/example">Reviews and photos.</a>
      </div>
    </div>
  </div>
</body></html>
"""


def settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[arg-type]


class ScriptedClock:
    """A monotonic clock that reads from a script, so a budget can be exhausted instantly."""

    def __init__(self, values: list[float]) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def build_tool(
    *,
    client: httpx.AsyncClient,
    key: str | None = FAKE_KEY,
    limits: SearchLimits | None = None,
    clock: ScriptedClock | None = None,
) -> WebSearchTool:
    return WebSearchTool(
        settings(tavily_api_key=key),
        client=client,
        limits=limits or SearchLimits(),
        now=lambda: FIXED_NOW,
        clock=clock or ScriptedClock([0.0]),
    )


async def test_tavily_backend_parses_a_realistic_response(router: respx.MockRouter) -> None:
    route = router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House San Francisco hours")

    assert tool.backend is SearchBackend.TAVILY
    assert route.called
    assert [r.rank for r in response.results] == [1, 2, 3]
    assert response.results[0].url == "https://example.test/hours"
    assert response.results[0].title == "Example Noodle House - Hours & Location"
    assert response.results[0].snippet.startswith("Open Tuesday")
    assert response.results[0].host == "example.test"
    assert all(r.source is SearchBackend.TAVILY for r in response.results)
    assert all(r.fetched_at.tzinfo is not None for r in response.results)
    assert response.degradations == ()
    assert response.truncated is False


async def test_the_providers_synthesized_answer_never_becomes_a_result(
    router: respx.MockRouter,
) -> None:
    """Tavily's `answer` is ungrounded prose from a third party; it must not enter evidence."""
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House hours")

    rendered = " ".join(f"{r.title} {r.snippet}" for r in response.results)
    assert "entirely peanut free" not in rendered
    assert "peanut" not in response.preview()


async def test_the_request_asks_the_provider_not_to_synthesize_an_answer(
    router: respx.MockRouter,
) -> None:
    route = router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        await tool.search("Example Noodle House hours")

    sent = json.loads(route.calls.last.request.read())
    assert sent["include_answer"] is False
    assert sent["include_raw_content"] is False


async def test_the_query_is_sent_verbatim_and_not_rewritten(router: respx.MockRouter) -> None:
    route = router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))
    query = "Example Noodle House 'tree nut' allergen statement San Francisco"

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search(query)

    assert json.loads(route.calls.last.request.read())["query"] == query
    assert response.queries == (query,)


async def test_duckduckgo_is_selected_when_no_key_is_configured_and_the_degradation_is_reported(
    router: respx.MockRouter,
) -> None:
    route = router.get(url__startswith=DUCKDUCKGO_ENDPOINT).mock(
        return_value=httpx.Response(200, text=DUCKDUCKGO_HTML)
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client, key=None)
        response = await tool.search("Example Noodle House hours")

    assert tool.backend is SearchBackend.DUCKDUCKGO
    assert route.called
    assert response.backend is SearchBackend.DUCKDUCKGO
    assert len(response.degradations) == 1
    degradation = response.degradations[0]
    assert degradation.stage == "web_search"
    assert "TAVILY_API_KEY" in degradation.what_failed
    assert "DuckDuckGo" in degradation.consequence
    # A degradation is not an excuse to return nothing: the fallback still searched.
    assert [r.url for r in response.results] == [
        "https://example.test/hours",
        "https://directory.test/example",
    ]
    assert response.results[0].snippet.startswith("Open Tuesday")


async def test_duckduckgo_redirector_urls_are_unwrapped_to_the_real_target(
    router: respx.MockRouter,
) -> None:
    """A `duckduckgo.com/l/?uddg=` URL is not a resolvable citation, and it would put the
    redirector rather than the restaurant on the fetch allowlist."""
    router.get(url__startswith=DUCKDUCKGO_ENDPOINT).mock(
        return_value=httpx.Response(200, text=DUCKDUCKGO_HTML)
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client, key=None)
        response = await tool.search("Example Noodle House hours")

    assert all("duckduckgo.com" not in url for url in response.urls)


async def test_result_cap_truncates_and_flags_rather_than_raising(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client, limits=SearchLimits(max_results_total=2))
        response = await tool.search("Example Noodle House hours")

    assert len(response.results) == 2
    assert response.truncated is True
    assert response.truncation_reason is not None
    assert "result cap" in response.truncation_reason


async def test_query_cap_truncates_and_reports_which_queries_actually_ran(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"results": TAVILY_PAYLOAD["results"][:1]})
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client, limits=SearchLimits(max_queries=2))
        response = await tool.search_many(["one", "two", "three", "four"])

    assert response.queries == ("one", "two")
    assert response.truncated is True
    assert response.truncation_reason is not None
    assert "query cap" in response.truncation_reason
    assert tool.queries_remaining == 0


async def test_the_query_budget_is_spent_across_calls_not_per_call(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"results": TAVILY_PAYLOAD["results"][:1]})
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client, limits=SearchLimits(max_queries=1))
        first = await tool.search("one")
        second = await tool.search("two")

    assert first.queries == ("one",)
    assert second.queries == ()
    assert second.truncated is True


async def test_wall_clock_budget_stops_further_queries_and_returns_what_was_gathered(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(
        return_value=httpx.Response(200, json={"results": TAVILY_PAYLOAD["results"][:1]})
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(
            client=client,
            limits=SearchLimits(total_budget_s=10.0),
            clock=ScriptedClock([0.0, 0.0, 100.0, 100.0]),
        )
        response = await tool.search_many(["one", "two"])

    assert response.queries == ("one",)
    assert len(response.results) == 1
    assert response.truncated is True
    assert response.truncation_reason is not None
    assert "wall-clock budget" in response.truncation_reason


async def test_a_provider_failure_degrades_visibly_instead_of_looking_like_no_results(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(503, text="unavailable"))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House hours")

    assert response.results == ()
    assert len(response.degradations) == 1
    assert "failed" in response.degradations[0].what_failed
    assert response.degradations[0].consequence.startswith("That gap was not filled")


async def test_a_malformed_provider_payload_degrades_rather_than_crashing_the_run(
    router: respx.MockRouter,
) -> None:
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, text="not json at all"))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House hours")

    assert response.results == ()
    assert len(response.degradations) == 1


async def test_a_result_with_a_non_http_url_is_dropped(router: respx.MockRouter) -> None:
    router.post(TAVILY_ENDPOINT).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {"title": "js", "url": "javascript:alert(1)", "content": ""},
                    {"title": "ok", "url": "https://example.test/menu", "content": "Menu"},
                ]
            },
        )
    )

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House menu")

    assert [r.url for r in response.results] == ["https://example.test/menu"]
    assert response.results[0].rank == 1


async def test_a_search_snippet_is_never_redistributable_evidence(
    router: respx.MockRouter,
) -> None:
    """`WEB_SEARCH` is outside `REDISTRIBUTABLE_SOURCES`, so a snippet can support a claim
    within a run and still never be written into the committed KB."""
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))

    async with httpx.AsyncClient() as client:
        tool = build_tool(client=client)
        response = await tool.search("Example Noodle House hours")

    provenance = response.results[0].to_provenance()
    assert provenance.source is SourceKind.WEB_SEARCH
    assert provenance.confidence is Confidence.LOW
    assert provenance.redistributable is False
    assert provenance.source_url == "https://example.test/hours"


async def test_the_result_digest_is_stable_and_ignores_snippet_wording(
    router: respx.MockRouter,
) -> None:
    """`ToolCallEvent.result_digest` has to compare equal across a re-record, or every
    cassette refresh reads as a behaviour change."""
    router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=TAVILY_PAYLOAD))
    reworded = {
        **TAVILY_PAYLOAD,
        "results": [{**r, "content": "reworded"} for r in TAVILY_PAYLOAD["results"]],  # type: ignore[dict-item]
    }

    async with httpx.AsyncClient() as client:
        first = await build_tool(client=client).search("q")
        router.post(TAVILY_ENDPOINT).mock(return_value=httpx.Response(200, json=reworded))
        second = await build_tool(client=client).search("q")

    assert first.result_digest == second.result_digest


def test_the_tool_definition_tells_the_model_it_returns_links_not_answers() -> None:
    definition = web_search_tool_definition(SearchLimits(max_results_per_query=4, max_queries=3))
    function = definition["function"]

    assert function["name"] == "web_search"
    assert "never an answer" in function["description"]
    assert "3 searches" in function["description"]
    assert function["parameters"]["properties"]["max_results"]["maximum"] == 4
    assert function["parameters"]["required"] == ["query"]
    assert function["parameters"]["additionalProperties"] is False


@pytest.mark.needs_network
@pytest.mark.skipif(
    not os.environ.get("TAVILY_API_KEY"),
    reason="no Tavily key available; parsing is covered offline by the respx tests",
)
async def test_live_tavily_response_matches_the_parser() -> None:
    """The single permitted live call: proves the recorded shape is still the real shape.

    Skipped by default and skipped entirely without a key, so `make check` stays offline.
    """
    live_settings = Settings(_env_file=None)  # type: ignore[arg-type]
    async with httpx.AsyncClient() as client:
        tool = WebSearchTool(live_settings, client=client, limits=SearchLimits(max_queries=1))
        response = await tool.search("Zuni Cafe San Francisco hours")

    assert tool.backend is SearchBackend.TAVILY
    assert response.results, "a live search returned nothing, so the parser is untested"
    assert all(r.url.startswith("http") for r in response.results)
