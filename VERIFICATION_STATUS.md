# Verification status

Honest ledger of what has been *implemented*, what has been *tested*, and what has been
*verified against the real thing*. These are three different claims and this file keeps them
apart.

Nothing here is marked verified on the strength of code having been written. Where something
could not be executed, the reason is named and the blocker is recorded.

**Last updated:** 2026-12-15, during WS-0.

| Legend | Meaning |
|---|---|
| ✅ verified | Executed and observed working against the real dependency |
| 🧪 tested | Automated tests pass, but the real dependency was not exercised |
| 📝 implemented | Code written, not yet executed |
| ⛔ blocked | Cannot proceed; blocker named |
| ⬜ not started | |

---

## Environment blockers found so far

| # | Blocker | Impact | Resolution |
|---|---|---|---|
| 1 | **No LLM API key** | WS-9, WS-10, WS-13, WS-15, WS-16 cannot be executed. Code can be written and unit-tested with injected fakes, but no real model call has been made. | Palak is sourcing one. Any provider works — routing is provider-agnostic via LiteLLM. |
| 2 | **No reachable PostgreSQL** | Migrations, KB build and all retrieval remain unexecuted. | Needs either a Neon connection string or `docker compose up -d db` run outside the sandbox. |
| 3 | **Docker daemon unreachable from the sandbox** | Cannot start the local Compose database or build images here. Not a defect in the Compose file — the sandbox denies the Docker control socket. | Palak runs `docker compose up -d db`, or supplies Neon. |
| 4 | **PostgreSQL cannot run locally in the sandbox** | A local cluster was attempted as a Docker workaround; `initdb` fails at `shmget` because SysV shared memory is denied. Also, pgvector is not installed in the Homebrew PostgreSQL 16. | Same as above. Documented so the attempt is not repeated. |
| 5 | **No Tavily key** | Live web search unverified. The keyless DuckDuckGo fallback means search is degraded rather than unavailable. | Optional; free tier. |

None of these were worked around with fabricated data or mocked results presented as real.

---

## WS-0 · Foundations

| Item | Status | Evidence |
|---|---|---|
| Python 3.12 environment, dependencies pinned | ✅ verified | `uv pip install -e ".[dev]"` succeeded; 3.12.13 |
| **OSM coverage spike** | ✅ verified | Live Overpass query returned 3,232 SF venues. `docs/osm_coverage_spike.md` |
| Frozen Pydantic schemas (provenance, dietary, hours, restaurant, api, trace, evalcase) | 🧪 tested | 41 invariant tests in `tests/unit/test_schemas.py` |
| Allergy-safety invariants unrepresentable | 🧪 tested | `verified` without a quoted snippet + URL fails to construct; halal rejected as an allergy |
| Mandatory website + phone enforced at type level | 🧪 tested | Placeholder values (`N/A`, `-`, blank) rejected |
| SQLAlchemy models + Alembic initial migration | 📝 implemented / 🧪 DDL-tested | 31 tests compile the DDL against the PostgreSQL dialect and assert HNSW cosine ops, the weighted generated `tsvector`, and the safety CHECK constraints. **PostgreSQL has not accepted this DDL yet** — blocker 2 |
| Environment-based config (local Docker ↔ Neon) | 🧪 tested | 25 tests covering URL normalisation, PgBouncer detection, TLS, credential masking |
| `docker-compose.yml` with pgvector + healthcheck | 📝 implemented | Not started — blocker 3 |
| Lint, format, strict type-check | ✅ verified | `ruff check` clean; `mypy --strict` clean across 23 files |
| `EVAL_PLAN.md` (pass criteria, pre-registered) | ⬜ not started | Must be committed before any agent code |
| `CLAUDE.md` + `docs/conventions/` | ⬜ not started | Gates all parallel work |
| CI workflow | ⬜ not started | |

**Test totals:** 100 passing, 0 failing, 0 skipped. None require a database, an API key or
network access.

---

## Workstreams not yet started

WS-1 (OSM ingest) · WS-2a/2b (fetch + extract) · WS-3a/3b (eval cases) · WS-4 (UI) ·
WS-5 (infra) · WS-6 (KB build) · WS-7 (retrieval) · WS-8 (safety core) · WS-9 (LLM gateway) ·
WS-10 (agents) · WS-11 (fixtures) · WS-12 (graders) · WS-13 (baselines) · WS-14 (API) ·
WS-15 (eval run) · WS-16 (calibration) · WS-17 (error analysis) · WS-18 (deploy) · WS-19 (docs)

---

## Standing rules for this file

1. A row moves to ✅ only after the command in its evidence column has actually been run.
2. A failing or unrun check is recorded, never omitted.
3. No mock, stub or fixture result is ever reported as a real result. Where tests use fakes,
   the row says 🧪 and not ✅.
