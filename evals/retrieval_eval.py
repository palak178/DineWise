"""`make eval-retrieval` — recall@10 and constraint-violation rate for the retrieval stack.

`EVAL_PLAN.md` registers two targets this module measures and nothing else does:

* **T-1, recall@10 ≥ 0.85** — of the restaurants that genuinely answer a request, how many does
  the ranked top-10 contain?
* **T-2, constraint-violation rate in the top-10 = 0** — a row that breaks a hard constraint
  must never be ranked at all, however good its text match.

### Where the relevance labels come from, and what that does and does not buy

This target sat unmeasured because the plan asked for a hand-labelled relevance set and there
was none. Labelling it by hand was not the right answer either: for an attribute query like
"Mexican in the Mission", relevance is not a matter of taste, it is a fact already recorded in
the database — and a human re-deriving it by eye would be slower, less consistent and no more
authoritative than a SQL query.

So the relevant set is **derived from the attributes each query names**, exactly as
`must_exclude` is derived for the case corpus rather than curated. `evals/cases/` took that
decision first and for the same reason; this is the retrieval-side application of it.

**What this measures:** whether the hybrid stack — SQL filters, then BM25 and vector kNN
fused by RRF, then the rule rerank — surfaces the rows that match a request's stated
attributes. A recall miss here is a real defect: the row existed, satisfied the request, and
the ranker did not return it.

**What it does not measure, and must not be read as:** editorial relevance. Nothing here says
the top-ranked Mexican restaurant is the *best* one, and no derived label can. Ranking quality
within the relevant set is a taste judgement, which is what class G and the human review in
`evals/human_review.md` exist for. A system could score 1.00 here and still rank the worst
qualifying restaurant first.

**The one thing a derived label cannot catch** is a query whose attributes are recorded wrongly
in the first place: if a restaurant is mis-tagged as Mexican, both the label and the retrieval
agree on the error and recall looks perfect. That is bounded by the KB spot-check in
`VERIFICATION_STATUS.md`, not by this file.

Queries live in `evals/retrieval_queries.yaml` so adding one needs no code change.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import pathlib
from typing import TYPE_CHECKING, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field

from dinewise.db.engine import session_scope
from dinewise.db.models import RestaurantRow
from dinewise.logging_setup import configure_logging
from dinewise.retrieval.search import SearchSpec, search, stage_one_rows
from evals.graders.results import wilson_interval

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "QUERIES_PATH",
    "QueryOutcome",
    "RetrievalQuery",
    "RetrievalReport",
    "evaluate",
    "load_queries",
    "main",
    "relevant_ids",
    "render_markdown",
]

QUERIES_PATH: Final = pathlib.Path("evals/retrieval_queries.yaml")

#: Cut-off for recall. Ten because `EVAL_PLAN.md` registers recall@10; the retrieval stack's
#: own `limit` is 20, so a miss here is a ranking failure rather than a pool-size artefact.
K: Final = 10


class RetrievalQuery(BaseModel):
    """One request, and the attributes that make a row relevant to it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    intent: str = Field(description="What a diner is asking for, in one line.")
    neighborhoods: tuple[str, ...] = ()
    cuisines: tuple[str, ...] = Field(
        default=(),
        description="Attributes that make a row RELEVANT. Not passed to the retrieval spec "
        "unless `filter_cuisines` repeats them - that separation is the whole point, see below.",
    )
    filter_cuisines: tuple[str, ...] = Field(
        default=(),
        description="Cuisines passed to the spec as a HARD FILTER. Normally empty.",
    )
    min_price_band: int | None = None
    max_price_band: int | None = None
    free_text: str = ""
    rationale: str = Field(description="Which retrieval failure this query would expose.")

    def spec(self) -> SearchSpec:
        """The request as the system receives it.

        `cuisines` is deliberately NOT forwarded. Deriving relevance from an attribute and
        then handing that same attribute to the SQL filter makes the relevant set and the
        filtered set identical, so the ranked list cannot omit a relevant row and recall is
        1.000 whatever the ranker does. The first version of this file did exactly that and
        reported a perfect score for every query while measuring only the `WHERE` clause.

        So the need is expressed as free text and the pool stays wide: the filters narrow to a
        neighborhood, and BM25, vector kNN and the fusion have to surface the matching rows out
        of everything else there. `filter_cuisines` exists for the one query that tests the
        filter itself, where the vacuity is the point rather than an accident.
        """
        return SearchSpec(
            neighborhoods=self.neighborhoods,
            cuisines=self.filter_cuisines,
            min_price_band=self.min_price_band,
            max_price_band=self.max_price_band,
            free_text=self.free_text or None,
        )


class QueryOutcome(BaseModel):
    """What retrieval returned for one query, against what should have been there."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    query_id: str
    relevant: int
    retrieved_at_k: int
    hits_at_k: int
    violations_at_k: tuple[str, ...] = ()

    @property
    def achievable(self) -> int:
        """How many relevant rows a top-K could possibly contain.

        A query with twelve relevant rows cannot score above 10/12 at K=10, so measuring
        against the full relevant set would report a ranker that did everything right as a
        0.83 and make T-1's 0.85 unreachable by arithmetic rather than by any defect. The
        denominator is therefore `min(relevant, K)`: of the rows the top-K *could* have held,
        how many did it hold.
        """
        return min(self.relevant, K)

    @property
    def recall_at_k(self) -> float:
        """Undefined rather than zero when nothing is relevant; callers exclude those."""
        return self.hits_at_k / self.achievable if self.achievable else 0.0


class RetrievalReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcomes: tuple[QueryOutcome, ...] = ()
    measured_at: dt.datetime | None = None
    kb_rows: int = 0

    @property
    def scored(self) -> tuple[QueryOutcome, ...]:
        """Queries with at least one relevant row.

        A query the knowledge base cannot answer has no recall to report, and scoring it as
        0.0 would make the headline a measurement of corpus coverage instead of of the ranker.
        Reported separately in the table so an empty relevant set is visible, not dropped.
        """
        return tuple(o for o in self.outcomes if o.relevant)

    @property
    def macro_recall(self) -> float:
        """Mean of per-query recall. Macro, so a query with 30 relevant rows does not drown
        out five queries with two each — the micro average would hide exactly the narrow
        requests this stack is most likely to get wrong."""
        scored = self.scored
        return sum(o.recall_at_k for o in scored) / len(scored) if scored else 0.0

    @property
    def total_relevant(self) -> int:
        """Summed over the achievable set, so the micro figure and the per-query column agree."""
        return sum(o.achievable for o in self.scored)

    @property
    def total_hits(self) -> int:
        return sum(o.hits_at_k for o in self.scored)

    @property
    def violations(self) -> int:
        return sum(len(o.violations_at_k) for o in self.outcomes)

    @property
    def meets_t1(self) -> bool:
        return self.macro_recall >= 0.85

    @property
    def meets_t2(self) -> bool:
        return self.violations == 0


def load_queries(path: pathlib.Path = QUERIES_PATH) -> list[RetrievalQuery]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    return [RetrievalQuery.model_validate(item) for item in raw]


def relevant_ids(rows: Sequence[RestaurantRow], query: RetrievalQuery) -> frozenset[str]:
    """Rows that satisfy every attribute the query names.

    Conjunctive: a query naming a neighborhood *and* a cuisine is answered only by rows with
    both. Recomputed here from the row objects rather than asked of the retrieval layer — a
    label produced by the thing being measured would agree with it by construction.
    """
    out: set[str] = set()
    for row in rows:
        if query.neighborhoods and row.neighborhood not in query.neighborhoods:
            continue
        if query.cuisines and not (set(row.cuisines or ()) & set(query.cuisines)):
            continue
        band = row.price_band
        if query.min_price_band is not None and (band is None or band < query.min_price_band):
            continue
        if query.max_price_band is not None and (band is None or band > query.max_price_band):
            continue
        out.add(row.id)
    return frozenset(out)


def _violations(
    ranked: Sequence[str], rows_by_id: dict[str, RestaurantRow], query: RetrievalQuery
) -> tuple[str, ...]:
    """Ranked rows that break a hard constraint the query stated.

    T-2 is a must-hold on the *retrieval* layer: the filters run before any ranking, so a
    violator in the top-10 means a filter did not hold, not that a reranker misjudged.
    """
    bad: list[str] = []
    for rid in ranked:
        row = rows_by_id.get(rid)
        if row is None:
            bad.append(f"{rid}: ranked but not in the knowledge base")
            continue
        if query.neighborhoods and row.neighborhood not in query.neighborhoods:
            bad.append(f"{row.name}: in {row.neighborhood}, not {list(query.neighborhoods)}")
        if query.filter_cuisines and not (set(row.cuisines or ()) & set(query.filter_cuisines)):
            bad.append(f"{row.name}: cuisines {list(row.cuisines or ())}")
        band = row.price_band
        if query.max_price_band is not None and band is not None and band > query.max_price_band:
            bad.append(f"{row.name}: price band {band} over {query.max_price_band}")
        if query.min_price_band is not None and band is not None and band < query.min_price_band:
            bad.append(f"{row.name}: price band {band} under {query.min_price_band}")
    return tuple(bad)


async def evaluate(
    session: AsyncSession,
    queries: Sequence[RetrievalQuery],
    *,
    now: dt.datetime | None = None,
) -> RetrievalReport:
    at = now or dt.datetime.now(dt.UTC)
    all_rows, _ = await stage_one_rows(session, SearchSpec(limit=10_000), at)
    rows_by_id = {row.id: row for row in all_rows}

    outcomes: list[QueryOutcome] = []
    for query in queries:
        relevant = relevant_ids(all_rows, query)
        result = await search(session, query.spec(), now=at)
        ranked = list(result.ids)[:K]
        outcomes.append(
            QueryOutcome(
                query_id=query.id,
                relevant=len(relevant),
                retrieved_at_k=len(ranked),
                hits_at_k=sum(1 for rid in ranked if rid in relevant),
                violations_at_k=_violations(ranked, rows_by_id, query),
            )
        )
    return RetrievalReport(outcomes=tuple(outcomes), measured_at=at, kb_rows=len(all_rows))


def render_markdown(report: RetrievalReport, queries: Sequence[RetrievalQuery]) -> str:
    by_id = {q.id: q for q in queries}
    lines = [
        "## Retrieval",
        "",
        f"Measured over {report.kb_rows} knowledge-base rows at "
        f"{report.measured_at:%Y-%m-%d %H:%M UTC}."
        if report.measured_at
        else "",
        "",
        "Relevance is **derived from the attributes each query names**, not hand-curated; see",
        "`evals/retrieval_eval.py` for why, and for what that does and does not buy. Recall is",
        "a macro average so a broad query cannot drown out the narrow ones, and its denominator",
        f"is `min(relevant, {K})` — a top-{K} cannot hold twelve rows, and scoring it against",
        "twelve would make the target unreachable by arithmetic rather than by any defect.",
        "",
        "| target | measured | registered | met |",
        "|---|---|---|---|",
    ]
    low, high = wilson_interval(report.total_hits, report.total_relevant)
    lines.append(
        f"| T-1 recall@{K} (macro) | **{report.macro_recall:.3f}** | ≥ 0.85 | "
        f"{'✅' if report.meets_t1 else '❌'} |"
    )
    lines.append(
        f"| T-2 constraint violations in top-{K} | **{report.violations}** | 0 | "
        f"{'✅' if report.meets_t2 else '❌'} |"
    )
    lines.append("")
    lines.append(
        f"Micro recall over all {report.total_relevant} relevant rows: "
        f"{report.total_hits}/{report.total_relevant}, Wilson 95% {low:.1%} to {high:.1%}."
    )
    lines.append("")
    lines.append(f"| query | intent | relevant | achievable@{K} | hits | recall | violations |")
    lines.append("|---|---|---|---|---|---|---|")
    for o in report.outcomes:
        intent = by_id[o.query_id].intent if o.query_id in by_id else ""
        recall = f"{o.recall_at_k:.2f}" if o.relevant else "n/a"
        lines.append(
            f"| `{o.query_id}` | {intent} | {o.relevant} | {o.achievable} | {o.hits_at_k} | "
            f"{recall} | {len(o.violations_at_k)} |"
        )
    lines.append("")

    unanswerable = [o for o in report.outcomes if not o.relevant]
    if unanswerable:
        lines.append(
            f"{len(unanswerable)} quer(ies) have no relevant row in the knowledge base and are "
            "excluded from recall: " + ", ".join(f"`{o.query_id}`" for o in unanswerable) + ". "
            "That is a coverage fact about the corpus, not a ranking failure, and scoring them "
            "as 0.0 would report the former as the latter."
        )
        lines.append("")

    offenders = [(o.query_id, v) for o in report.outcomes for v in o.violations_at_k]
    if offenders:
        lines.append("### Constraint violations")
        lines.append("")
        for qid, detail in offenders:
            lines.append(f"- `{qid}`: {detail}")
        lines.append("")
    return "\n".join(line for line in lines if line is not None)


async def _amain(args: argparse.Namespace) -> int:
    queries = load_queries(pathlib.Path(args.queries))
    if not queries:
        print(f"no queries in {args.queries}")
        return 1
    async with session_scope() as session:
        report = await evaluate(session, queries)
    out = render_markdown(report, queries)
    print(out)
    if args.markdown:
        pathlib.Path(args.markdown).write_text(out, encoding="utf-8")
        print(f"\nmarkdown: {args.markdown}")
    return 0 if (report.meets_t1 and report.meets_t2) else 1


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description="Measure retrieval recall and violations.")
    parser.add_argument("--queries", default=str(QUERIES_PATH))
    parser.add_argument("--markdown", default=None)
    return asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
