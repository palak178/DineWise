"""Node 3: close named gaps from the live web. Skipped when there are none.

**This is the agentic core.** The model picks the tools, writes the queries, reads the
results and decides when it is done; the loop is a budget, not a script:

    for turn in range(MAX_TURNS):
        resp = await router.complete(RESEARCHER, messages, tools=[SEARCH, FETCH])
        if not resp.tool_calls:
            return parse(resp)
        for call in resp.tool_calls:
            messages.append(wrap_untrusted(await TOOLS[call.name](**call.args)))

Four properties of that loop are deliberate and each exists because the obvious alternative
is worse:

**The allowlist is derived, never configured.** A page may be fetched only if its URL came
back from a search in this run. So a model that decides to fetch an internal address, a cloud
metadata endpoint or a URL it read inside a fetched page gets refused before any request is
sent - and the refusal is a trace event, not a silent no-op.

**Every fetched page is wrapped in a nonce-delimited envelope** and labelled as data. The
nonce is per-run and unguessable, so a page cannot close the envelope and speak as the
system. The prompt does not ask the model to *detect* attacks, because asking a model to
police its own input is not a control.

**The output is claims with verbatim quotes, never prose.** A researcher that returned
paragraphs would need something else to re-read them into facts, and that reader would be a
second place where a fact could be invented. Quotes also make the next node's job narrow
enough to be reliable: "does this sentence state this value" is a far easier question than
"is this summary accurate".

**Failure returns findings, not an exception.** Search being down is a *degradation*, not an
error: the product can still answer from the knowledge base while saying plainly that live
verification was unavailable. That sentence is the honest answer, and it is far better than
either an error page or a confident answer that hides the gap.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping  # runtime: used in an isinstance check in `_call_parts`
from typing import TYPE_CHECKING, Any, Final

from dinewise.agents.retriever import partition_planner_gaps
from dinewise.agents.state import Claim, NodeName, ResearchFindings
from dinewise.llm.prompts import load_prompt
from dinewise.llm.router import AllModelsFailed, Step
from dinewise.llm.structured import StructuredOutputError, complete_structured, try_parse
from dinewise.prose import humanize_gap_text
from dinewise.safety.injection import new_envelope_nonce, wrap_untrusted
from dinewise.schemas import Degradation
from dinewise.tools.web_fetch import web_fetch_tool_definition
from dinewise.tools.web_search import web_search_tool_definition

if TYPE_CHECKING:
    from dinewise.agents.state import PlanState, RunDeps
    from dinewise.db.models import RestaurantRow

logger = logging.getLogger(__name__)

__all__ = ["MAX_TURNS", "research_node"]

#: Tool-calling turns before the loop is cut off. Six allows roughly "search, fetch, search,
#: fetch, search, answer" - enough for three gaps at two calls each. A larger budget mostly
#: buys repetition: in practice a researcher that has not found a fact in three searches is
#: not about to, and the honest `unresolved` answer is the one the product wants anyway.
MAX_TURNS = 6

#: Stands in for an empty shortlist, because an empty section does not read as a fact.
#:
#: With nothing here the prompt rendered "## Shortlist" followed by a blank line, and a model
#: told "you are given a shortlist of real restaurants" and handed nothing did nothing: on
#: C-02, C-05, C-06 and D-03 the researcher made no search at all. An empty set is not the
#: absence of a task - it is the one case where the live web is the only thing that can
#: answer - so it has to be stated as a condition rather than shown as a gap.
_NO_SHORTLIST: Final = (
    "(empty - nothing in the knowledge base cleared the hard constraints for this request)"
)

#: Candidates described to the researcher. The gap report names specific restaurants, but the
#: model also needs enough of the shortlist to search sensibly. Eight keeps the prompt small
#: while covering three picks plus alternatives.
MAX_CANDIDATES_IN_PROMPT = 8

#: What `could_not_verify` says when live verification did not happen, one sentence per cause.
#:
#: These replace `tuple(g.detail for g in state.gap_report.gaps)`, which stood at all three
#: degraded exits and piped the *retriever's internal diagnostics* into the text a diner
#: reads. A real example, from `evals/results/reference-20261216T163328Z-responses/D-01.json`:
#:
#:     "peanut_free is declared as an allergy and 20 of 20 candidates have no verified
#:      first-party statement; inference is not acceptable for an allergy"
#:
#: Three things were wrong with it. It is written in the register of a log line, not of the
#: product. It duplicates what the verifier already says per restaurant, in better words and
#: with the phone number and the exact question attached. And `safety/citations.py` reads it
#: as an allergen claim carrying no citation - correctly, because it names an allergen, cites
#: nothing, and contains no phrase `safety/hedging.py` recognises as declining to assert. It
#: blocked nine of forty-seven cases in the first full eval run, and the grader was right to
#: block them: internal text had reached the user-facing surface.
#:
#: One sentence per *cause* rather than one per *gap*, because the gaps are already surfaced
#: individually. What a diner cannot learn anywhere else in the response is that the live
#: check did not run at all, and that is what each of these says. Each one carries a phrase
#: from `HEDGE_PHRASES` so the citation validator reads it as the disclaimer it is.
WEB_TOOLS_UNAVAILABLE_NOTE: Final = (
    "We could not reach the live web for this request, so nothing here was checked against "
    "anything newer than our stored snapshot."
)
RESEARCHER_MODEL_UNAVAILABLE_NOTE: Final = (
    "Our live-verification step could not run for this request, so nothing here was checked "
    "against anything newer than our stored snapshot."
)
RESEARCH_BUDGET_SPENT_NOTE: Final = (
    "We could not close every open question before the live-verification budget ran out, so "
    "some of what follows rests on our stored snapshot alone."
)


async def research_node(state: PlanState, deps: RunDeps) -> PlanState:
    """Run the tool loop until the gaps are closed or the budget is spent."""
    recorder = deps.recorder

    if not state.escalated:
        recorder.decision(
            "live web research",
            "skipped",
            "the knowledge base answered every hard constraint; no gap to close",
            node=NodeName.RESEARCHER.value,
        )
        return state

    if deps.searcher is None or deps.fetcher is None:
        # Configured off, or the tools could not be built. Degrade honestly: a knowledge-base
        # answer that *states* live verification was unavailable is a true answer.
        recorder.degradation(
            stage=NodeName.RESEARCHER.value,
            what_failed="live web tools are not available in this run",
            consequence=(
                "Answered from the knowledge base alone. Anything the stored data could not "
                "confirm is reported as unconfirmed rather than filled in."
            ),
            node=NodeName.RESEARCHER.value,
        )
        return state.with_degradation(
            Degradation(
                stage=NodeName.RESEARCHER.value,
                what_failed="live web search and fetch unavailable",
                consequence=(
                    "Facts the knowledge base could not confirm are reported as unconfirmed."
                ),
                occurred_at=deps.now,
            )
        ).advance(
            findings=ResearchFindings(
                unresolved=(WEB_TOOLS_UNAVAILABLE_NOTE,),
                notes="live web tools unavailable",
            )
        )

    with recorder.step("research", node=NodeName.RESEARCHER.value):
        try:
            findings = await _run_loop(state, deps)
        except AllModelsFailed as exc:
            logger.warning("researcher model ladder exhausted: %s", exc)
            recorder.degradation(
                stage=NodeName.RESEARCHER.value,
                what_failed=f"every researcher model failed: {exc}",
                consequence=(
                    "No live verification was performed. Unconfirmed facts are reported as "
                    "unconfirmed."
                ),
                node=NodeName.RESEARCHER.value,
            )
            state = state.with_degradation(
                Degradation(
                    stage=NodeName.RESEARCHER.value,
                    what_failed="researcher model unavailable",
                    consequence="Live verification did not run; gaps remain open and are stated.",
                    occurred_at=deps.now,
                )
            )
            findings = ResearchFindings(
                unresolved=(RESEARCHER_MODEL_UNAVAILABLE_NOTE,),
                notes="researcher model unavailable",
            )

    # Search-tool degradations (the DuckDuckGo fallback, a truncated result set) are carried
    # into the response so the UI can say which backend answered.
    for degradation in deps.searcher.degradations:
        state = state.with_degradation(degradation)

    return state.advance(findings=findings)


def _candidate_brief(rows: Mapping[str, RestaurantRow], state: PlanState) -> str:
    """The shortlist, as the researcher sees it.

    Includes the website, because the first instruction is "prefer the restaurant's own
    page", and a model that has to search for a URL we already hold wastes a turn and often
    lands on an aggregator instead.
    """
    lines = []
    for candidate in state.candidates[:MAX_CANDIDATES_IN_PROMPT]:
        row = rows.get(candidate.restaurant_id)
        if row is None:
            continue
        lines.append(
            f"- id: {row.id}\n"
            f"  name: {row.name}\n"
            f"  neighborhood: {row.neighborhood}\n"
            f"  address: {row.address or 'not on file'}\n"
            f"  website: {row.website}\n"
            f"  phone: {row.phone}"
        )
    return "\n".join(lines)


def _gap_brief(state: PlanState, rows: Mapping[str, RestaurantRow]) -> str:
    """The gaps, written as instructions to a searcher.

    Each gap names the restaurants it applies to, so the researcher searches for the three
    that lack hours rather than for all eight.

    Names, not ids, and that is a bug fix rather than a style choice. The ids used to be
    here, and a model asked for "every gap you could not close" copied this line back
    verbatim into `unresolved` - which `agents/verifier.py` turns into a `could_not_verify`
    entry a diner reads. `_sanitize_findings` scrubs the echo on the way out, but not
    putting the ids in the model's mouth is the cheaper half of the fix. The id-to-name
    mapping it needs for attributing claims is already in `_candidate_brief` above.
    """
    lines = []
    for gap in state.gap_report.gaps:
        named = [rows[rid].name for rid in gap.restaurant_ids if rid in rows]
        where = f" [restaurants: {', '.join(named)}]" if named else ""
        lines.append(f"- ({gap.kind.value}) {gap.detail}{where}")
    if state.plan:
        # Only the gaps that survived the overrule. Sending the researcher after a suspicion
        # the code already answered spends turns on a question with a known answer, and the
        # turn budget is the scarcest thing this node has. Recomputed rather than carried on
        # the state: same pure function, same two inputs, so it cannot drift from the
        # retriever's decision the way a copied field could.
        admitted, _ = partition_planner_gaps(state.plan.suspected_gaps, state.gap_report)
        lines.extend(f"- (planner-proposed) {g}" for g in admitted)
    return "\n".join(lines)


async def _run_loop(state: PlanState, deps: RunDeps) -> ResearchFindings:
    """The tool-calling loop. Returns findings; raises only if every model fails."""
    from dinewise.retrieval.search import load_rows

    recorder = deps.recorder
    searcher = deps.searcher
    fetcher = deps.fetcher
    assert searcher is not None and fetcher is not None  # guarded by the caller

    rows = await load_rows(deps.session, [c.restaurant_id for c in state.candidates])
    nonce = new_envelope_nonce()

    # Allow the shortlisted restaurants' own websites before the loop starts.
    #
    # The allowlist exists to stop the model being talked into fetching an attacker-chosen URL,
    # and it starts empty for exactly that reason. But a candidate's website comes from the
    # knowledge base - validated at build time, never from model output and never from fetched
    # page content - so it is not attacker-chosen in any sense the guard is defending against.
    # Leaving it out cost the thing the node exists to do: on the first live run the researcher
    # tried to read mcdonalds.com to answer a coeliac diner's gluten question and was refused
    # its own candidate's site, so the most authoritative source available was the one source
    # it could not open. The prompt's first instruction is "prefer the restaurant's own page";
    # until now the tool could not honour it.
    own_sites = [row.website for row in rows.values() if row.website]
    if own_sites:
        fetcher.allow_urls(own_sites)
        recorder.decision(
            "fetch allowlist",
            f"allowed {len(own_sites)} candidate website(s)",
            "a restaurant's own site is the authoritative source for its hours and allergen "
            "statements, and these URLs come from the KB rather than from anything the model "
            "or a fetched page said",
            node=NodeName.RESEARCHER.value,
        )

    coverage_check = not state.candidates
    recorder.decision(
        "research mode",
        "coverage check" if coverage_check else "gap closing",
        "nothing cleared the hard filters, so there is no shortlist to attach facts to and "
        "the live question is whether anywhere there fits at all"
        if coverage_check
        else "there is a shortlist, so the live question is the named gaps against it",
        node=NodeName.RESEARCHER.value,
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": load_prompt("researcher")},
        {
            "role": "user",
            "content": (
                "## Shortlist\n"
                f"{_candidate_brief(rows, state) or _NO_SHORTLIST}\n\n"
                "## Gaps to close\n"
                f"{_gap_brief(state, rows)}\n\n"
                "## Context\n"
                f"- the diner is going on {state.request.when.isoformat()}\n"
                f"- party of {state.request.party_size}\n"
                "- dietary needs at the table: "
                + (
                    ", ".join(
                        f"{n.kind.value} ({n.severity.value})" for n in state.request.dietary_needs
                    )
                    or "none declared"
                )
                # The budget is stated as a number rather than left to the prompt, because the
                # prompt is static and the cap is configuration. A researcher that does not
                # know what it has left spends it all on turn one - which is exactly what it
                # did on C-05, fetching eight homepages before it knew which page held the
                # answer, and then being refused the private-dining pages it asked for next.
                + f"\n- live budget: {searcher.limits.max_queries} search(es) and "
                f"{fetcher.calls_remaining} fetch(es) for the whole run\n\n"
                + (
                    "There is no shortlist. Search to find out what is actually out there, "
                    "then return the JSON: no claims, and one honest sentence per finding in "
                    "`unresolved`."
                    if coverage_check
                    else "Work through the gaps, then return the JSON."
                )
            ),
        },
    ]

    tools = [web_search_tool_definition(searcher.limits), web_fetch_tool_definition()]
    searched_any = False
    nagged = False

    for turn in range(MAX_TURNS):
        result = await deps.router.complete(
            Step.RESEARCHER,
            messages,
            recorder=recorder,
            tools=tools,
            prompt_label=f"researcher:turn{turn + 1}",
        )

        if not result.raw_tool_calls:
            # The model is done. Its text should be the findings JSON.
            parsed = _parse_findings(result.text, rows)
            if parsed is not None:
                return parsed
            # No tool calls and no parseable answer. Ask **once**, explicitly, for the JSON -
            # and once only. This used to `continue` unconditionally, so a model that answered
            # in prose was nagged again every turn until the budget ran out: on C-05 four of
            # six turns were spent this way, $0.18 and 40s of a 72s run buying nothing, and
            # the loop still ended at the same place it breaks to now. A second prose turn is
            # evidence this model will not emit the schema conversationally, so stop asking
            # and use the mechanism built for that - a schema-constrained call below.
            if nagged:
                recorder.decision(
                    "research loop",
                    "stopped asking for the schema",
                    "two turns in a row returned prose instead of tool calls or JSON; further "
                    "turns would buy repetition, so the findings are collected with a "
                    "schema-constrained call instead",
                    node=NodeName.RESEARCHER.value,
                )
                break
            nagged = True
            messages.append({"role": "assistant", "content": result.text})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Return only the JSON object with `claims` and `unresolved`. "
                        "If you found nothing, return empty `claims` and list each gap in "
                        "`unresolved`."
                    ),
                }
            )
            continue

        # `assistant_turn()` rather than a hand-built dict: the wire shape for a replayed
        # assistant turn is the router's business, and building it here is what produced a
        # `tool_calls` array with no `type` field and lost the whole node on Groq.
        messages.append(result.assistant_turn())
        for call in result.raw_tool_calls:
            name, args = _call_parts(call)
            if name == "web_search":
                searched_any = True
            content = await _dispatch(name, args, deps, nonce=nonce)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(call.get("id", "")),
                    "content": content,
                }
            )

    # Out of turns, or out of patience with a model answering in prose. Either way, ask for a
    # structured answer from what it gathered rather than discarding the whole conversation.
    recorder.decision(
        "research loop",
        "collecting findings under schema",
        f"the loop ended after {
            len([m for m in messages if m.get('role') == 'assistant'])
        } assistant turn(s) without findings in the required shape; asking once more with "
        "the schema enforced rather than discarding what it gathered",
        node=NodeName.RESEARCHER.value,
    )
    try:
        findings = await complete_structured(
            deps.router,
            Step.RESEARCHER,
            ResearchFindings,
            [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "Your tool budget is spent. Return the JSON now: every fact you can "
                        "support with a verbatim quote in `claims`, and every gap you could "
                        "not close in `unresolved`. Do not add facts you cannot quote."
                    ),
                },
            ],
            recorder=recorder,
        )
    except StructuredOutputError:
        return ResearchFindings(
            unresolved=(RESEARCH_BUDGET_SPENT_NOTE,),
            notes=(
                "the researcher exhausted its turn budget and did not produce a usable "
                "summary" + ("" if searched_any else "; no search was performed")
            ),
        )
    return _sanitize_findings(findings, rows)


def _call_parts(call: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Name and arguments from a provider tool-call blob.

    Providers disagree about the shape - some nest under `function`, some put arguments as a
    JSON string, some as an object. Normalising here keeps the disagreement out of the loop,
    which is the same reason `llm/structured.py` exists.
    """
    function = call.get("function", call)
    name = str(function.get("name", ""))
    raw_args = function.get("arguments", {})
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError:
            parsed = {}
        args = parsed if isinstance(parsed, dict) else {}
    else:
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    return name, args


async def _dispatch(name: str, args: Mapping[str, Any], deps: RunDeps, *, nonce: str) -> str:
    """Run one tool call and return the string the model will read.

    Tool *results* are what an injection rides in on, so everything returned from here is
    either a short structured summary we wrote (search) or a nonce-wrapped envelope (fetch).
    An unrecognised tool name returns an error string rather than raising: the model
    hallucinating a tool is a recoverable mistake, and telling it so is cheaper than failing
    the run.
    """
    recorder = deps.recorder
    searcher, fetcher = deps.searcher, deps.fetcher
    assert searcher is not None and fetcher is not None  # guarded by the caller

    if name == "web_search":
        query = str(args.get("query", "")).strip()
        if not query:
            return "error: web_search needs a non-empty `query`."
        response = await searcher.search(query)
        # A provider that failed and a provider that found nothing are different facts, and
        # this is where they used to be flattened into one. The trace said `ok: true` and the
        # model was told "returned no results", so a timed-out search looked exactly like a
        # thinly-covered neighborhood - to the reader of the trace, to the model reading the
        # tool result, and therefore to the diner. F-01 exists to catch precisely that.
        failed = bool(response.degradations) and not response.results
        why = "; ".join(d.what_failed for d in response.degradations)
        recorder.tool_call(
            "web_search",
            args={"query": query},
            result_digest=response.result_digest,
            result_preview=f"search failed: {why}" if failed else response.preview(),
            result_count=len(response.results),
            latency_ms=response.elapsed_ms,
            from_cassette=response.from_cassette,
            ok=not failed,
            error="search_failed" if failed else None,
            node=NodeName.RESEARCHER.value,
        )
        # The allowlist grows only here: the agent may fetch what this search returned.
        fetcher.guard.allow_urls(response.urls)
        if failed:
            return (
                f"web_search({query!r}) could not be completed: {why}. This is a failure of "
                "the search tool, not a finding about the restaurant - do not report it as "
                "'nothing published'. Try once more or move on, and leave the gap in "
                "`unresolved`."
            )
        if not response.results:
            return f"web_search({query!r}) returned no results."
        lines = [
            f"{r.rank}. {r.title}\n   url: {r.url}\n   snippet: {r.snippet[:300]}"
            for r in response.results
        ]
        truncation = f"\n[{response.truncation_reason}]" if response.truncation_reason else ""
        return (
            f"web_search({query!r}) via {response.backend.value}:\n"
            + "\n".join(lines)
            + truncation
            + "\n[Snippets are a third party's paraphrase. Fetch the page before quoting.]"
        )

    if name == "web_fetch":
        url = str(args.get("url", "")).strip()
        if not url:
            return "error: web_fetch needs a non-empty `url`."
        outcome = await fetcher.fetch(url)
        recorder.tool_call(
            "web_fetch",
            args={"url": url},
            result_digest=outcome.result_digest,
            result_preview=outcome.preview(),
            latency_ms=outcome.elapsed_ms,
            waited_ms=outcome.waited_ms,
            ok=outcome.ok,
            error=None if outcome.ok else str(outcome.refusal_reason),
            from_cassette=outcome.from_cassette,
            node=NodeName.RESEARCHER.value,
        )
        if outcome.content is None:
            detail = outcome.refusal.detail if outcome.refusal else f"status {outcome.status}"
            return (
                f"web_fetch({url!r}) failed: {outcome.refusal_reason or 'fetch_failed'} - "
                f"{detail}. Do not claim anything about this page."
            )
        return wrap_untrusted(outcome.content, nonce=nonce)

    return f"error: unknown tool {name!r}. Available tools: web_search, web_fetch."


def _parse_findings(text: str, rows: Mapping[str, RestaurantRow]) -> ResearchFindings | None:
    """Parse a findings object out of free text, or return None.

    Returning None rather than raising is deliberate: a turn that is not the findings JSON is
    an ordinary event in a tool loop, and the loop answers it by asking again.
    """
    if not text.strip():
        return None
    findings, error = try_parse(text, ResearchFindings)
    if findings is None:
        logger.debug("researcher turn was not findings JSON: %s", error)
        return None
    return _sanitize_findings(findings, rows)


def _sanitize_findings(
    findings: ResearchFindings, rows: Mapping[str, RestaurantRow]
) -> ResearchFindings:
    """Make model-authored findings fit to carry forward. Every return path goes through here.

    Two separate jobs, deliberately in one function because every exit from the research
    loop needs both and a path that skipped one was exactly the defect being fixed:

    1. **Drop claims about restaurants that are not on the shortlist.** A claim against an
       unknown id cannot be verified against anything and cannot be rendered, so keeping it
       would mean carrying an unusable fact into the verifier. Dropping it keeps the gap
       open, which produces an honest "could not confirm" rather than a silent one.
    2. **Scrub the `unresolved` strings.** These are the only model-authored prose in this
       node's output that reaches a user unrewritten - `agents/verifier.py:_unresolved_items`
       lifts each one straight into a `could_not_verify.why`. A graded run proved what that
       costs: the model echoed our own brief back, internal ids and all, and the leaked
       eleven-digit OSM node id then read as a fabricated phone number to
       `safety/citations.py`. The scrub is not injection defence - `safety/injection.py`
       owns that - it is the boundary between our storage keys and the product's voice.
    """
    kept = tuple(c for c in findings.claims if c.restaurant_id in rows)
    dropped = len(findings.claims) - len(kept)
    names = {row_id: row.name for row_id, row in rows.items()}
    unresolved = tuple(
        cleaned
        for cleaned in (humanize_gap_text(u, names) for u in findings.unresolved)
        # An `unresolved` line that was *nothing but* scaffolding leaves an empty string,
        # and an empty "we could not verify" entry is worse than no entry: it tells the
        # diner something is wrong without saying what.
        if cleaned
    )
    update: dict[str, object] = {}
    if unresolved != findings.unresolved:
        update["unresolved"] = unresolved
    if dropped:
        unknown = sorted({c.restaurant_id for c in findings.claims if c.restaurant_id not in rows})
        logger.info("dropped %d claim(s) against unknown restaurant ids: %s", dropped, unknown)
        update["claims"] = kept
        update["notes"] = (
            f"{findings.notes} [{dropped} claim(s) dropped: ids not on the shortlist: {unknown}]"
        ).strip()[:600]
    return findings.model_copy(update=update) if update else findings


def claims_for(findings: ResearchFindings | None, restaurant_id: str) -> tuple[Claim, ...]:
    """Claims about one restaurant. Used by the verifier."""
    if findings is None:
        return ()
    return tuple(c for c in findings.claims if c.restaurant_id == restaurant_id)
