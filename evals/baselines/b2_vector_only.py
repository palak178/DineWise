"""B2: semantic kNN and nothing else. What do hybrid retrieval and hard filters actually buy?

The real planner composes the query and the real writer composes the prose; between them the
retrieval stack is replaced by one vector search over the whole table. No SQL hard filter, no
BM25 half, no reciprocal rank fusion, no rerank — and, because the verifier's independent
recomputation of the hard rules *is* deterministic constraint filtering, no verifier either.

**It is supposed to return restaurants that break hard constraints.** A party of eight sent to
a place that seats four, a `$$$$` restaurant against a `$`–`$$` budget, a restaurant in the
wrong neighborhood entirely: cosine similarity has no opinion about any of these, and
measuring how often that happens is the entire purpose of this baseline. Nothing here filters
the kNN result, and `tests/unit/test_eval_baselines.py` proves a violating candidate can reach
the picks — because a baseline whose failure mode has been quietly patched out measures
nothing, and the number it would report (zero violations) would be a false clean bill of
health for the retrieval design it exists to justify.

**Why the planner still runs.** The vector query text is built by
`semantic.compose_semantic_profile` from the plan's style tags, occasion and free text, so a
B2 that skipped the planner would be searching with a *different query* as well as a different
index — two changes, one number, nothing attributable. The planner is the production node, it
makes its production model call, and its output feeds the same composition function the real
retriever uses.

**Why the writer still runs.** Same argument from the other end. `write_node` carries the
voice, the citation validation, the allergy disclaimer and the deterministic template
fallback. Letting B2 compose its own prose would mean a prose difference showing up in the
judge's groundedness score and being attributed to retrieval.

So the ablation is exactly: hybrid retrieval → vector-only, and verification → none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dinewise.agents.planner import plan_node
from dinewise.agents.writer import write_node
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.retrieval.search import load_rows
from dinewise.retrieval.semantic import build_semantic_query, compose_semantic_profile, embed_query
from evals.baselines import runner
from evals.baselines.protocol import RetrievalMode, SystemCapabilities, SystemRun
from evals.baselines.unverified import unverified_bundle

if TYPE_CHECKING:
    import datetime as dt

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import PlanState, RunDeps
    from dinewise.db.models import RestaurantRow
    from dinewise.schemas import PlanRequest

__all__ = ["B2VectorOnly"]

SYSTEM_ID = "b2"


class B2VectorOnly:
    """Semantic kNN only, with no filtering and no verification. See the module docstring."""

    system_id = SYSTEM_ID

    capabilities = SystemCapabilities(
        retrieval=RetrievalMode.VECTOR_ONLY,
        hard_constraint_filters=False,
        lexical_search=False,
        semantic_search=True,
        rank_fusion=False,
        rerank=False,
        web_research=False,
        entailment_verification=False,
        hard_rule_recomputation=False,
        evidence_ladder=False,
        web_citations=False,
        agent_graph=True,
    )

    UNVERIFIED_REASON = (
        "These places were found by semantic similarity alone. No constraint was checked in "
        "code and nothing was confirmed against the restaurant's own information, so nothing "
        "in this answer has been verified."
    )

    LIMITS = (
        (
            "no hard constraint was enforced and no verification step ran",
            "Party size, budget, neighborhood and opening hours were not checked at all. A "
            "place listed here may be too small, too expensive, in the wrong neighborhood or "
            "closed at the time you asked for.",
        ),
        (
            "no citation is available for any fact in this answer",
            "There is nothing to cite: no page was fetched during this run and no first-party "
            "statement was resolved, so every fact here rests on the stored snapshot alone.",
        ),
    )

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
        state = runner.start(request, deps, system_id=self.system_id)
        state = runner.declare_limits(state, deps, stage=self.system_id, limits=list(self.LIMITS))

        state = await plan_node(state, deps)
        state, rows = await self._knn(state, deps)
        state = state.advance(bundle=unverified_bundle(rows, state, reason=self.UNVERIFIED_REASON))
        state = await write_node(state, deps)
        return runner.finish(self.system_id, state, deps)

    async def _knn(self, state: PlanState, deps: RunDeps) -> tuple[PlanState, list[RestaurantRow]]:
        """One cosine-distance query over the whole table, in distance order.

        `restrict_to=None` is the load-bearing argument: it is what makes this vector-*only*
        rather than vector-over-the-filtered-set. `build_semantic_query` already excludes rows
        with no embedding, which is not a filter on the request — a row with no vector has no
        opinion about this query and cannot be ranked by it at all.
        """
        recorder = deps.recorder
        spec = state.search_spec
        if spec is None:  # pragma: no cover - plan_node always sets it
            raise RuntimeError("B2 reached retrieval without a search spec; planner did not run")

        with recorder.step("vector_search", node=self.system_id):
            profile = compose_semantic_profile(
                cuisines=spec.cuisines,
                style_tags=spec.style_tags,
                neighborhoods=spec.neighborhoods,
                occasion=spec.occasion,
                free_text=spec.free_text,
            )
            if not profile:
                # Nothing to embed. The real retriever would still have the SQL filter to fall
                # back on; a vector-only system has nothing at all, and that is a true result
                # for this configuration rather than a bug to paper over.
                recorder.decision(
                    "vector-only retrieval",
                    "no candidates",
                    "the request produced an empty semantic profile, and a vector-only system "
                    "has no lexical or filter path to fall back on",
                    node=self.system_id,
                )
                return state, []

            ranked = (
                await deps.session.execute(
                    build_semantic_query(embed_query(profile), limit=spec.limit, restrict_to=None)
                )
            ).all()
            ids = [str(rid) for rid, _distance in ranked]

            recorder.tool_call(
                "vector_search",
                args={"profile": profile, "limit": spec.limit, "restrict_to": None},
                result_count=len(ids),
                result_preview=", ".join(ids[:10]),
                result_digest="|".join(ids),
                node=self.system_id,
            )
            recorder.decision(
                "vector-only retrieval",
                f"{len(ids)} candidate(s) by cosine distance",
                "ranked by embedding similarity alone: no neighborhood, price-band or "
                "party-size filter was applied, and the lexical half, the fusion step and the "
                "rerank were all skipped",
                inputs={"semantic_profile": profile},
                node=self.system_id,
            )

        rows_by_id = await load_rows(deps.session, ids)
        # kNN order, not database order. `load_rows` deliberately preserves nothing about
        # order, so the ranking has to be reimposed here or the "picks" would be whatever
        # order Postgres returned.
        rows = [rows_by_id[rid] for rid in ids if rid in rows_by_id]
        candidates = tuple(
            FusedCandidate(
                restaurant_id=row.id,
                semantic_rank=index + 1,
                fused_rank=index + 1,
                reasons=("semantic kNN only; no filter, no fusion, no rerank",),
            )
            for index, row in enumerate(rows)
        )
        return state.advance(candidates=candidates), rows
