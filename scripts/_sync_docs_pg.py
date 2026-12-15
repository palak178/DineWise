"""One-off: propagate the SQLite -> Neon/pgvector decision through the plan documents.

Kept in the repo rather than run ad hoc so the rewrite is reviewable and repeatable.
"""

from __future__ import annotations

import pathlib

# The approved-plan copy under ~/.claude/plans is read-only outside plan mode; the
# repo-local documents are the submission artifacts and the ones kept in sync.
FILES = [
    "plan.md",
    "BLUEPRINT.md",
]

REPLACEMENTS: list[tuple[str, str]] = [
    # --- Stack table row -------------------------------------------------------
    (
        "| KB store | **SQLite + FTS5 + sqlite-vec**, single file committed | ~200–400 rows: "
        "vector search is trivial. A committed `.db` makes the whole thing reproducible and "
        "reviewable with zero infra, and keeps evals offline | Postgres+pgvector (right at "
        "scale, needless here), Chroma/LanceDB (extra dep, weaker structured filtering), "
        "Pinecone (network dep in evals) | No concurrent writes, no HA. Refresh writes a new "
        "file and atomically swaps |",
        "| KB store | **Neon PostgreSQL + pgvector + Postgres FTS**; local dev runs the same "
        "engine via `pgvector/pgvector:pg16` in Compose | Production-realistic: HNSW vector "
        "index, weighted `tsvector` FTS, real CHECK constraints, Alembic migrations, and "
        'concurrent writes for the refresh job. Turns "what breaks at 10,000 restaurants?" '
        "from a plan into a property the system already has | SQLite + sqlite-vec (zero-infra "
        "and trivially reproducible, but no production story and no concurrent writes), "
        "Chroma/LanceDB (extra dep, weaker structured filtering), Pinecone (network dep in "
        "evals) | **Costs offline reproducibility**, which was SQLite's real advantage. "
        "Mitigated by committing `data/kb_seed.sql`: `make db-up && make db-seed && make eval` "
        "reproduces every number with no cloud account. Tracked as an acceptance criterion |",
    ),
    # --- Dependency lists ---------------------------------------------------------
    (
        "**Other dependencies:** Pydantic v2 (every boundary) · FastAPI (API + SSE) · SQLite +\n"
        "FTS5 + sqlite-vec + fastembed (retrieval) · pytest (deterministic graders) · Streamlit (UI).",
        "**Other dependencies:** Pydantic v2 (every boundary) · FastAPI (API) · SQLAlchemy 2 "
        "+ asyncpg + Alembic + pgvector (persistence) · fastembed (local embeddings) · pytest "
        "(deterministic graders) · Streamlit (UI).",
    ),
    (
        "   uvicorn, pydantic v2, **langgraph, langgraph-checkpoint-sqlite**, litellm, httpx,\n"
        "   sqlite-vec, fastembed, streamlit, pytest, tenacity.",
        "   uvicorn, pydantic v2, pydantic-settings, **langgraph**, litellm, httpx,\n"
        "   **sqlalchemy[asyncio], asyncpg, pgvector, alembic**, fastembed, beautifulsoup4,\n"
        "   streamlit, pytest, respx, tenacity.",
    ),
    # --- Architecture diagram -------------------------------------------------------
    (
        "│ kb.sqlite3              │  │ LiteLLM gateway              │\n"
        "│  relational + FTS5      │  │  config/models.yaml routing  │\n"
        "│  + sqlite-vec           │  │  fallback ladder · breaker   │",
        "│ Neon PG + pgvector      │  │ LiteLLM gateway              │\n"
        "│  tables · tsvector GIN  │  │  config/models.yaml routing  │\n"
        "│  · HNSW embeddings      │  │  fallback ladder · breaker   │",
    ),
    # --- Ingest pipeline line ----------------------------------------------------------
    (
        "live-enrich (redistributable=False) → validate → kb.sqlite3 (+FTS5 +vectors) → stats",
        "live-enrich (never persisted) → validate → PostgreSQL (tsvector + pgvector) → stats",
    ),
    # --- Repo layout -------------------------------------------------------------------
    (
        "data/           kb.sqlite3 (committed) kb_sample.json",
        "data/           kb_seed.sql (committed) kb_sample.json",
    ),
    # --- KB build step --------------------------------------------------------------------
    (
        "- `build.py` → `data/kb.sqlite3`: relational tables + FTS5 index + sqlite-vec embeddings\n"
        "  (`bge-small-en-v1.5` via fastembed — local, free, keeps evals offline).",
        "- `build.py` → PostgreSQL: upserts rows, maintains the generated `tsvector` column, "
        "and writes `vector(384)` embeddings from `bge-small-en-v1.5` via fastembed (local and "
        "free, so evals need no embedding API).\n"
        "- `make db-dump` → `data/kb_seed.sql`, the committed offline-reproduction path.",
    ),
    # --- Retrieval stage 2 ---------------------------------------------------------------
    (
        "2. `lexical.py` (FTS5/BM25 over name·cuisine·menu·tags) + `semantic.py` (sqlite-vec kNN",
        "2. `lexical.py` (Postgres FTS: `websearch_to_tsquery` + `ts_rank_cd` over the weighted\n"
        "   generated `search_document`) + `semantic.py` (pgvector HNSW cosine kNN",
    ),
    # --- WS acceptance criteria -------------------------------------------------------------
    (
        "`make kb` produces `kb.sqlite3` with **120–150** restaurants",
        "`make kb` populates PostgreSQL with **120–150** restaurants",
    ),
    (
        "| **WS-7** | Retrieval: filters, FTS5/BM25, vector kNN, RRF, rule rerank |",
        "| **WS-7** | Retrieval: SQL filters, Postgres FTS, pgvector HNSW kNN, RRF, rule rerank |",
    ),
    (
        "| OSM ingest · site crawler · normalize · provenance · `kb.sqlite3` · coverage report "
        "| Overpass and site fetches need no LLM |",
        "| OSM ingest · site crawler · normalize · provenance · coverage report | Overpass and "
        "site fetches need no LLM. **Requires a reachable PostgreSQL** (local Compose or Neon) |",
    ),
    (
        "| **Full retrieval stack** — SQL filters, FTS5/BM25, vector kNN, RRF, rule rerank | "
        "`fastembed` runs embeddings **locally** |",
        "| **Full retrieval stack** — SQL filters, Postgres FTS, pgvector kNN, RRF, rule rerank "
        "| `fastembed` runs embeddings **locally**; no LLM key needed |",
    ),
    # --- Blueprint retrieval box ---------------------------------------------------------------
    (
        "Stage 2  Parallel candidate gen     BM25 (FTS5) over name/cuisine/menu/tags\n"
        "                                    kNN (sqlite-vec) over a composed profile doc",
        "Stage 2  Parallel candidate gen     Postgres FTS: ts_rank_cd over weighted tsvector\n"
        "                                    pgvector HNSW cosine kNN over a profile doc",
    ),
    (
        "| **H3–8 · KB pipeline** | OSM ingest → normalize → site fetch/enrich → provenance → "
        "validate → SQLite + FTS + embeddings. Coverage report. Freeze snapshot v1 | 150–300 "
        "restaurants, 5–6 deep neighborhoods + 1 thin; 100% have website+phone or are dropped |",
        "| **H3–8 · KB pipeline** | OSM ingest → normalize → site fetch/enrich → provenance → "
        "validate → PostgreSQL + tsvector + pgvector. Coverage report. Freeze snapshot v1 | "
        "120–150 restaurants, 4 deep neighborhoods + 1 thin; 100% have website+phone or are "
        "dropped |",
    ),
    (
        "run the app; committed `.db` + cassettes make every number reproducible.",
        "run the app; committed `data/kb_seed.sql` + cassettes make every number reproducible "
        "without a cloud account.",
    ),
]


def main() -> int:
    total = 0
    for name in FILES:
        path = pathlib.Path(name)
        if not path.exists():
            print(f"skip (missing): {name}")
            continue
        text = original = path.read_text()
        hits = 0
        for old, new in REPLACEMENTS:
            if old in text:
                text = text.replace(old, new)
                hits += 1
        if text != original:
            path.write_text(text)
        print(f"{name}: {hits} replacement(s) applied")
        total += hits

    leftovers = []
    for name in FILES:
        path = pathlib.Path(name)
        if not path.exists():
            continue
        for i, line in enumerate(path.read_text().splitlines(), 1):
            low = line.lower()
            if ("sqlite" in low or "fts5" in low) and "sqlite + sqlite-vec" not in low:
                leftovers.append(f"{name}:{i}: {line.strip()[:110]}")

    print(f"\ntotal replacements: {total}")
    if leftovers:
        print("\nremaining SQLite/FTS5 mentions to review by hand:")
        for line in leftovers:
            print(f"  {line}")
    else:
        print("no stale SQLite/FTS5 references remain")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
