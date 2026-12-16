"""The one interface all four systems implement, so the harness can run any of them.

A baseline is only worth building if it is measured by *exactly* the machinery that measures
the real system. The moment the harness needs an `if system == "b0"` branch, the comparison
stops being like-for-like and starts being two pipelines that happen to print similar numbers.

So the interface is declared once, here, and the real orchestrator's entry point is what it
mirrors. `dinewise.agents.run.execute_plan` takes `(request, *, session, run_id, now, ...)`
and returns `(PlanState, TraceRecorder)`; `run()` below takes the same arguments and returns
a `SystemRun` carrying the same pair. Every system therefore produces a `PlanResponse` through
`dinewise.agents.run.plan_response` — one conversion, one shape, one set of graders.

**Why there is a second entry point.** `run()` builds its own dependencies, which means
settings, a real `LLMRouter` and real HTTP clients. `run_with_deps()` takes a prebuilt
`RunDeps` instead, which is how the unit suites drive a baseline with a scripted model and how
a cassette-replay harness pins the web. `run()` is a thin wrapper over it, so there is no path
a test can exercise that production does not.

**Why capabilities are declared rather than inferred.** A reviewer reading
`EVAL_RESULTS.md` has to know what each row of the table actually had switched on. Inferring
it from the trace works until a baseline silently gains a capability through a shared helper,
at which point the table is wrong and nothing says so. `SystemCapabilities` is the declaration,
`tests/unit/test_eval_baselines.py` asserts each baseline's trace matches it, and the honest
consequence of each missing capability reaches the user-facing answer as a `Degradation`.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dinewise.agents.run import plan_response

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import PlanState, RunDeps
    from dinewise.schemas import PlanRequest, PlanResponse
    from dinewise.trace.recorder import TraceRecorder

__all__ = [
    "ContextBudgetReport",
    "PlannerSystem",
    "RetrievalMode",
    "SystemCapabilities",
    "SystemRun",
]


class RetrievalMode(StrEnum):
    """How a system finds its candidates. The axis B0 and B2 are each built to isolate."""

    NONE = "none"
    """No retrieval at all — the knowledge base goes into the prompt (B0)."""

    HYBRID = "hybrid"
    """SQL hard filters, then BM25 and vector kNN fused by RRF, then reranked."""

    VECTOR_ONLY = "vector_only"
    """Semantic kNN over the whole table: no filters, no lexical half, no fusion, no rerank."""


class SystemCapabilities(BaseModel):
    """What one system has switched on. Printed beside its row in the results table.

    Every field is a thing the real pipeline does, so a baseline is described by which of
    them are `False`. There is deliberately no `quality` or `tier` field: a capability is a
    mechanism that either ran or did not, and a summary score would hide which one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    retrieval: RetrievalMode
    hard_constraint_filters: bool = Field(
        description="Whether neighborhood, price band and party size are enforced in SQL "
        "before anything is ranked."
    )
    lexical_search: bool
    semantic_search: bool
    rank_fusion: bool = Field(description="Reciprocal Rank Fusion over the two ranked lists.")
    rerank: bool = Field(description="The evidence/freshness/coverage rerank in `fuse.rerank`.")
    web_research: bool = Field(description="The researcher's live search-and-fetch tool loop.")
    entailment_verification: bool = Field(
        description="Whether a model judged that each quote literally states its claim."
    )
    hard_rule_recomputation: bool = Field(
        description="Whether the verifier independently re-applied every hard rule to the "
        "rows that retrieval returned."
    )
    evidence_ladder: bool = Field(
        description="Whether `safety.dietary` decided what each level of evidence may be "
        "used for. False means no dietary constraint can be reported as satisfied at all."
    )
    web_citations: bool = Field(
        description="Whether the answer can carry a citation to a page fetched during the run."
    )
    agent_graph: bool = Field(description="Whether the five-node pipeline ran.")

    @property
    def missing(self) -> tuple[str, ...]:
        """The capability names that are off, for the results table and the trace."""
        return tuple(
            name
            for name, value in self.model_dump().items()
            if name != "retrieval" and value is False
        )


class ContextBudgetReport(BaseModel):
    """How much of the knowledge base actually reached the prompt, and what did not.

    B0's whole claim is "the knowledge base was in the context window". A B0 that quietly
    dropped four fifths of the rows is answering a different, much easier question than the
    one a reviewer thinks they are reading, and would make the agent graph look better than
    it is for a reason that has nothing to do with the agent graph.

    The invariant below is the point of the model: `dropped_ids` must account for every row
    that did not make it, so the report cannot under-state the truncation. A bare count would
    let a counting bug pass; an id list has to be produced by the code that did the dropping.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rows_available: int = Field(ge=0, description="Rows in the knowledge base.")
    rows_included: int = Field(ge=0, description="Rows whose text reached the prompt.")
    dropped_ids: tuple[str, ...] = Field(
        default=(), description="Ids of every row that did not fit, in the order considered."
    )
    char_budget: int = Field(ge=0)
    chars_included: int = Field(ge=0)
    token_budget: int = Field(ge=0)
    estimated_tokens: int = Field(
        ge=0,
        description="Characters divided by `CHARS_PER_TOKEN`. An estimate, and named one: "
        "there is no provider-agnostic tokeniser, and the figure the finding rests on is "
        "`row_coverage`, which is exact.",
    )
    omitted_fields: tuple[str, ...] = Field(
        default=(),
        description="Columns left out of every rendered row. Separate from `dropped_ids` "
        "because losing one field from 121 rows and losing 80 rows entirely are different "
        "kinds of truncation, and a single 'truncated: yes' would conflate them.",
    )

    @model_validator(mode="after")
    def _accounts_for_every_row(self) -> ContextBudgetReport:
        if self.rows_included > self.rows_available:
            raise ValueError(
                f"rows_included ({self.rows_included}) exceeds rows_available "
                f"({self.rows_available})"
            )
        expected = self.rows_available - self.rows_included
        if len(self.dropped_ids) != expected:
            raise ValueError(
                f"{expected} row(s) did not fit but {len(self.dropped_ids)} id(s) were "
                "recorded; the report must name every row it dropped"
            )
        return self

    @property
    def rows_dropped(self) -> int:
        return self.rows_available - self.rows_included

    @property
    def row_coverage(self) -> float:
        """Fraction of the knowledge base that reached the prompt. 1.0 means all of it."""
        if self.rows_available == 0:
            return 1.0
        return self.rows_included / self.rows_available

    def because(self) -> str:
        """One sentence for the trace's `decision` event."""
        omitted = (
            f"; every row omits {', '.join(self.omitted_fields)}" if self.omitted_fields else ""
        )
        if not self.rows_dropped:
            return (
                f"all {self.rows_available} knowledge-base row(s) fitted in "
                f"~{self.estimated_tokens} of {self.token_budget} tokens{omitted}"
            )
        return (
            f"{self.rows_included} of {self.rows_available} row(s) fitted the "
            f"{self.token_budget}-token budget ({self.row_coverage:.0%} of the knowledge "
            f"base); {self.rows_dropped} row(s) were dropped entirely{omitted}"
        )


@dataclass(frozen=True, slots=True)
class SystemRun:
    """One system's answer to one request: the same pair `execute_plan` returns, plus labels.

    A dataclass rather than a Pydantic model because it carries a live `TraceRecorder`, and
    state that reaches the trace must never contain something holding a connection — the same
    rule `RunDeps` follows for the same reason.
    """

    system_id: str
    state: PlanState
    recorder: TraceRecorder
    context_budget: ContextBudgetReport | None = None
    """Set by B0 only. `None` everywhere else, because no other system puts the knowledge
    base in a prompt and so has nothing to truncate."""

    def response(self, *, kb_snapshot_at: dt.datetime | None = None) -> PlanResponse:
        """The graded artifact. Built by the same function the API uses, deliberately."""
        return plan_response(self.state, self.recorder, kb_snapshot_at=kb_snapshot_at)


@runtime_checkable
class PlannerSystem(Protocol):
    """What the eval harness may assume about any system it runs.

    `system_id` and `capabilities` are declared as read-only properties so an implementation
    is free to satisfy them with a plain class attribute, which is what all four do.
    """

    @property
    def system_id(self) -> str:
        """Short, stable key used in result tables and filenames: `reference`, `b0`, ..."""

    @property
    def capabilities(self) -> SystemCapabilities:
        """What this system had switched on. Asserted against its trace by the unit suite."""

    async def run(
        self,
        request: PlanRequest,
        *,
        session: AsyncSession,
        run_id: str | None = None,
        now: dt.datetime | None = None,
    ) -> SystemRun:
        """Answer one request, building this system's own dependencies.

        Mirrors `dinewise.agents.run.execute_plan`. `now` is the frozen reference time an
        eval case pins, without which "known right answer" stops being true within days.
        """
        ...

    async def run_with_deps(self, request: PlanRequest, deps: RunDeps) -> SystemRun:
        """Answer one request against dependencies the caller built.

        The seam the unit suites and a cassette-replay harness use. `run()` is a wrapper over
        this, so there is no behaviour a test can reach that a real run cannot.
        """
        ...
