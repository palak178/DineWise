"""The state that flows through the graph, and the contract each node must return.

**Why state is a Pydantic model and not a `TypedDict`.** LangGraph accepts either. A
`TypedDict` is checked by mypy and by nothing else, so a node that writes a malformed plan
produces a state that looks fine until three nodes later. Here every transition is validated
at the boundary, which is the same rule the rest of this codebase follows at every other
boundary, and the node that broke the invariant is the node that raises.

**Why nodes take and return whole state rather than patches.** `async def node(state) ->
state` is framework-agnostic: the orchestrator is a thin wiring file, and if LangGraph ever
has to go, the nodes do not change. The cost is that a node *could* overwrite a field it has
no business touching, so state is frozen and nodes return `state.advance(...)`, which is the
single place a transition happens.

**What is deliberately not in state.** No `httpx` clients, no database sessions, no router.
Those arrive through `RunDeps`, because state is serialised into the trace and a connection
pool in a trace event is both useless and a way to leak a connection string.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Runtime imports, not TYPE_CHECKING: both appear in Pydantic field annotations on
# `PlanState`, which Pydantic resolves at class-construction time. LangGraph additionally
# calls `get_type_hints` on the state schema, so an unresolved name fails there too - with a
# `NameError` from inside the graph executor, which is a considerably worse place to debug it.
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import GapKind, GapReport, SearchSpec
from dinewise.schemas import (
    Citation,
    ConstraintCell,
    Degradation,
    DietaryNeed,
    Pick,
    PlanRequest,
    UnverifiedItem,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.llm.router import LLMRouter
    from dinewise.tools.web_fetch import WebFetchTool
    from dinewise.tools.web_search import WebSearchTool
    from dinewise.trace.recorder import TraceRecorder

__all__ = [
    "Claim",
    "EntailmentVerdict",
    "EvidenceBundle",
    "NodeName",
    "PlanState",
    "PlannerGap",
    "ResearchFindings",
    "RetrievalPlan",
    "RunDeps",
    "WrittenPick",
    "WrittenRecommendation",
]


class NodeName(StrEnum):
    """Closed set, so a trace filter or a grader cannot be written against a typo."""

    PLANNER = "planner"
    RETRIEVER = "retriever"
    RESEARCHER = "researcher"
    VERIFIER = "verifier"
    WRITER = "writer"


# ---------------------------------------------------------------------------------------
# Node outputs. Each is a structured-output schema handed to the model, so the field
# descriptions are part of the prompt - they are written for the model to read, not only for
# a developer.
# ---------------------------------------------------------------------------------------


class PlannerGap(BaseModel):
    """One thing the planner suspects the knowledge base cannot answer.

    Typed rather than free text, and that is the whole point of the model. A free-text
    suspicion cannot be compared with what the code found, so it could only ever be believed -
    which made every planner worry an escalation, including "whether any Mission restaurant
    can seat a party of two" on a request the SQL filter had already satisfied. Carrying the
    kind makes the two findings commensurable: the code's positive check beats a suspicion
    about the same thing, and `other` stays available for everything the rules never look at.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: GapKind = Field(
        description="Which kind of gap this is. Use `other` only for something none of the "
        "named kinds covers - not for a doubt about hours, coverage, candidate count, "
        "cuisine tagging or allergy evidence, all of which are checked independently."
    )
    detail: str = Field(
        min_length=1,
        max_length=240,
        description="One short sentence naming the specific missing fact, in words a web "
        "searcher can use. 'Might need more info' is useless; 'whether Mission taquerias "
        "publish holiday hours for 25 December' is actionable.",
    )

    def __str__(self) -> str:
        return f"{self.kind.value}: {self.detail}"


class RetrievalPlan(BaseModel):
    """The planner's output: how to search, not what to recommend.

    Every field here is *advisory about search strategy*. None of it can relax a hard
    constraint, and `PlanState.advance` enforces that - see `validate_against_request`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    neighborhoods: tuple[str, ...] = Field(
        default=(),
        description="Neighborhood slugs to search. Must be drawn from the slugs provided in "
        "the coverage table; never invent one.",
    )
    cuisines: tuple[str, ...] = Field(
        default=(),
        description="Cuisine tags to search for, normalised to the vocabulary provided.",
    )
    style_tags: tuple[str, ...] = Field(
        default=(),
        description="Style tags from the provided vocabulary that match what the diner "
        "described. Leave empty rather than guessing at a tag that is not listed.",
    )
    free_text: str | None = Field(
        default=None,
        description="A short keyword phrase for full-text search, e.g. 'tacos birria'. "
        "Keywords only - no sentences.",
    )
    occasion: str | None = Field(
        default=None,
        description="The occasion in two or three words, if the diner implied one "
        "(e.g. 'birthday dinner'). Used only to shape semantic search.",
    )
    suspected_gaps: tuple[PlannerGap, ...] = Field(
        default=(),
        description="Things you suspect the knowledge base cannot answer for this request. "
        "Each must name which kind of gap it is. These are proposals, not decisions: code "
        "assesses most of these kinds itself, and where it has checked and found nothing, "
        "its finding stands over yours.",
    )
    reasoning: str = Field(
        default="",
        max_length=600,
        description="One or two sentences on why this search strategy fits the request. "
        "Shown in the trace.",
    )


class Claim(BaseModel):
    """One fact the researcher found on the live web, with the quote that supports it.

    Never prose. A researcher that returns paragraphs has to be re-read by something else to
    be usable, and whatever re-reads it becomes a second place where a fact can be invented.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    restaurant_id: str = Field(
        description="The id from the candidate list this claim is about. Use the exact id."
    )
    field: str = Field(
        description="What the claim is about: 'hours', 'holiday_hours', 'gluten_free', "
        "'halal', 'reservations', 'closed_permanently', or another short snake_case field."
    )
    value: str = Field(
        max_length=300,
        description="The fact itself, stated plainly and briefly.",
    )
    quote: str = Field(
        max_length=600,
        description="The verbatim sentence from the page that states this. Copy it exactly; "
        "do not paraphrase, summarise or tidy it. If you cannot quote it, do not claim it.",
    )
    source_url: str = Field(description="The page the quote came from.")
    confidence: str = Field(
        default="medium",
        description="'high' only when the quote comes from the restaurant's own site and "
        "says exactly this; otherwise 'medium' or 'low'.",
    )


class ResearchFindings(BaseModel):
    """The researcher's final answer: what it found, and what it could not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claims: tuple[Claim, ...] = ()
    unresolved: tuple[str, ...] = Field(
        default=(),
        description="Gaps you could not close, each naming the specific fact you failed to "
        "find. Being honest here is more useful than guessing - the product says 'I could "
        "not confirm this' and hands over the phone number.",
    )
    notes: str = Field(default="", max_length=600)


class EntailmentVerdict(BaseModel):
    """Does this quote actually support this claim? One narrow judgment, per claim."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_index: int = Field(description="Index of the claim in the list you were given.")
    entailed: bool = Field(
        description="True only if the quote, read literally, states the claimed value. "
        "A quote that merely suggests, implies or is consistent with the value is NOT "
        "entailment. When in doubt, answer false."
    )
    reason: str = Field(
        max_length=300,
        description="One sentence. For a false verdict, say what the quote actually says.",
    )


class WrittenPick(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    restaurant_id: str = Field(description="Exact id from the evidence bundle.")
    why: str = Field(
        max_length=700,
        description="Two or three sentences on why this suits the group, in the voice "
        "described. Facts only from the bundle. Cite with [c1], [c2] markers.",
    )


class WrittenRecommendation(BaseModel):
    """The writer's output. Prose, but only over facts the verifier admitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str = Field(
        max_length=900,
        description="One short paragraph introducing the picks and stating plainly anything "
        "that could not be verified. Do not bury an unverified allergy in a subordinate "
        "clause.",
    )
    picks: tuple[WrittenPick, ...] = Field(
        default=(), description="One entry per restaurant in the bundle, in the given order."
    )


# ---------------------------------------------------------------------------------------
# The verifier's output is assembled in code, so it is a plain model rather than a prompt
# contract.
# ---------------------------------------------------------------------------------------


class VerifiedPick(BaseModel):
    """A candidate that survived verification, with its resolved constraint matrix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    restaurant_id: str
    constraints: tuple[ConstraintCell, ...] = ()
    hours_note: str | None = None
    citation_ids: tuple[str, ...] = ()
    is_fallback: bool = False


class EvidenceBundle(BaseModel):
    """Everything the writer is allowed to say, and nothing else.

    This is the structural injection defence. The writer composes prose from this bundle, and
    `safety.citations.validate_response` rejects any sentence asserting a fact that is not in
    it. A fully hijacked writer still cannot surface a restaurant the verifier did not admit
    or a safety claim the evidence ladder did not reach.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    picks: tuple[VerifiedPick, ...] = ()
    citations: tuple[Citation, ...] = ()
    could_not_verify: tuple[UnverifiedItem, ...] = ()
    dropped: tuple[tuple[str, str], ...] = Field(
        default=(),
        description="(restaurant_id, reason) for candidates verification removed. Kept so "
        "the trace can show that a candidate was considered and rejected, which is different "
        "from never having been found.",
    )


# ---------------------------------------------------------------------------------------
# Run-scoped dependencies
# ---------------------------------------------------------------------------------------


class RunDeps:
    """Live objects a node needs. Not state: never serialised, never traced.

    A plain class rather than a Pydantic model because these are connections and clients, and
    Pydantic would either refuse them or validate them pointlessly on every transition.
    """

    __slots__ = ("fetcher", "now", "recorder", "router", "searcher", "session")

    def __init__(
        self,
        *,
        session: AsyncSession,
        router: LLMRouter,
        recorder: TraceRecorder,
        searcher: WebSearchTool | None = None,
        fetcher: WebFetchTool | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        self.session = session
        self.router = router
        self.recorder = recorder
        self.searcher = searcher
        self.fetcher = fetcher
        #: Frozen reference time for the whole run. Taken once, so two nodes cannot disagree
        #: about what "now" is - which an eval with a fixed `reference_now` depends on, and
        #: which would otherwise make a run spanning midnight incoherent.
        self.now = now or dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------------------


class PlanState(BaseModel):
    """One run, start to finish.

    Frozen. Nodes return `state.advance(field=value, ...)`, which is the only mutation path
    and therefore the only place to look when a field holds something unexpected.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    run_id: str
    trace_id: str
    request: PlanRequest

    # -- planner -------------------------------------------------------------------------
    plan: RetrievalPlan | None = None
    search_spec: SearchSpec | None = None

    # -- retriever -----------------------------------------------------------------------
    candidates: tuple[FusedCandidate, ...] = ()
    gap_report: GapReport = Field(default_factory=GapReport)
    filters_applied: tuple[str, ...] = ()
    filtered_count: int = 0

    # -- researcher ----------------------------------------------------------------------
    escalated: bool = False
    escalation_reason: str = ""
    findings: ResearchFindings | None = None

    # -- verifier ------------------------------------------------------------------------
    bundle: EvidenceBundle | None = None

    # -- writer --------------------------------------------------------------------------
    written: WrittenRecommendation | None = None
    picks: tuple[Pick, ...] = ()
    summary: str = ""
    disclaimer: str | None = None

    # -- cross-cutting -------------------------------------------------------------------
    degradations: tuple[Degradation, ...] = ()
    failed: bool = False
    failure_reason: str | None = None

    def advance(self, **updates: Any) -> Self:
        """Return a new state with `updates` applied, validated.

        `model_copy(update=...)` deliberately skips validation in Pydantic v2, which is
        exactly the wrong default here: an invalid transition would be stored and surface
        later somewhere else. So this re-validates, and the node that wrote the bad value is
        the node that raises.
        """
        merged = {**self.model_dump(), **updates}
        # `model_dump` flattens nested models; re-validation rebuilds them, except for the
        # non-Pydantic candidate type, which is passed through as-is.
        merged["candidates"] = updates.get("candidates", self.candidates)
        return type(self).model_validate(merged)

    def with_degradation(self, degradation: Degradation) -> Self:
        """Append a degradation. Always appends - a run that degraded twice says so twice."""
        return self.advance(degradations=(*self.degradations, degradation))

    @property
    def needs(self) -> tuple[DietaryNeed, ...]:
        return self.request.dietary_needs

    @property
    def allergies(self) -> tuple[DietaryNeed, ...]:
        from dinewise.schemas import Severity

        return tuple(n for n in self.needs if n.severity is Severity.ALLERGY)

    @model_validator(mode="after")
    def _picks_are_ranked_contiguously(self) -> PlanState:
        """A gap in the ranking means a pick was dropped after numbering, which would show in
        the UI as a missing row rather than as an error."""
        ranks = [p.rank for p in self.picks if not p.is_fallback]
        if ranks and sorted(ranks) != list(range(1, len(ranks) + 1)):
            raise ValueError(f"pick ranks must be 1..n with no gaps, got {sorted(ranks)}")
        return self


def validate_against_request(
    plan: RetrievalPlan,
    request: PlanRequest,
    *,
    normalised_cuisines: Sequence[str],
) -> list[str]:
    """Check a planner's output cannot have weakened the request. Returns the corrections.

    This function is the reason an LLM is allowed to plan at all.

    A planner is a model, and a model asked to "normalise the request" can drop a field. The
    dangerous version of that is a lost *allergy*, which would silently remove the constraint
    the entire safety design exists to serve, with nothing downstream able to tell the
    difference between "no allergy was declared" and "the planner forgot". Dietary needs
    therefore never pass through the model at all: they are copied from the request by code,
    and this function exists to catch anything else the plan got wrong before it reaches the
    database.

    `normalised_cuisines` is the requested cuisine list after alias mapping - in practice
    `deterministic_plan(...).cuisines`. It is a parameter rather than something recomputed
    here because the alias table lives in the neighborhood config, which this module does not
    load; passing it keeps one normalisation in the codebase instead of two that can drift.

    Returns human-readable corrections rather than raising, because a plan that is 90% right
    is worth repairing and tracing, not discarding.
    """
    corrections: list[str] = []

    requested = {n.lower() for n in request.neighborhoods}
    if requested and "anywhere" not in requested:
        extra = sorted({n.lower() for n in plan.neighborhoods} - requested)
        if extra:
            corrections.append(
                f"planner added neighborhood(s) the diner did not ask for: {extra}; dropped"
            )
        if not set(plan.neighborhoods) & requested:
            corrections.append(
                "planner dropped every requested neighborhood; restored from the request"
            )

    # Cuisine used to be unguarded, and this docstring used to say so in as many words: "the
    # dangerous version of that is not a lost cuisine tag". The first full eval run disproved
    # it. Asked for Mexican in the Mission, the planner returned `cuisines: []`; the spec took
    # the model's empty list, the search widened to every restaurant in the Mission, a
    # candidate with no stored hours entered the shortlist, and the run escalated to the live
    # web over a gap the diner's own filter would have excluded. A-01 and A-04 both failed
    # that way. The diner was never told their cuisine had been dropped.
    #
    # So cuisine is treated like neighborhood: a floor, not advice. The model may still
    # *propose* cuisines when the diner named none - reading "we want tacos" out of the free
    # text is real value and the only reason to call a model here at all - but it may not
    # remove one that was asked for.
    wanted = {c.lower() for c in normalised_cuisines}
    if wanted:
        missing = sorted(wanted - {c.lower() for c in plan.cuisines})
        if missing:
            corrections.append(
                f"planner dropped requested cuisine(s): {missing}; restored from the request"
            )
    return corrections
