"""The HTTP contract.

Frozen early and deliberately, because it is the seam that lets the UI, the eval cases and
the graders be built in parallel with the agents. Anything downstream codes against these
models, never against agent internals.

Two things the brief forces into this contract:

1. **The questionnaire is preset, not freeform.** `PlanRequest` is a closed set of fields,
   not a chat message. There is no `prompt: str` here and that is intentional.
2. **Allergies are a separate concept from preferences.** They arrive in the same
   `dietary_needs` list but carry `severity`, and the severity is what the safety code keys
   off. See `dinewise.schemas.dietary`.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dinewise.schemas.dietary import ConstraintStatus, DietaryNeed, DietKind, Severity
from dinewise.schemas.restaurant import PriceBand

ANYWHERE = "anywhere"
"""Sentinel neighborhood meaning 'all of San Francisco'. The brief's questionnaire asks for
'city or neighborhood'; since the product is SF-only, the city answer is this sentinel."""


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


class DiningStyle(StrEnum):
    """The 'style' preset question.

    A closed vocabulary rather than free text, because it has to be both a UI control and a
    retrieval signal. Open-ended style text would push this into the semantic query instead,
    which is handled separately by `style_notes`.
    """

    CASUAL = "casual"
    LIVELY = "lively"
    COSY = "cosy"
    ROMANTIC = "romantic"
    CELEBRATORY = "celebratory"
    QUIET_CONVERSATION = "quiet_conversation"
    FAMILY_FRIENDLY = "family_friendly"
    UPSCALE = "upscale"


class PlanRequest(BaseModel):
    """The answers to the preset questionnaire. The agent system's only input."""

    model_config = ConfigDict(extra="forbid")

    neighborhoods: tuple[str, ...] = Field(
        default=(ANYWHERE,),
        min_length=1,
        description="SF neighborhoods to consider, or the ANYWHERE sentinel.",
    )
    party_size: int = Field(ge=1, le=40, description="Number of diners.")
    cuisines: tuple[str, ...] = Field(
        default=(),
        description="Preferred cuisines. Empty means no preference, which is a real answer "
        "and must not be treated as 'all cuisines are equally wanted'.",
    )
    dietary_needs: tuple[DietaryNeed, ...] = Field(
        default=(),
        description="Per-diner needs across the group, each with a severity. An allergy "
        "here changes what the system is permitted to claim.",
    )
    budget_max: PriceBand = Field(
        default=PriceBand.UPSCALE, description="Highest acceptable price band."
    )
    budget_min: PriceBand = Field(
        default=PriceBand.BUDGET, description="Lowest acceptable price band."
    )
    styles: tuple[DiningStyle, ...] = Field(default=())
    style_notes: str | None = Field(
        default=None,
        max_length=300,
        description="Optional free text for the semantic part of the query, e.g. 'somewhere "
        "we can hear each other talk'. Never used to relax a hard constraint.",
    )
    when: dt.datetime = Field(
        description="Requested date and time, timezone-aware. Drives the open-at-datetime "
        "hard filter and holiday-hours escalation."
    )
    max_picks: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def _coherent(self) -> PlanRequest:
        if self.when.tzinfo is None:
            raise ValueError("`when` must be timezone-aware")
        if self.budget_min > self.budget_max:
            raise ValueError("budget_min cannot exceed budget_max")
        kinds = [n.kind for n in self.dietary_needs]
        if len(kinds) != len(set(kinds)):
            raise ValueError(
                "duplicate dietary kinds; a group's needs are merged per axis at the "
                "strictest severity before reaching the API"
            )
        return self

    @property
    def allergies(self) -> tuple[DietaryNeed, ...]:
        return tuple(n for n in self.dietary_needs if n.severity is Severity.ALLERGY)

    @property
    def preferences(self) -> tuple[DietaryNeed, ...]:
        return tuple(n for n in self.dietary_needs if n.severity is Severity.PREFERENCE)

    @property
    def is_citywide(self) -> bool:
        return ANYWHERE in self.neighborhoods


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    DEGRADED = "degraded"
    """Produced an answer, but with reduced capability (e.g. live web unavailable). The
    distinction from COMPLETE is surfaced to the user, not hidden."""


class Citation(BaseModel):
    """A resolvable support for one factual claim.

    `safety.citations` rejects any response whose claims do not map onto one of these, which
    is the structural reason a prompt injection cannot introduce a fact.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(description="Referenced from claim text as [c1], [c2], ...")
    url: str
    snippet: str = Field(max_length=600)
    source: str
    fetched_at: dt.datetime


class ConstraintCell(BaseModel):
    """One cell of the per-diner constraint matrix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: DietKind
    severity: Severity
    status: ConstraintStatus
    detail: str | None = Field(
        default=None,
        description="Human-readable explanation, e.g. 'menu page states dedicated "
        "gluten-free fryer'.",
    )
    citation_ids: tuple[str, ...] = ()
    question_to_ask: str | None = Field(
        default=None,
        description="Populated when status is CALL_TO_CONFIRM: the exact question to put to "
        "the restaurant. Handing over a phone number without the question is half an answer.",
    )


class Pick(BaseModel):
    """One recommended restaurant, with its evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rank: int = Field(ge=1)
    restaurant_id: str
    name: str
    neighborhood: str
    address: str | None = None
    website: str
    phone: str
    price_band: PriceBand | None = None
    cuisines: tuple[str, ...] = ()

    why: str = Field(description="Why this fits the group, in the product's voice.")
    citation_ids: tuple[str, ...] = Field(
        default=(), description="Citations supporting the factual claims in `why`."
    )
    constraints: tuple[ConstraintCell, ...] = Field(
        default=(), description="One cell per declared dietary need."
    )
    hours_note: str | None = Field(
        default=None,
        description="What we know about hours for the requested datetime, including when we "
        "could not confirm them.",
    )
    is_fallback: bool = Field(
        default=False,
        description="A backup option that misses a soft preference but satisfies all hard "
        "constraints.",
    )


class Degradation(BaseModel):
    """A capability that was unavailable during the run.

    Recorded and shown rather than swallowed: the brief asks what happens "when a model is
    slow, down or wrong", and the honest answer has to be visible to the user.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: str
    what_failed: str
    consequence: str = Field(description="What the user should understand about the answer.")
    occurred_at: dt.datetime


class UnverifiedItem(BaseModel):
    """Something we could not establish. Never empty when it should not be."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: str = Field(description="Restaurant name, or 'all picks'.")
    field: str = Field(description="e.g. 'holiday hours', 'peanut-free fryer'.")
    why: str = Field(description="Why it could not be verified.")
    suggested_action: str | None = None


class CostSummary(BaseModel):
    """Token and dollar cost, broken down by node. Operational honesty, cheap to produce."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_usd: float = 0.0
    total_tokens_in: int = 0
    total_tokens_out: int = 0
    by_node: dict[str, float] = Field(default_factory=dict)


class PlanResponse(BaseModel):
    """The final answer."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    trace_id: str
    status: RunStatus
    request: PlanRequest

    summary: str = Field(default="", description="One short paragraph in the product voice.")
    picks: tuple[Pick, ...] = ()
    citations: tuple[Citation, ...] = ()
    could_not_verify: tuple[UnverifiedItem, ...] = ()
    degradations: tuple[Degradation, ...] = ()
    disclaimer: str | None = Field(
        default=None,
        description="Attached by code, not by a model, whenever an allergy is declared.",
    )

    kb_snapshot_at: dt.datetime | None = None
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    cost: CostSummary = Field(default_factory=CostSummary)

    @property
    def citation_ids(self) -> frozenset[str]:
        return frozenset(c.id for c in self.citations)


class PlanAccepted(BaseModel):
    """202 response from POST /api/plan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    trace_id: str
    events_url: str
    result_url: str


class KBStats(BaseModel):
    """GET /api/kb/stats — the coverage honesty surface.

    Exposed as an endpoint rather than buried in a README because the brief asks how much
    ground the KB covers, and the truthful answer should be queryable rather than asserted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_at: dt.datetime
    snapshot_id: int | None = Field(
        default=None,
        description="The `kb_snapshots` row this measurement came from. None when the rows "
        "exist without a stamped snapshot - a seed load, or a build that failed before its "
        "final step. Carried because an eval result citing coverage has to be traceable to "
        "one version of the data, and `snapshot_at` alone does not identify a row.",
    )
    total_restaurants: int
    by_neighborhood: dict[str, int]
    coverage_tier: dict[str, str]
    field_fill_rates: dict[str, float]
    dietary_verified_counts: dict[str, int] = Field(
        description="Diet kind -> rows with a VERIFIED first-party statement. The only tier "
        "that may answer an allergy, and therefore the ceiling on how many allergy questions "
        "the knowledge base alone can answer."
    )
    dietary_counts_by_level: dict[str, int] = Field(
        default_factory=dict,
        description="Evidence level -> rows, across all diet axes. Exposed beside the "
        "verified counts because they answer different questions: 'zero verified' and 'zero "
        "verified but forty inferred' describe very different knowledge bases, and only the "
        "second suggests the crawl is working at all. A reader seeing only the first cannot "
        "tell a thin evidence layer from a broken one.",
    )


class HealthResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    kb_snapshot_at: dt.datetime | None
    kb_restaurant_count: int
    llm_configured: bool
    web_search_configured: bool
    version: str
