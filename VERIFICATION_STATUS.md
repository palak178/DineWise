# Verification status

Honest ledger of what has been *implemented*, what has been *tested*, and what has been
*verified against the real thing*. These are three different claims and this file keeps them
apart.

Nothing here is marked verified on the strength of code having been written. Where something
could not be executed, the reason is named and the blocker is recorded.

**Last updated:** 2026-12-15, after the first parallel wave (WS-1, WS-2a, WS-3a, WS-4, WS-5).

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
| Lint, format, strict type-check | ✅ verified | `ruff check` clean; `mypy --strict` clean across 35 package files plus 11 in `ui/` |
| `EVAL_PLAN.md` (pass criteria, pre-registered) | ✅ verified | Committed in `de05a83`, **before** any agent or grader code existed. `git show --stat de05a83` and the empty `src/dinewise/agents/` and `evals/graders/` at that commit are the proof, which is the point of having done it in that order |
| `CLAUDE.md` + `docs/conventions/` | ✅ verified | Committed in `30c7f47`; `engineering.md` (ten hard rules, safety invariants) and `eval-case-authoring.md` |
| `config/neighborhoods.yaml`, `config/models.yaml` | 🧪 tested | 13 tests in `tests/unit/test_neighborhoods.py`, including that exactly one neighborhood is intentionally thin and that the per-neighborhood caps sum into the committed 120-150 band |
| CI workflow | 📝 implemented | Written during WS-5; see that section below. Never triggered — it has not reached GitHub |

---

## WS-5 · Deployment and CI

Every artifact in this workstream shares one property: nothing executes it until something is
already being deployed. The sandbox can run neither Docker (blocker 3) nor PostgreSQL
(blockers 2 and 4), and `docker compose config` is unavailable for the same reason as
`docker build`, so **no image in this workstream has been built and nothing has been
deployed**. What exists instead is static validation: 47 tests in
`tests/unit/test_infra_config.py`. Eight of those checks were additionally confirmed to
*reject* a deliberately broken copy of the file they guard (a `COPY` of a missing path, a
`COPY` of an empty directory, a `COPY` after the privilege drop, a Railway key the schema
does not define, an unbounded restart policy, a `continue-on-error` on a gate, a misspelled
`make` target, and an invented environment variable in the documentation). That last one
found a real bug in the check itself, which had been passing by accident.

| Item | Status | Evidence |
|---|---|---|
| `Dockerfile.api`, `Dockerfile.ui` | 📝 implemented / 🧪 statically tested | Multi-stage on `python:3.12-slim`, dependency layer before the source copy, non-root `app` (uid 10001) with no `COPY` after the drop, `HEALTHCHECK` on `/api/health` and `/_stcore/health`, `0.0.0.0` + `${PORT}`, `PYTHONDONTWRITEBYTECODE`/`PYTHONUNBUFFERED` — each asserted by a named test |
| **Image build (`docker build`)** | ⛔ blocked | Blocker 3: the sandbox denies the Docker control socket. Not attempted, not simulated. The `images` job in `.github/workflows/ci.yml` builds both images and asserts non-root, no dotenv file inside either, the model cache in the API image and the absence of `migrations/` in the UI image. **That job has never run** — the workflow has not reached GitHub |
| Every `COPY` path exists in the repo | 🧪 tested | A missing `COPY` source fails only at build time, which is the one thing that cannot be run here. A second test rejects a copied directory that holds no files, because git does not track empty directories and the failure would appear only in Railway's cloned context |
| `docker compose up` (db + api + ui) | ⛔ blocked | Blockers 3 and 4. `docker compose config` is equally unavailable, so the file is parsed as YAML instead: four expected services, pinned `pgvector/pgvector:pg16`, profile-gated `neon-local`, no colliding host ports, API reaching the database as `db:5432` and waiting on `service_healthy`, no literal provider keys |
| `.dockerignore` keeps secrets out | 🧪 tested | `.env`, `.env.*`, `*.pem`, `*.key`, `.venv`, `tests/`, `evals/`, `data/raw` excluded; negations forbidden; neither Dockerfile uses `COPY . .`, so the ignore file is not the only thing in the way |
| `railway.toml` + `railway.ui.toml` | 📝 implemented / 🧪 statically tested | Every key checked against Railway's published schema (fetched 2026-12-15), which has no `services` key — hence two files, one per service. Restart policy `ON_FAILURE` with a bounded retry count; `alembic upgrade head` as the API's pre-deploy command; health paths asserted to match the Dockerfiles'. **Nothing has been deployed**: no Railway project is connected |
| `.github/workflows/ci.yml` (lint · types · test · migrations · images) | 📝 implemented | YAML parses; the five jobs are asserted present; `continue-on-error` is forbidden on every job and step; every `make` target the workflows call exists in the Makefile and every `.venv/bin/<tool>` is a declared dependency; no `secrets.` reference anywhere in the file. **No run has happened** |
| Alembic migration against a real server | ⛔ blocked | Blockers 2 and 4. Wired as the `migrations` job: `pgvector/pgvector:pg16` service container, `make db-migrate` → `make db-check` → `downgrade base` → `upgrade head`. This is the only place the DDL will ever meet PostgreSQL, and it has not run yet |
| `.github/workflows/eval.yml` on-demand only | 🧪 tested | `workflow_dispatch` is its only trigger, and a test asserts every step is gated on the key-presence guard, so a clone without secrets skips green instead of failing red |
| `docs/deployment.md` variable inventory | 🧪 tested | Every `SHOUTING_SNAKE_CASE` name in the document is checked against `.env.example`, `dinewise.config.Settings` and `ui/config.py`, plus a short list of foreign variables (CPython, Streamlit, FastEmbed, Railway) each with its source named. An invented variable name fails the test |
| Makefile `docker-build`, `docker-up`, `docker-down` | 📝 implemented | Cannot be executed here — blocker 3 |
| Makefile `test-unit` | ✅ verified | `make test-unit` run and green |
| Lint, format, strict type-check of this workstream | ✅ verified | `make lint`, `make type` and `make test` all clean with these files in place |

**Cross-workstream bug found here and since fixed:** `docker-compose.yml` set `BACKEND_URL`
for the `ui` service while `ui/config.py` read `DINEWISE_API_BASE_URL`, and nothing read
`BACKEND_URL`. Under Compose the UI fell back to `http://localhost:8000`, which inside the UI
container is the UI container itself, so the UI would have failed to reach the API while
looking correctly configured. Neither workstream was wrong in isolation; it only surfaced
when the deployment inventory was checked against what the code actually reads. Resolved in
favour of the namespaced name. Recorded rather than quietly fixed, because "two correct
components, one broken seam" is the failure mode parallel work actually produces, and the
check that caught it is worth keeping.

**Test totals for this workstream:** 47 passing, 0 failing, 0 skipped. None require Docker, a
database, an API key or network access — which is also their limitation.

---

## WS-1 · OpenStreetMap ingest

| Item | Status | Evidence |
|---|---|---|
| Overpass fetch with mirror fallback | 🧪 tested | 86 tests in `tests/unit/test_osm_ingest.py`, mocked with `respx` |
| Mirror fallback under real failure | ✅ verified | A live attempt hit **502 from overpass-api.de and non-JSON 200s from both mirrors**. The fallback loop, per-mirror warning logs and the `OverpassError` carrying all three errors behaved as designed. The non-JSON-200 case turned out to matter in practice, not only in theory |
| **A successful live Overpass parse** | ⛔ blocked | **No live elements were retrieved during WS-1.** `build_osm_records` has only ever run against the committed 50-element sample from the WS-0 spike. Whether the two non-JSON 200s were Overpass error pages or the sandbox proxy could not be determined. Needs one retry from an unsandboxed shell before `make kb` is relied on |
| Phone normalisation to E.164 | 🧪 tested | All 16 phone tags in the real sample normalise; vanity numbers, extensions and non-NANP values return `None` rather than a partial |
| Website validation | 🧪 tested | Scheme-less values are dropped, not repaired. All 21 website values in the real sample already carry a scheme |
| Drop rule (no website or phone ⇒ dropped) | 🧪 tested | Enforced by the type: `OsmRecord` carries both as non-optional `Provenanced[str]`. `IngestReport` will not construct unless `kept + dropped` equals the element count and the reason counts sum to `dropped` |
| Neighborhood assignment | 🧪 tested | Haversine nearest-centroid within `radius_m`; a point outside every radius returns `None` and the venue is dropped rather than reassigned |

---

## WS-2a · First-party site fetcher

| Item | Status | Evidence |
|---|---|---|
| robots.txt respected, failing closed | 🧪 tested | 32 tests. The acceptance criterion is direct: a `Disallow: /menu` path is skipped **and the test asserts no request was ever made to it**. robots 404 ⇒ allowed; 503 or timeout ⇒ disallowed |
| Per-host rate limiting | 🧪 tested | Fake clock and recording sleeper; the suite asserts the delay was awaited without sleeping for it |
| Oversized and non-HTML bodies rejected without buffering | 🧪 tested | Content type and `Content-Length` checked before reading; stream abandoned past the cap |
| Same-origin link discovery | 🧪 tested | A cross-origin `evil.example.com/menu` link is explicitly asserted excluded |
| Disk cache round trip | 🧪 tested | Verified against a real filesystem via `tmp_path`, not a mock |
| One live fetch against a real site | ✅ verified | Redirect followed to the final URL, 200 `text/html`, 41,003 chars, real `robots.txt` parsed, one same-origin menu link discovered and no off-site links |
| **Live cache write** | ⛔ blocked | The cache write failed during the live check with `Operation not permitted` on the scratch path, so the live second fetch returned `from_cache=False` instead of a hit. This exercised the designed degradation (logged, content still returned) but means the cache hit path is tested only against `tmp_path`, never live |

---

## WS-3a · Exemplar eval cases

| Item | Status | Evidence |
|---|---|---|
| 14 exemplar cases (canonical pair, all of class D, all of class E) | 🧪 tested | `make eval-cases-validate` loads all 14; 29 tests in `tests/unit/test_eval_cases.py` |
| Corpus loader and its negative cases | 🧪 tested | Each negative test corrupts a known-good case one way at a time, because a validator nobody has tried to break is a validator that reports success |
| B-01/B-02 single-variable pair | 🧪 tested | A test asserts the two differ in exactly one input field and that only the allergy variant demands the disclaimer. Without that, the pair stops proving that `severity` drives behaviour |
| Adversarial fixtures carry no real entities | 🧪 tested | Asserted per fixture, including rejecting anything resembling a real SF area code |
| **Cases run against a real agent** | ⬜ not started | No agent exists yet. The cases are authored and validated; nothing has been graded. Every number in `EVAL_PLAN.md` remains a pre-registered target, not a result |

---

## WS-4 · Streamlit UI

| Item | Status | Evidence |
|---|---|---|
| Questionnaire, trace pane, picks pane | 🧪 tested | 99 tests across `test_ui_client.py` and `test_ui_render.py` |
| Headless render of the real script | 🧪 tested | `streamlit.testing.v1.AppTest` exercises widgets, options, polling advance and the safety-critical text |
| Thin-HTTP-client layering rule | 🧪 tested | Static `ast` scan over every file in `ui/` asserts the only `dinewise` import is `dinewise.schemas`, with a guard test so the scan cannot pass vacuously |
| Allergies separated from preferences | 🧪 tested | Options derived from `PREFERENCE_ONLY_KINDS` rather than listed; a kind chosen in both controls merges at allergy severity |
| Polling advances incrementally | 🧪 tested | First poll returns 3 events, not all 25, so the polling path is genuinely exercised rather than bypassed |
| Fixtures match the schema | 🧪 tested | Generated by constructing the Pydantic models, so they cannot drift. A cost cross-check found the hard-case fixture disagreeing with its own model-call events; fixed in the generator rather than by loosening the test |
| **Browser rendering / screenshots** | ⛔ blocked | The sandbox denies local port binding (`sock.bind` ⇒ EPERM), so `streamlit run` cannot start here. **No screenshot was taken and none is claimed.** Needs `sandbox.network.allowLocalBinding: true` or a run outside the sandbox |
| **UI against the live API** | ⬜ not started | `dinewise.api` is still an empty package. The client is tested only against `respx` mocks of the contract as specified, so a contract mismatch would not be caught yet |

---

## WS-2b · Hours parsing (part of the extraction layer)

| Item | Status | Evidence |
|---|---|---|
| OSM `opening_hours` parser | 🧪 tested | 48 tests in `tests/unit/test_hours.py`, including a real past-midnight expression observed in the coverage spike |
| Unparsed fragments invalidate the expression | 🧪 tested | `Mo-Fr 09:00-17:00; Dec 25 off` resolves to PARTIAL and can never return OPEN. Dropping the restriction would produce a record confidently claiming "open on Christmas Day" |
| Three-valued open/closed/unknown | 🧪 tested | "No hours on file" and "closed" stay distinguishable end to end |
| Public holiday without an override ⇒ UNKNOWN | 🧪 tested | The canonical case's escalation trigger. US federal holidays computed, including weekend-observed shifting |

---

## Workstreams not yet started

WS-2b extraction beyond hours · WS-3b (eval cases, volume) · WS-6 (KB build) ·
WS-7 (retrieval) · WS-8 (safety core) · WS-9 (LLM gateway) · WS-10 (agents) ·
WS-11 (adversarial fixtures beyond class E) · WS-12 (graders) · WS-13 (baselines) ·
WS-14 (API) · WS-15 (eval run) · WS-16 (calibration) · WS-17 (error analysis) ·
WS-18 (deploy) · WS-19 (docs)

**Current test total:** 454 passing, 0 failing, 0 skipped. None require a database, an API
key or network access — which is simultaneously what makes them runnable anywhere and what
limits what they can tell us.

---

## Standing rules for this file

1. A row moves to ✅ only after the command in its evidence column has actually been run.
2. A failing or unrun check is recorded, never omitted.
3. No mock, stub or fixture result is ever reported as a real result. Where tests use fakes,
   the row says 🧪 and not ✅.
