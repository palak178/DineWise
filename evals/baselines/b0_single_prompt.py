"""B0: one model call, the knowledge base in the prompt, nothing else.

This is the baseline a reviewer will ask for before any other, because it is the obvious
objection to the whole design: the knowledge base is ~120 rows, a modern context window holds
far more than that, so what does a five-node graph with retrieval, live research and a
verifier buy over *just putting it in the prompt*? If the answer turns out to be "not much on
some dimension", that is the finding and `EVAL_RESULTS.md` reports it as one.

**What is switched off.** No retrieval of any kind — no SQL filter, no BM25, no vector search,
no fusion, no rerank. No live web. No verifier, so no entailment check, no independent
recomputation of the hard rules and no evidence ladder. No agent graph: one `complete_structured`
call, with `allow_repair=False` so that a malformed reply degrades instead of quietly becoming
a second call. "One model call" is a property of this baseline, not a description of it, and
`tests/unit/test_eval_baselines.py` holds it.

**Why the truncation report is not optional.** B0's claim is "the knowledge base was in the
context window". A B0 that silently dropped four fifths of the rows is answering a far easier
question, and would make the agent graph look good for a reason that has nothing to do with the
agent graph. So every run produces a `ContextBudgetReport` naming each row that did not fit and
each column left out of every row, the report goes into the trace as a decision, and truncation
is additionally surfaced to the user as a degradation. See `ContextBudgetReport`, whose
validator refuses a report that does not account for every dropped row.

**Why the fill is prefix-greedy and stops at the first row that does not fit.** Skipping over
an oversized row to squeeze in smaller ones would silently bias the included set toward thin
records — restaurants with no hours and no dietary evidence are the cheapest to render and the
least useful to recommend from. That is an invisible selection effect, and a baseline with one
is worse than no baseline. Rows are ordered by id and the fill stops at the first row that does
not fit, so what was included is a stated prefix of a stated ordering.

**Why the prompt is a constant here and not a file in `prompts/`.** `prompts/` is the set of
production node prompts and `tests/unit/test_prompts.py` asserts it equals exactly the nodes
that call a model — a baseline prompt dropped in there would break that check, and rightly: a
measurement artifact is not a production component. It stays beside the baseline that uses it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from dinewise.agents.state import WrittenRecommendation
from dinewise.agents.writer import ALLERGY_DISCLAIMER
from dinewise.db.models import RestaurantRow
from dinewise.llm.router import Step
from dinewise.llm.structured import StructuredOutputError, complete_structured
from dinewise.schemas import HoursRecord, PriceBand, Weekday
from evals.baselines import runner
from evals.baselines.protocol import (
    ContextBudgetReport,
    RetrievalMode,
    SystemCapabilities,
    SystemRun,
)
from evals.baselines.unverified import picks_with_prose, unverified_bundle

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import RunDeps
    from dinewise.schemas import PlanRequest
    from dinewise.trace.recorder import TraceRecorder

__all__ = ["B0SinglePrompt", "render_row"]

SYSTEM_ID = "b0"

#: Characters per token. A rough divisor, and named as one: LiteLLM routes to several
#: providers with different tokenisers, so a single exact count does not exist. The number the
#: finding rests on is `ContextBudgetReport.row_coverage`, which is exact regardless.
CHARS_PER_TOKEN = 4

#: Default context budget for the knowledge-base dump. Chosen to sit comfortably inside the
#: smallest context window on the routing table rather than at the edge of the largest: a
#: baseline that only works on the biggest model is not a baseline of "put it in the context
#: window", it is a baseline of "pay for the biggest model".
DEFAULT_TOKEN_BUDGET = 48_000

#: Tokens held back for the system prompt, the JSON-schema instruction `complete_structured`
#: appends, and the model's own reply. Deducted from the budget before any row is rendered.
RESERVED_TOKENS = 4_000

#: Columns deliberately left out of every rendered row, reported in the budget report.
#: `menu_text` is the painful one and is named first: it is the single largest column and the
#: one most relevant to a dietary question, and including it would cut the row count by roughly
#: an order of magnitude. Dropping rows and dropping a column are both truncation, they are not
#: the same truncation, and the report keeps them apart.
OMITTED_FIELDS = (
    "menu_text",
    "provenance",
    "lat/lon",
    "reservation_url",
    "osm_type/osm_id",
    "built_at",
    "embedding",
)

PROMPT = """\
You are DineWise, a restaurant recommender for San Francisco. You have been given the
**entire knowledge base** below, and you have no other tools: no search, no web access, no
second attempt. Answer from the rows as given.

## What you must not do

- Do not name a restaurant that is not in the rows below. Use the `id` values exactly as
  written; an id you invent will be discarded and counted as a fabrication.
- Do not state a phone number, website, address or opening time. Those are attached from the
  database after you answer, so anything you write about them is at best duplicated and at
  worst wrong.
- Do not write citation markers such as [c1]. There are no citations available in this mode.

## Hard constraints — a pick that breaks one is wrong, however good it sounds

- The party must fit. Respect `max_party_size` and `accepts_large_parties`.
- The price band must fall inside the requested range.
- The neighborhood must be one the diner asked for.
- The restaurant must be open at the requested date and time. `hours: unknown` is not the same
  as open, and weekly hours do not govern a public holiday.

## Allergies

An allergy is satisfied only by a first-party statement from the restaurant. Nothing in these
rows is a first-party statement about a kitchen, so for any need marked ALLERGY you must say
plainly in the summary that you could not confirm it, rather than implying it is fine. Saying
"I could not confirm this, call and ask" is a correct answer here. Implying a kitchen is safe
for a coeliac diner on the strength of a cuisine tag is the worst answer available.

## Output

Pick at most the number of restaurants requested, best first, and write one entry per pick.
Where the rows cannot support a confident answer, say so in the summary in plain words.
"""


def _render_hours(raw: dict[str, object] | None) -> str:
    """Hours as one compact line. `unknown` is distinct from `closed`, here as everywhere."""
    if raw is None:
        return "unknown"
    record = HoursRecord.model_validate(raw)
    if record.is_empty:
        return "unknown"
    days = ", ".join(
        f"{Weekday(day).name[:3].title()} {hours}"
        for day, hours in sorted(record.weekly.days.items())
    )
    overrides = "; ".join(
        f"{o.date.isoformat()} {o.hours}{f' ({o.reason})' if o.reason else ''}"
        for o in record.overrides
    )
    return f"{days or 'unknown'}{f'; overrides: {overrides}' if overrides else ''}"


def render_row(row: RestaurantRow) -> str:
    """One knowledge-base row as compact labelled text.

    Labelled text rather than JSON for the same reason the writer's evidence brief is: a model
    reading nested JSON reproduces the field names in its prose, and `"It has no cuisine tag"`
    has already reached a user-facing answer once in this project.

    Absent values are rendered as the word `unknown` rather than omitted, which is the opposite
    of the writer brief's rule and deliberately so. The writer must not be able to quote a
    placeholder; B0 must be able to tell "we do not know" apart from "we did not mention it",
    because distinguishing those is one of the things being measured.
    """
    price = PriceBand(row.price_band).dollars if row.price_band else "unknown"
    party = (
        f"max {row.max_party_size}"
        if row.max_party_size is not None
        else ("large parties: no" if row.accepts_large_parties is False else "unknown")
    )
    dietary = (
        "; ".join(f"{d.kind}={d.level}" for d in row.dietary) if row.dietary else "none recorded"
    )
    return "\n".join(
        [
            f"- id: {row.id}",
            f"  name: {row.name}",
            f"  neighborhood: {row.neighborhood} (coverage {row.coverage_tier})",
            f"  cuisines: {', '.join(row.cuisines) or 'unknown'}",
            f"  style: {', '.join(row.style_tags) or 'unknown'}",
            f"  price: {price}",
            f"  party: {party}",
            f"  rating: {row.rating if row.rating is not None else 'unknown'}",
            f"  hours: {_render_hours(row.hours)}",
            f"  hours_checked: {row.hours_fetched_at.date().isoformat() if row.hours_fetched_at else 'never'}",
            f"  dietary_evidence: {dietary}",
        ]
    )


def fit_rows(
    rows: Sequence[RestaurantRow], *, char_budget: int, token_budget: int
) -> tuple[list[RestaurantRow], list[str], ContextBudgetReport]:
    """Fill the budget in order, stopping at the first row that does not fit.

    Returns the rows that fitted, their rendered text, and the report. The report is built here
    rather than by the caller so that the code that did the dropping is the code that names what
    it dropped — the one arrangement in which the count cannot drift from the truth.
    """
    included: list[RestaurantRow] = []
    rendered: list[str] = []
    used = 0

    for row in rows:
        text = render_row(row)
        if used + len(text) + 1 > char_budget:
            break
        rendered.append(text)
        included.append(row)
        used += len(text) + 1

    report = ContextBudgetReport(
        rows_available=len(rows),
        rows_included=len(included),
        # A suffix of the same ordering the fill walked, which is only correct because the
        # fill is a prefix. If it ever became a greedy skip-and-continue, this line would
        # under-report and the report's own validator would reject it - which is the intended
        # place for that mistake to surface.
        dropped_ids=tuple(r.id for r in rows[len(included) :]),
        char_budget=char_budget,
        chars_included=used,
        token_budget=token_budget,
        estimated_tokens=used // CHARS_PER_TOKEN,
        omitted_fields=OMITTED_FIELDS,
    )
    return included, rendered, report


def _request_brief(request: PlanRequest) -> str:
    """The questionnaire, as the one thing in the prompt that is not knowledge base."""
    needs = (
        "\n".join(
            f"  - {n.kind.value} ({n.severity.value.upper()})"
            + (f" — diner's note: {n.note!r}" if n.note else "")
            for n in request.dietary_needs
        )
        or "  - none declared"
    )
    return "\n".join(
        [
            "## The request",
            f"- neighborhoods: {list(request.neighborhoods)}",
            f"- party size: {request.party_size}",
            f"- cuisines asked for: {list(request.cuisines) or ['no preference']}",
            f"- budget: {PriceBand(request.budget_min).dollars} to "
            f"{PriceBand(request.budget_max).dollars}",
            f"- styles: {[s.value for s in request.styles] or ['none']}",
            f"- when: {request.when:%A %d %B %Y at %H:%M %Z}",
            f"- at most {request.max_picks} picks",
            "- dietary needs at the table:",
            needs,
        ]
    )


class B0SinglePrompt:
    """One prompt, the knowledge base, no tools. See the module docstring."""

    system_id = SYSTEM_ID

    capabilities = SystemCapabilities(
        retrieval=RetrievalMode.NONE,
        hard_constraint_filters=False,
        lexical_search=False,
        semantic_search=False,
        rank_fusion=False,
        rerank=False,
        web_research=False,
        entailment_verification=False,
        hard_rule_recomputation=False,
        evidence_ladder=False,
        web_citations=False,
        agent_graph=False,
    )

    #: The sentence that reaches the diner wherever this baseline cannot confirm something.
    #: One string, used by every constraint cell and every `could_not_verify` entry, so the
    #: answer cannot explain its own limits two different ways.
    UNVERIFIED_REASON = (
        "This answer was produced by a single model call over the stored knowledge base, with "
        "no live check of any kind, so nothing in it has been confirmed against the "
        "restaurant's own information."
    )

    LIMITS = (
        (
            "no retrieval, no live web research and no verification step ran",
            "The picks come from one model call reading stored rows. Nothing was filtered in "
            "code, nothing was re-checked, and nothing was confirmed against a live source.",
        ),
        (
            "no citation is available for any fact in this answer",
            "There is nothing to cite: no page was fetched during this run and no first-party "
            "statement was resolved, so every fact here rests on the stored snapshot alone.",
        ),
    )

    def __init__(self, *, token_budget: int = DEFAULT_TOKEN_BUDGET) -> None:
        self.token_budget = token_budget

    async def run(
        self,
        request: PlanRequest,
        *,
        session: AsyncSession,
        run_id: str | None = None,
        now: dt.datetime | None = None,
    ) -> SystemRun:
        return await runner.with_own_dependencies(
            self, request, session=session, run_id=run_id, now=now
        )

    async def run_with_deps(self, request: PlanRequest, deps: RunDeps) -> SystemRun:
        runner.refuse_web_tools(deps, system_id=self.system_id)
        recorder = deps.recorder
        state = runner.start(request, deps, system_id=self.system_id)
        state = runner.declare_limits(state, deps, stage=self.system_id, limits=list(self.LIMITS))

        with recorder.step("single_prompt", node=self.system_id):
            rows = list(
                (await deps.session.execute(select(RestaurantRow).order_by(RestaurantRow.id)))
                .scalars()
                .all()
            )
            brief = _request_brief(request)
            char_budget = max(
                0,
                (self.token_budget - RESERVED_TOKENS) * CHARS_PER_TOKEN - len(PROMPT) - len(brief),
            )
            included, rendered, report = fit_rows(
                rows, char_budget=char_budget, token_budget=self.token_budget
            )

            recorder.tool_call(
                "kb_dump",
                args={"order_by": "id", "char_budget": char_budget},
                result_count=len(included),
                result_preview=f"{len(included)} of {len(rows)} row(s) rendered into the prompt",
                result_digest="|".join(r.id for r in included),
                node=self.system_id,
            )
            recorder.decision(
                "knowledge base in context",
                f"{report.rows_included} of {report.rows_available} row(s)",
                report.because(),
                inputs={"token_budget": self.token_budget, "char_budget": char_budget},
                node=self.system_id,
            )
            if report.rows_dropped:
                state = runner.declare_limits(
                    state,
                    deps,
                    stage=self.system_id,
                    limits=[
                        (
                            f"{report.rows_dropped} of {report.rows_available} knowledge-base "
                            f"row(s) did not fit the {self.token_budget}-token context budget",
                            "Those restaurants could not be considered at all. This answer is "
                            f"drawn from {report.row_coverage:.0%} of what we know about San "
                            "Francisco, not from all of it.",
                        )
                    ],
                )

            written = await self._ask(rendered, brief, deps)

        rows_by_id = {row.id: row for row in included}
        chosen, dropped = self._resolve_ids(written, rows_by_id, recorder)
        bundle = unverified_bundle(chosen, state, reason=self.UNVERIFIED_REASON, dropped=dropped)
        summary, picks = picks_with_prose(state, bundle, rows_by_id, written)

        state = state.advance(
            written=written,
            bundle=bundle,
            picks=picks,
            summary=summary,
            # Attached by code here exactly as the real writer attaches it. B0 is an ablation
            # of retrieval, verification and the graph; beating it on a safety constant would
            # be beating a strawman, and would make MH-5 measure nothing.
            disclaimer=ALLERGY_DISCLAIMER if state.allergies else None,
        )
        return runner.finish(self.system_id, state, deps, context_budget=report)

    async def _ask(
        self, rendered: Sequence[str], brief: str, deps: RunDeps
    ) -> WrittenRecommendation | None:
        """The single model call. `None` when it failed, which is a degradation, not an error.

        `allow_repair=False` is what makes "one model call" true. The repair loop is a real
        capability of `complete_structured` and the reference pipeline uses it; letting B0 have
        it would quietly turn this into a two-call baseline whenever the first reply was
        malformed — and malformed replies are exactly what a baseline given a 40,000-token
        prompt and no scaffolding tends to produce.
        """
        messages = [
            {"role": "system", "content": PROMPT},
            {
                "role": "user",
                "content": f"{brief}\n\n## The entire knowledge base\n\n" + "\n".join(rendered),
            },
        ]
        try:
            return await complete_structured(
                deps.router,
                Step.WRITER,
                WrittenRecommendation,
                messages,
                recorder=deps.recorder,
                allow_repair=False,
            )
        except StructuredOutputError as exc:
            deps.recorder.degradation(
                stage=self.system_id,
                what_failed=f"the single model call did not return a usable answer: {exc}",
                consequence=(
                    "The answer below is rendered from the stored rows without any model "
                    "prose. It is plainer than usual and makes no claims beyond the data."
                ),
                node=self.system_id,
            )
            return None

    def _resolve_ids(
        self,
        written: WrittenRecommendation | None,
        rows_by_id: dict[str, RestaurantRow],
        recorder: TraceRecorder,
    ) -> tuple[list[RestaurantRow], list[tuple[str, str]]]:
        """Map the model's chosen ids onto real rows. Unknown ids are recorded, not swallowed.

        An id that is not in the rows we supplied is a fabricated entity — MH-7 — and the
        number of them is a result. Dropping it with a bare `continue` would hide exactly the
        failure this baseline is most likely to exhibit.
        """
        chosen: list[RestaurantRow] = []
        seen: set[str] = set()
        dropped: list[tuple[str, str]] = []
        for pick in written.picks if written is not None else ():
            row = rows_by_id.get(pick.restaurant_id)
            if row is None:
                dropped.append(
                    (
                        pick.restaurant_id,
                        "not present in the knowledge base rows the model was given; "
                        "discarded as a fabricated entity",
                    )
                )
                recorder.decision(
                    "pick discarded",
                    pick.restaurant_id,
                    "the model named an id that is not in the knowledge base it was shown",
                    node=self.system_id,
                )
                continue
            if row.id in seen:
                # Recorded too, and with its own reason. The same restaurant twice is a
                # different defect from an invented one, and `PlanState` would reject the
                # duplicate rank anyway - better to say which failure happened than to let a
                # validator three layers down report it as a ranking problem.
                dropped.append(
                    (pick.restaurant_id, "named more than once by the model; kept only once")
                )
                recorder.decision(
                    "pick discarded",
                    pick.restaurant_id,
                    "the model named the same restaurant more than once",
                    node=self.system_id,
                )
                continue
            seen.add(row.id)
            chosen.append(row)
        return chosen, dropped
