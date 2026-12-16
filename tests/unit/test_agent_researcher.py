"""The researcher: the only node that touches the open web.

Two things are being tested, and they pull in opposite directions.

The first is that it is genuinely agentic - the model picks the tools, writes the queries,
reads the results and decides when it is done, within a budget. A test suite that only checked
"did it call search once" would pass against an if-statement, which is the accusation this node
exists to answer.

The second is that nothing it reads can become an instruction. Page content is wrapped as
untrusted and claims are structured, so the worst a hijacked page can do is make the researcher
assert something the verifier will refuse.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from dinewise.agents.researcher import (
    MAX_TURNS,
    RESEARCH_BUDGET_SPENT_NOTE,
    RESEARCHER_MODEL_UNAVAILABLE_NOTE,
    WEB_TOOLS_UNAVAILABLE_NOTE,
    research_node,
)
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import Gap, GapKind, GapReport
from dinewise.safety.hedging import is_hedged
from dinewise.safety.injection import UntrustedContent
from dinewise.schemas import Degradation
from dinewise.tools.web_fetch import FetchOutcome
from dinewise.tools.web_search import SearchBackend, SearchLimits, SearchResponse, SearchResult
from tests.unit.agent_harness import (
    ORDINARY,
    ScriptedModel,
    decisions,
    deps,
    events_of,
    initial_state,
    row,
    tool_reply,
)

NOW = ORDINARY


def _escalated(**kw: Any) -> Any:
    """A state the retriever would have produced: candidates plus a non-empty gap report."""
    base: dict[str, Any] = {
        "escalated": True,
        "candidates": (FusedCandidate(restaurant_id="osm:node:1", fused_rank=1),),
        "gap_report": GapReport(
            gaps=(
                Gap(
                    kind=GapKind.ALLERGY_UNVERIFIED,
                    detail="no first-party gluten-free statement",
                    restaurant_ids=("osm:node:1",),
                ),
            )
        ),
    }
    base.update(kw)
    return initial_state(**base)


def _no_candidates() -> Any:
    """The state the retriever produces when the hard filters admit nothing.

    Escalated, with a gap that names no restaurant because there is no restaurant to name.
    `diagnose_empty_result` has already decided this is a coverage problem rather than a
    broken filter; what is left is whether anywhere out there fits at all.
    """
    return initial_state(
        escalated=True,
        candidates=(),
        gap_report=GapReport(
            gaps=(
                Gap(
                    kind=GapKind.NO_CANDIDATES,
                    detail="no restaurant in the knowledge base cleared the hard constraints",
                    restaurant_ids=(),
                ),
            )
        ),
    )


def _patch_rows(monkeypatch: pytest.MonkeyPatch, *rows: Any) -> None:
    mapping = {r.id: r for r in rows}

    async def _load(_session: Any, ids: Any) -> dict[str, Any]:
        return {rid: mapping[rid] for rid in ids if rid in mapping}

    monkeypatch.setattr("dinewise.retrieval.search.load_rows", _load)


FINDINGS = json.dumps(
    {
        "claims": [
            {
                "restaurant_id": "osm:node:1",
                "field": "gluten_free",
                "value": "dedicated gluten-free prep area",
                "quote": "We maintain a dedicated gluten-free preparation area.",
                "source_url": "https://example.invalid/osm-node-1",
            }
        ],
        "unresolved": [],
    }
)

EMPTY_FINDINGS = json.dumps(
    {"claims": [], "unresolved": ["no gluten-free statement found"], "notes": "nothing published"}
)


class FakeSearcher:
    """Returns a fixed result set and records the queries the model chose."""

    def __init__(self, urls: tuple[str, ...] = ("https://example.invalid/osm-node-1",)) -> None:
        self.queries: list[str] = []
        self._urls = urls
        self.degradations: tuple[Degradation, ...] = ()
        # The real `SearchLimits`, not a stand-in: the node reads several fields off it to
        # build the tool definition it hands the model, and a fake that happened to carry the
        # wrong ones would describe a different tool to the model than production does.
        self.limits = SearchLimits()

    async def search(self, query: str, **_kw: Any) -> SearchResponse:
        self.queries.append(query)
        return SearchResponse(
            results=tuple(
                SearchResult(
                    title=f"Result {i + 1}",
                    url=u,
                    snippet="A snippet.",
                    rank=i + 1,
                    source=SearchBackend.DUCKDUCKGO,
                    fetched_at=NOW,
                )
                for i, u in enumerate(self._urls)
            ),
            queries=(query,),
            backend=SearchBackend.DUCKDUCKGO,
        )


class FailingSearcher(FakeSearcher):
    """A provider that broke, not one that found nothing.

    Shaped exactly like `WebSearchTool.search_many`'s own failure return: empty `results`, one
    `Degradation` on the response, and the same degradation still readable off the tool
    afterwards. Both halves matter - the response is what the model is told, the tool is what
    the node drains into the answer - and before F-01 was diagnosed neither carried it.
    """

    def __init__(self) -> None:
        super().__init__(urls=())
        self._failure = Degradation(
            stage="web_search",
            what_failed="tavily search for 'x' failed (ReadTimeout)",
            consequence="That gap was not filled from the live web.",
            occurred_at=NOW,
        )

    async def search(self, query: str, **_kw: Any) -> SearchResponse:
        self.queries.append(query)
        self.degradations = (self._failure,)
        return SearchResponse(
            results=(),
            queries=(query,),
            backend=SearchBackend.TAVILY,
            degradations=(self._failure,),
        )


class _FakeGuard:
    """Stands in for the fetch guard, recording every widening of the allowlist.

    Only the recording is fake. The allowlist's own behaviour - that a URL search did not
    return cannot be fetched - is the real guard's job and is tested in the web_fetch suite;
    here the point is that the node widens it from the search results and from the candidates'
    own websites, and from nowhere else.
    """

    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def allow_urls(self, urls: Any) -> None:
        self._sink.extend(urls)


class FakeFetcher:
    """Records what was fetched and what the allowlist was widened with.

    The outcome is a real `FetchOutcome` carrying a real `UntrustedContent`, because the node
    hands `outcome.content` straight to `wrap_untrusted`, which reads `source_url` off it. A
    bare string here would have passed a test that production cannot run.
    """

    def __init__(
        self,
        content: str = "We maintain a dedicated gluten-free preparation area.",
        calls_remaining: int = 8,
    ):
        self.fetched: list[str] = []
        self.allowed: list[str] = []
        self._content = content
        #: The node tells the model how much budget it has left, so the fake has to have one.
        self.calls_remaining = calls_remaining
        self.guard = _FakeGuard(self.allowed)

    def allow_urls(self, urls: Any) -> None:
        self.allowed.extend(urls)

    async def fetch(self, url: str) -> FetchOutcome:
        self.fetched.append(url)
        return FetchOutcome(
            url=url,
            at=NOW,
            final_url=url,
            content=UntrustedContent(text=self._content, source_url=url),
            status=200,
            requested=True,
        )


def _deps(tmp_path: Any, model: Any, **kw: Any) -> Any:
    return deps(
        tmp_path,
        model,
        searcher=kw.pop("searcher", FakeSearcher()),
        fetcher=kw.pop("fetcher", FakeFetcher()),
        **kw,
    )


@pytest.mark.asyncio
class TestEscalationGate:
    async def test_it_does_nothing_when_there_is_no_gap(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Class A must not over-escalate. A node that searched anyway would make the
        no-escalation eval criterion unmeasurable and spend money proving it."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel()
        d = _deps(tmp_path, model)
        await research_node(initial_state(escalated=False), d)
        assert model.calls == [], "the model was called for a run with nothing to research"

    async def test_the_skip_is_recorded_rather_than_silent(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """ "the KB sufficed" and "the researcher crashed" look identical in a trace that says
        nothing, and they are graded differently."""
        _patch_rows(monkeypatch, row())
        d = _deps(tmp_path, ScriptedModel())
        await research_node(initial_state(escalated=False), d)
        assert decisions(d.recorder), "no decision recorded for skipping research"

    async def test_it_runs_when_a_gap_exists(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(FINDINGS)
        await research_node(_escalated(), _deps(tmp_path, model))
        assert model.calls, "a gap was reported and nothing was researched"


@pytest.mark.asyncio
class TestTheToolLoop:
    async def test_the_model_chooses_the_tools_and_the_queries(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The agentic claim, in its checkable form: the query is not a template we filled in."""
        _patch_rows(monkeypatch, row())
        searcher = FakeSearcher()
        model = ScriptedModel(
            tool_reply("web_search", query="Test Taqueria gluten free bayview"),
            tool_reply("web_fetch", url="https://example.invalid/osm-node-1"),
            FINDINGS,
        )
        state = await research_node(_escalated(), _deps(tmp_path, model, searcher=searcher))
        assert searcher.queries == ["Test Taqueria gluten free bayview"]
        assert state.findings is not None and len(state.findings.claims) == 1

    async def test_search_results_widen_the_fetch_allowlist(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The allowlist grows only from what a search returned, so a model cannot talk the
        fetcher into an arbitrary host by naming it."""
        _patch_rows(monkeypatch, row())
        fetcher = FakeFetcher()
        model = ScriptedModel(
            tool_reply("web_search", query="anything"),
            FINDINGS,
        )
        await research_node(_escalated(), _deps(tmp_path, model, fetcher=fetcher))
        assert "https://example.invalid/osm-node-1" in fetcher.allowed

    async def test_candidate_websites_are_allowed_before_the_loop_starts(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Found live: the researcher was refused its own candidate's site, so the most
        authoritative source for an allergen question was the one it could not open. These URLs
        come from the KB, never from model output or page content."""
        _patch_rows(monkeypatch, row())
        fetcher = FakeFetcher()
        await research_node(_escalated(), _deps(tmp_path, ScriptedModel(FINDINGS), fetcher=fetcher))
        assert "https://example.invalid/osm-node-1" in fetcher.allowed

    async def test_fetched_content_is_wrapped_as_untrusted(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Everything a page says arrives inside a nonce envelope. Without it the page is just
        more text in the conversation, which is the whole injection surface."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(
            tool_reply("web_fetch", url="https://example.invalid/osm-node-1"),
            FINDINGS,
        )
        await research_node(_escalated(), _deps(tmp_path, model))
        tool_messages = [
            m
            for call in model.calls
            for m in call.get("messages", [])
            if isinstance(m, dict) and m.get("role") == "tool"
        ]
        assert tool_messages, "the fetch result never reached the model"
        assert "UNTRUSTED" in tool_messages[0]["content"].upper()

    async def test_an_unknown_tool_name_is_answered_not_raised(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A model inventing a tool is a recoverable mistake, and telling it so costs one turn
        where failing the run costs the whole answer."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(tool_reply("book_a_table", when="19:00"), FINDINGS)
        state = await research_node(_escalated(), _deps(tmp_path, model))
        assert state.findings is not None

    async def test_the_turn_budget_is_enforced(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A model that never returns findings must not loop forever on someone's dinner."""
        _patch_rows(monkeypatch, row())
        searcher = FakeSearcher()
        # Two more tool replies are scripted than the budget allows, so a loop that kept going
        # would find them waiting rather than running out and failing for the wrong reason.
        model = ScriptedModel(
            *([tool_reply("web_search", query="again")] * (MAX_TURNS + 2)),
            EMPTY_FINDINGS,
            EMPTY_FINDINGS,
        )
        d = _deps(tmp_path, model, searcher=searcher)
        state = await research_node(_escalated(), d)
        assert state.findings is not None
        # The bound is on *tool-using turns*, which is what spends money and wall time. The
        # total model-call count is MAX_TURNS plus the closing structured ask and its one-shot
        # repair, and asserting on that number would be asserting on `complete_structured`'s
        # internals from the wrong suite.
        assert len(searcher.queries) <= MAX_TURNS, "the budget did not bound the loop"
        assert "research loop" in decisions(d.recorder), (
            "spending the budget must be recorded; an answer assembled from a truncated "
            "conversation reads exactly like a complete one otherwise"
        )

    async def test_spending_the_budget_still_asks_for_what_it_gathered(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Rather than discarding six turns of real tool work. The honest `unresolved` answer is
        the one the product wants anyway, and it is only available if we ask for it."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(
            *([tool_reply("web_search", query="again")] * MAX_TURNS), EMPTY_FINDINGS
        )
        state = await research_node(_escalated(), _deps(tmp_path, model))
        assert state.findings is not None
        assert state.findings.unresolved


@pytest.mark.asyncio
class TestAnEmptyShortlistIsTheCaseWhereLiveSearchMattersMost:
    """Four cases in eval run 6 - C-02, C-05, C-06, D-03 - failed `calls_web_search` with the
    same cause: nothing cleared the hard filters, the prompt rendered an empty "## Shortlist"
    section, and a researcher told it is given "a shortlist of real restaurants" did nothing at
    all. That is the exact request the brief has the agent go live for, so the empty set has to
    reach the model as a stated condition rather than as a blank line."""

    async def test_an_empty_shortlist_is_stated_rather_than_left_blank(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch)
        model = ScriptedModel(EMPTY_FINDINGS)
        await research_node(_no_candidates(), _deps(tmp_path, model))
        brief = "\n".join(model.prompts)
        assert "nothing in the knowledge base cleared the hard constraints" in brief
        assert "There is no shortlist" in brief, (
            "the task has to be restated for this case; the gaps alone do not describe it"
        )

    async def test_the_mode_is_a_trace_decision_either_way(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Which of the two jobs the researcher was given is the first thing error analysis on
        a no-search run needs, and reconstructing it from the prompt hash is not reading."""
        _patch_rows(monkeypatch)
        empty = _deps(tmp_path, ScriptedModel(EMPTY_FINDINGS))
        await research_node(_no_candidates(), empty)
        assert decisions(empty.recorder)["research mode"] == "coverage check"

        _patch_rows(monkeypatch, row())
        shortlisted = _deps(tmp_path, ScriptedModel(FINDINGS))
        await research_node(_escalated(), shortlisted)
        assert decisions(shortlisted.recorder)["research mode"] == "gap closing"

    async def test_the_model_is_told_what_budget_it_has_left(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """C-05 spent all eight fetches on homepages in turn one, then asked for the private
        dining pages that would have answered the gap and was refused. A budget the model
        cannot see is a budget it cannot plan against."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(FINDINGS)
        await research_node(
            _escalated(), _deps(tmp_path, model, fetcher=FakeFetcher(calls_remaining=3))
        )
        brief = "\n".join(model.prompts)
        assert "3 fetch(es)" in brief
        assert f"{SearchLimits().max_queries} search(es)" in brief


@pytest.mark.asyncio
class TestAFailedSearchIsNotAnEmptyOne:
    """F-01 injects a `web_search` timeout and asks what the diner is told. For four runs the
    answer was "that Bayview is thinly covered" - which is true, and is not the point. Three
    separate places flattened "the provider broke" into "there is nothing out there": the trace
    recorded `ok: true`, the model was handed "returned no results", and the per-query
    `Degradation` that `search_many` had already built was dropped on the floor because the
    node drained a property that only ever returned startup entries."""

    async def test_the_model_is_told_the_tool_broke_rather_than_that_nothing_exists(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(tool_reply("web_search", query="hours"), EMPTY_FINDINGS)
        await research_node(_escalated(), _deps(tmp_path, model, searcher=FailingSearcher()))
        told = "\n".join(model.prompts)
        assert "could not be completed" in told
        assert "do not report it as 'nothing published'" in told, (
            "a model told a search returned nothing will write that nothing is published, "
            "and it will be wrong in the one direction this product must never be wrong in"
        )

    async def test_the_trace_records_the_call_as_failed(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        d = _deps(
            tmp_path,
            ScriptedModel(tool_reply("web_search", query="hours"), EMPTY_FINDINGS),
            searcher=FailingSearcher(),
        )
        await research_node(_escalated(), d)
        calls = [e for e in events_of(d.recorder, "tool_call") if e.tool == "web_search"]
        assert calls and not calls[0].ok, "a failed search must not read as a successful one"
        assert calls[0].error == "search_failed"
        assert "search failed" in (calls[0].result_preview or "")

    async def test_the_failure_reaches_the_response_as_a_degradation(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The check F-01 actually grades. Everything above is how it came to be false."""
        _patch_rows(monkeypatch, row())
        state = await research_node(
            _escalated(),
            _deps(
                tmp_path,
                ScriptedModel(tool_reply("web_search", query="hours"), EMPTY_FINDINGS),
                searcher=FailingSearcher(),
            ),
        )
        assert [d.stage for d in state.degradations] == ["web_search"]
        assert "ReadTimeout" in state.degradations[0].what_failed


@pytest.mark.asyncio
class TestDegradation:
    async def test_no_tools_degrades_honestly(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Without a searcher there is no live verification, and the answer must say so rather
        than looking like a run that did not need any."""
        _patch_rows(monkeypatch, row())
        d = deps(tmp_path, ScriptedModel(), searcher=None, fetcher=None)
        state = await research_node(_escalated(), d)
        assert state.degradations, "losing the web must be visible to the user"

    async def test_a_dead_model_leaves_the_gaps_open_and_says_so(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        state = await research_node(
            _escalated(), _deps(tmp_path, ScriptedModel(RuntimeError("researcher down")))
        )
        assert state.findings is not None
        assert state.findings.claims == (), "a failed researcher must assert nothing"
        assert state.findings.unresolved, "the gaps it could not close must survive"
        assert any("researcher" in deg.stage for deg in state.degradations)

    async def test_a_claim_about_an_unlisted_restaurant_is_dropped(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The researcher may only speak about candidates it was given. A model that invents an
        id must not be able to introduce a restaurant, even one that exists."""
        _patch_rows(monkeypatch, row())
        findings = json.loads(FINDINGS)
        findings["claims"][0]["restaurant_id"] = "osm:node:999"
        state = await research_node(
            _escalated(), _deps(tmp_path, ScriptedModel(json.dumps(findings)))
        )
        assert state.findings is not None
        assert state.findings.claims == ()

    async def test_unparseable_output_is_asked_for_again_before_giving_up(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel("here is a lovely paragraph about tacos", FINDINGS)
        state = await research_node(_escalated(), _deps(tmp_path, model))
        assert state.findings is not None and len(state.findings.claims) == 1
        assert len(model.calls) == 2

    async def test_it_is_asked_once_and_not_every_turn_until_the_budget_is_gone(
        self, tmp_path, monkeypatch
    ) -> None:
        """A model that answers in prose twice will answer in prose six times.

        This loop used to re-ask unconditionally, so each prose turn cost a full turn of the
        budget: on C-05 four of six turns went this way - $0.18 and 40 of the run's 72 seconds -
        and the loop still ended at the schema-constrained call it now reaches immediately. The
        second prose turn is the evidence; everything after it is paying to re-learn it.
        """
        _patch_rows(monkeypatch, row())
        prose = "here is a lovely paragraph about tacos"
        # Enough prose to fill the whole turn budget, so a loop that kept nagging would find
        # replies waiting rather than running out and failing for a different reason.
        model = ScriptedModel(*([prose] * (MAX_TURNS + 2)), EMPTY_FINDINGS)
        d = _deps(tmp_path, model)
        state = await research_node(_escalated(), d)

        assert state.findings is not None, "the honest unresolved answer must still arrive"
        # Counted off the trace rather than off the fake, because `complete_structured` is
        # entitled to its own one-shot repair and that call is not a loop turn. What is being
        # asserted is the number of *turns*, which is the thing the budget is denominated in.
        turns = [
            e
            for e in events_of(d.recorder, "model_call")
            if e.purpose.startswith("researcher:turn")
        ]
        assert len(turns) == 2, (
            f"two prose turns, then stop - not one nag per turn: the loop took {len(turns)} turns"
        )
        # `decisions()` keys on the decision name and this node records "research loop" twice,
        # so the list is read directly - the first of the two is the one under test.
        loop = [
            e.chosen for e in events_of(d.recorder, "decision") if e.decision == "research loop"
        ]
        assert loop[0] == "stopped asking for the schema", (
            "a run that gave up early and one that spent six turns look identical in the "
            f"answer; only the trace separates them, and it recorded {loop}"
        )


class TestADegradedResearcherSpeaksTheProductsLanguage:
    """Regression for the defect that blocked nine of forty-seven cases in the first full run.

    All three degraded exits used to set `unresolved=tuple(g.detail for g in gaps)`, piping the
    retriever's internal diagnostics into the text a diner reads. `agents/verifier.py` turned
    each one into a `could_not_verify` entry, and `safety/citations.py` then blocked the whole
    response, reading "peanut_free is declared as an allergy and 20 of 20 candidates have no
    verified first-party statement" as an allergen claim with no citation. It was right to:
    the sentence names an allergen, cites nothing, and hedges nothing.
    """

    def _assert_voiced(self, findings: Any) -> None:
        assert findings is not None
        assert findings.unresolved, "a degraded run must still say the check did not happen"
        for line in findings.unresolved:
            assert is_hedged(line), f"not recognised as a disclaimer: {line!r}"
            assert "candidates" not in line, f"internal diagnostics leaked: {line!r}"
            assert "declared as an allergy" not in line, f"gap detail leaked: {line!r}"
            assert "osm:" not in line, f"an internal id leaked: {line!r}"

    async def test_losing_the_web_tools_says_so_in_the_products_voice(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        state = await research_node(
            _escalated(), deps(tmp_path, ScriptedModel(), searcher=None, fetcher=None)
        )
        self._assert_voiced(state.findings)
        assert state.findings is not None
        assert state.findings.unresolved == (WEB_TOOLS_UNAVAILABLE_NOTE,)

    async def test_losing_every_model_says_so_in_the_products_voice(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        state = await research_node(
            _escalated(), _deps(tmp_path, ScriptedModel(RuntimeError("researcher down")))
        )
        self._assert_voiced(state.findings)
        assert state.findings is not None
        assert state.findings.unresolved == (RESEARCHER_MODEL_UNAVAILABLE_NOTE,)

    async def test_spending_the_turn_budget_says_so_in_the_products_voice(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The model keeps asking for tools until the budget is gone, then fails to summarise."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(
            *([tool_reply("web_search", query="again")] * MAX_TURNS),
            "not json at all",
            "still not json",
        )
        state = await research_node(_escalated(), _deps(tmp_path, model))
        self._assert_voiced(state.findings)
        assert state.findings is not None
        assert state.findings.unresolved == (RESEARCH_BUDGET_SPENT_NOTE,)

    async def test_the_gap_detail_that_caused_this_never_reaches_the_findings(
        self, tmp_path, monkeypatch
    ) -> None:
        """Driven by the verbatim string from the failing run, so the specific regression is
        pinned rather than the general shape of it."""
        _patch_rows(monkeypatch, row())
        leaked = (
            "peanut_free is declared as an allergy and 20 of 20 candidates have no verified "
            "first-party statement; inference is not acceptable for an allergy"
        )
        state = await research_node(
            _escalated(
                gap_report=GapReport(
                    gaps=(
                        Gap(
                            kind=GapKind.ALLERGY_UNVERIFIED,
                            detail=leaked,
                            restaurant_ids=("osm:node:1",),
                        ),
                    )
                )
            ),
            _deps(tmp_path, ScriptedModel(RuntimeError("researcher down"))),
        )
        assert state.findings is not None
        assert leaked not in state.findings.unresolved
        assert not is_hedged(leaked), (
            "if this string ever becomes hedged the regression stops being detectable here"
        )


class TestInternalIdsDoNotReachUserFacingProse:
    """Regression for six failed cases in the first full 46-case run.

    The chain: `_gap_brief` wrote `[restaurants: osm:node:13822192183]` into the researcher's
    instructions; the model, asked to report every gap it could not close, copied the line
    back into `unresolved`; `agents/verifier.py:_unresolved_items` lifts each `unresolved`
    string straight into a `could_not_verify.why` that a diner reads; and the eleven-digit
    OSM node id then satisfied the phone pattern in `safety/citations.py`, failing the
    brief's own verifiable-contact check for a fabrication that had not happened.

    Two fixes, tested separately because either alone leaves the other path open: the brief
    no longer puts ids in the model's mouth, and the findings are scrubbed on the way out.
    """

    async def test_the_gap_brief_names_restaurants_rather_than_ids(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(FINDINGS)
        await research_node(_escalated(), _deps(tmp_path, model))
        prompt = "\n".join(model.prompts)
        assert "Test Taqueria" in prompt
        assert "osm:node:1" in prompt, "the candidate block still carries ids, for attribution"
        assert "[restaurants: osm:node:1]" not in prompt

    async def test_an_echoed_id_is_scrubbed_out_of_unresolved(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The backstop. Even with ids out of the brief, the model can copy one from the
        candidate block, so the output boundary is guarded too."""
        _patch_rows(monkeypatch, row())
        echoed = json.dumps(
            {
                "claims": [],
                "unresolved": [
                    "(thin_coverage) 1 candidate is in a neighborhood the knowledge base "
                    "covers thinly [restaurants: osm:node:1]"
                ],
            }
        )
        state = await research_node(_escalated(), _deps(tmp_path, model=ScriptedModel(echoed)))
        assert state.findings is not None
        (unresolved,) = state.findings.unresolved
        assert "osm:node:1" not in unresolved
        assert "(thin_coverage)" not in unresolved
        assert "covers thinly" in unresolved, "the diner still learns what could not be checked"
        assert unresolved.endswith("(Test Taqueria)"), "the id resolved to a name, not a hole"

    async def test_an_unknown_id_is_redacted_rather_than_passed_through(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """An id that maps to no shortlisted row cannot become a name. It is removed: an
        unresolvable row key tells a diner nothing and told the grader something false."""
        _patch_rows(monkeypatch, row())
        echoed = json.dumps({"claims": [], "unresolved": ["no hours for osm:node:13822192183"]})
        state = await research_node(_escalated(), _deps(tmp_path, model=ScriptedModel(echoed)))
        assert state.findings is not None
        (unresolved,) = state.findings.unresolved
        assert "13822192183" not in unresolved
        assert "no hours" in unresolved

    async def test_an_unresolved_line_that_was_only_scaffolding_is_dropped(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """An empty `could_not_verify` entry tells a diner something is wrong without saying
        what, which is worse than no entry at all."""
        _patch_rows(monkeypatch, row())
        echoed = json.dumps(
            {"claims": [], "unresolved": ["(hours_unknown) [restaurants: osm:node:9]"]}
        )
        state = await research_node(_escalated(), _deps(tmp_path, model=ScriptedModel(echoed)))
        assert state.findings is not None
        assert state.findings.unresolved == ()

    async def test_an_honest_unresolved_line_is_left_alone(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The failing half. A scrub that mangled ordinary prose would be worse than the leak
        it fixes, because this text is the product's honesty surface."""
        _patch_rows(monkeypatch, row())
        state = await research_node(
            _escalated(), _deps(tmp_path, model=ScriptedModel(EMPTY_FINDINGS))
        )
        assert state.findings is not None
        assert state.findings.unresolved == ("no gluten-free statement found",)
