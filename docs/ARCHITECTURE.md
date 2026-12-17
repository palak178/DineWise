# Architecture

What the system is and how a request moves through it. **Why** it is shaped this way — the
decisions, the alternatives, and what was deliberately left out — is in
[`DESIGN.md`](DESIGN.md). What is actually verified versus merely written is in
[`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md).

---

## 1. The shape in one picture

```
┌─ Streamlit UI (thin HTTP client, no agent logic) ───────────────────────┐
│  preset questionnaire   │   live trace pane   │   picks + evidence pane │
└────── POST /api/plan ────── GET /api/plan/{id}/events?since=N ──────────┘
                                   │
┌─ FastAPI ─────────────────────────▼────────────────────────────────────┐
│  Pydantic validation · run registry · rate limit · structured logs      │
│  202 + run_id, work continues in the background                         │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
┌─ Agent runtime (LangGraph StateGraph over async node functions) ───────┐
│                                                                        │
│   planner ──▶ retriever ──▶ [researcher] ──▶ verifier ──▶ writer       │
│    (LLM)       (CODE)           (LLM)       (CODE+LLM)     (LLM)       │
│                   │                ▲                                   │
│                   └─ GapReport ────┘  escalate iff a gap survives      │
└──────────┬──────────────────────────┬─────────────────────────────────┘
           │                          │
┌──────────▼───────────────┐  ┌───────▼──────────────────────────────┐
│ PostgreSQL 16 + pgvector  │  │ LiteLLM gateway                      │
│  relational hard filters  │  │  config/models.yaml: step → tier →    │
│  + FTS tsvector (BM25)    │  │  model, fallback ladder, breaker,     │
│  + HNSW vector(384)       │  │  cross-provider last rung             │
│ Tavily → DuckDuckGo       │  └──────────────────────────────────────┘
│ web_fetch (allowlisted)   │
│ Google Places (live only) │
└───────────────────────────┘

Cross-cutting: trace/recorder.py — JSONL + trace_events, every step, tool call and model call
               safety/{dietary,citations,injection}.py — code-enforced gates
```

The agent graph topology below is **generated from the code** by
`dinewise.agents.orchestrator.graph_mermaid()`, so it cannot drift from what runs:

```mermaid
graph LR;
	__start__([__start__]):::first
	planner(planner)
	retriever(retriever)
	researcher(researcher)
	verifier(verifier)
	writer(writer)
	__end__([__end__]):::last
	__start__ --> planner;
	planner --> retriever;
	researcher --> verifier;
	retriever -.-> researcher;
	retriever -.-> verifier;
	verifier --> writer;
	writer --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

---

## 2. The five nodes

The brief names "a planner, a retriever, a checker and a caller". The mapping is
planner→`planner`, retriever→`retriever`, **caller→`researcher`** (it makes the live calls),
**checker→`verifier`**, plus `writer` as a justified fifth so composition and voice are
separated from verification.

| Node | Model | Responsibility | Fails to |
|---|---|---|---|
| `planner` | small | Questionnaire + KB coverage stats → `RetrievalPlan`: neighborhoods, query terms, semantic profile, suspected gaps | A deterministic plan derived from the form |
| `retriever` | **none — code** | Executes the plan: hard filters, BM25, vector kNN, RRF, rerank. Computes the `GapReport` | Nothing to fail: no model, no temperature |
| `researcher` | mid | *Skipped unless a gap survives.* Bounded tool loop: `web_search` → allowlisted `web_fetch` → structured `Claim[]`, never prose | A KB-only answer that says live verification was unavailable |
| `verifier` | **code first, then large** | Re-applies every hard rule with live claims merged, drops violators, resolves dietary evidence; *then* one narrow LLM job — does this quote support this value? | Shrink to `verified` KB facts only |
| `writer` | mid | Composes in the defined voice **from the validated bundle only** | Fallback model, then a deterministic template render |

Two of the five are deliberately not agents. The retriever is the load-bearing one: because it
has no temperature, "class C always escalates" and "class A never over-escalates" are
properties of a function, and so are testable rather than merely observed.

### The escalation decision

This is the hinge of the whole design, and it is neither "the model decides" nor "an `if`
statement".

```
code-computed GapReport        →  any gap            →  escalate, always
planner-proposed PlannerGap[]  →  kind the code checked and resolved  →  overruled, traced
                               →  kind nobody checked (incl. OTHER)   →  escalate
```

A positive code finding beats a suspicion about the same thing; a suspicion about something
nobody checked wins by default. `GapKind.OTHER` is never produced by `search`, so the planner
keeps a real veto for reasons the rules never anticipated — a street closure, a private room,
a dish tagged under another word. Every overrule is written to the trace as its own decision,
because telling a model it is wrong is exactly the kind of thing a reviewer should be able to
read rather than infer.

The earlier version of this was a plain union, which let the planner overrule a positive
finding and made `no_web_search` unpassable by a correct system. `DESIGN.md` §4 has the
full account.

---

## 3. Request flow

| # | Stage | In → out |
|---|---|---|
| 1 | **UI → API** | `PlanRequest` (neighborhoods, party size, cuisines, **preferences and allergies as separate fields**, budget, styles, datetime). Validated; `run_id`/`trace_id` minted; `runs` row written; `202` returned; the UI starts polling `/events?since=N` |
| 2 | **planner** | `PlanRequest` + per-neighborhood coverage counts + the controlled vocabularies → `RetrievalPlan`. Schema failure → deterministic plan, degradation traced |
| 3 | **retriever** | `RetrievalPlan` → `FusedCandidate[]` + `GapReport`, both computed |
| 4 | **researcher** | Only if a gap survived. Bounded turns, hard caps on searches, fetches and wall time. All fetched content wrapped untrusted → `Claim[]` with quote, URL, `fetched_at` |
| 5 | **verifier** | Candidates + claims → code re-applies hard rules, drops violators, resolves the evidence ladder; LLM judges entailment only. Failures revert the field to `unknown` → `EvidenceBundle` |
| 6 | **writer** | `EvidenceBundle` + `voice.md` → `WrittenRecommendation`. `safety/citations.py` rejects any sentence whose facts are not in the bundle → one retry → deterministic template |

**Why injection cannot win structurally:** the writer can only emit facts present in the
validated bundle. A fully hijacked writer still cannot surface a restaurant or a safety claim
the verifier did not admit.

---

## 4. Data layer

**PostgreSQL 16 + pgvector**, one table doing three jobs so that a hard filter and a ranking
signal can never disagree about a row:

| Job | Mechanism |
|---|---|
| Hard constraints | Ordinary indexed columns + `ARRAY` overlap: neighborhood, price band, party size, dietary excludes |
| Lexical | `search_document` — a `TSVECTOR` **STORED generated column** over name, cuisines, tags and menu text, so it cannot go stale relative to the row |
| Semantic | `embedding vector(384)` with an **HNSW** index, `vector_cosine_ops` |

Retrieval runs filters first, then BM25 and kNN **in parallel over the filtered id set**, fuses
with Reciprocal Rank Fusion (`k = 60`), then applies a **rank-bounded** rule rerank — a
candidate may move at most ±5 positions, so evidence strength and freshness can reorder the
list without rewriting it.

One restaurant is one row and one vector. Not chunked: the embedded text is a composed profile
document (cuisine, style, neighborhood, occasion, menu excerpt), and the retrieval unit is a
restaurant, so chunking would split one entity across neighbours that then compete with each
other.

### Knowledge base

Verified at snapshot #5, built 2026-12-15:

| | |
|---|---|
| Restaurants | **121** |
| Neighborhoods | 5 — `bayview` **thin** (deliberately), `chinatown` / `hayes-valley` / `inner-richmond` / `mission` **deep** |
| With a real website | **100%** (121/121) |
| With a real phone | **100%** (121/121) |
| Hours parsed | 108 fully · 3 partially · 6 unparsed · 4 absent |
| Dietary statements | 18 rows, 13 `verified` and 5 `likely` |

A row missing a real website or phone is **dropped, never guessed**. Nothing in this pipeline
synthesises a value.

**Source tiers by licence**, which is also the answer to "what if a source forbids bulk
collection":

| Tier | Source | Persisted? | Redistributed? |
|---|---|---|---|
| 1 | OpenStreetMap via Overpass (ODbL) | yes | yes, attributed |
| 1 | First-party restaurant sites | yes | quoted snippets only |
| 2 | Google Places | **never written to disk** | no |

Places data is fetched per request, used, and discarded. The `redistributable` flag on
`Provenanced[T]` makes that enforceable in code rather than a promise in prose, and
`export_sample.py` strips non-redistributable values by construction.

### Freshness

Two halves, and only one of them depends on anyone running a job.

*At query time* — `retrieval.search` ages each candidate's hours against the **request's**
clock and raises `HOURS_STALE` past 7 days, forcing a live check. This runs on every request,
so staleness cannot silently reach an answer even if maintenance never runs.

*As maintenance* — `kb/refresh.py` reports which fields have aged past a per-field TTL and
re-crawls only those restaurants:

| Field | TTL | Why |
|---|---|---|
| `hours` | 7 days | Changes most, and wrong hours send a group to a locked door |
| `menu_text` | 30 days | Seasonal; only ever feeds ranking, never a safety claim |
| `website`, `phone` | 90 days | Rarely change; mandatory, so a row that loses one is dropped, not patched |
| `lat`, `lon` | never | A building does not move |

`make kb-staleness` reports without making a single request; `make kb-refresh` crawls.

---

## 5. Safety, as code rather than prose

| Gate | Module | What it enforces |
|---|---|---|
| Evidence ladder | `safety/dietary.py` | `verified` (first-party quote + URL + timestamp) / `likely` (inferred) / `unknown`. A **preference** may be met by `likely` and is labelled inferred. An **allergy may never be met by `likely` or `unknown`** — the product says so plainly and hands over the phone number *and* the exact question to ask |
| Citation validator | `safety/citations.py` | Rejects any factual sentence without a resolvable citation into the bundle |
| Injection sanitiser | `safety/injection.py` | Wraps fetched content as untrusted data, strips control characters and HTML comments, enforces a domain allowlist on every fetch |
| Hedging detector | `safety/hedging.py` | When in doubt, treat a statement as a disclaimer rather than a guarantee |

The asymmetric-error principle runs through all of it: when extraction is uncertain, extract
nothing; when a statement is ambiguous, treat it as a disclaimer. Both directions cost a
recommendation; the other direction costs someone an allergic reaction.

---

## 6. Model routing

`config/models.yaml` maps **step → capability tier → concrete model**. Tiers, not vendor names,
so switching provider is one line and the voice specification — injected identically at every
step — does not change with the routing.

```
planner    small   · fallback mid
researcher mid     · fallback small
verifier   large   · fallback mid
writer     mid     · fallback small
judge      large   · pinned to a different vendor than the writer
extractor  small   · fallback mid
```

Active profile is Groq (`gpt-oss-20b` / `gpt-oss-120b`), chosen on measured latency
(0.3–1.2 s against Gemini's 4–34 s on the same structured-output probe).

Three failure layers, in order:

1. **Retry** with linear backoff; a 429 instead waits whatever the provider's `Retry-After`
   asks for, capped — the fixed ladder retried inside a window that needed tens of seconds.
2. **Fallback ladder** down the tiers, then a **cross-provider last rung** on an independent
   quota. This exists because a per-organisation 8,000 TPM limit on the Groq account takes
   out every tier at once, so an in-profile ladder recorded a fallback that never had a chance.
3. **Circuit breaker** per model — 3 consecutive failures opens it for 120 s, so one dead
   provider does not add its timeout to every later request in the run.

Every degradation is written to the trace with what failed and what the consequence was.

---

## 7. Traces

`trace/recorder.py` emits append-only JSONL **and** rows in `trace_events`, keyed by
`trace_id`. Event kinds: `run_start`, `step_start`/`step_end`, `tool_call`, `model_call` (with
model, tokens in/out, latency and `litellm.completion_cost()`), `decision`, `degradation`,
`error`, `run_end`.

The recorder is the source of truth, not LangGraph's event stream. The graders read the trace
to assert tool-call sequences, and the UI renders the same events — one artifact, two uses. A
second parallel notion of "what happened" would be worse than one.

`GET /api/plan/{run_id}/events?since=N` returns events incrementally for the UI's 500 ms poll;
an SSE endpoint exists alongside it for API completeness.

---

## 8. API surface

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/plan` | Accept a `PlanRequest`, return `202` + `run_id` |
| `GET` | `/api/plan/{run_id}` | The `PlanResponse` once complete |
| `GET` | `/api/plan/{run_id}/events?since=N` | Incremental trace events (UI poll) |
| `GET` | `/api/plan/{run_id}/stream` | The same events as SSE |
| `GET` | `/api/kb/stats` | Per-neighborhood counts, per-field fill rates, snapshot id |
| `GET` | `/api/health` | KB row count, whether an LLM and web search are configured |

The UI never calls an agent directly. The brief requires inputs to pass "through a backend you
build", and keeping Streamlit a thin HTTP client is what makes that true rather than claimed.

---

## 9. Repository layout

```
src/dinewise/
  schemas/      Pydantic v2 at every boundary. Imported, never redefined.
  kb/           sources/{osm,site,places} · normalize · enrich · extract · hours
                build · refresh · export_sample · stats · embed
  retrieval/    filters · lexical · semantic · fuse · search
  safety/       dietary · citations · injection · hedging
  llm/          router · structured · voice
  agents/       planner · retriever · researcher · verifier · writer · orchestrator · state
  tools/        kb_search · web_search · web_fetch · cassette
  trace/        recorder · stream
  api/          main · routes · runs
  db/           models · engine
prompts/        voice.md · planner.md · researcher.md · verifier.md · writer.md · judge/*
config/         models.yaml · neighborhoods.yaml
evals/          cases/ (47) · graders/ · baselines/ · calibration/ · fixtures/ · cassettes/
                harness.py · coherence.py · loader.py · run_eval.py · retrieval_eval.py
ui/             app.py
tests/          61 test modules
migrations/     Alembic, 4 revisions
docs/           ARCHITECTURE · DESIGN · EVAL_PLAN · EVAL_RESULTS · VERIFICATION_STATUS
                deployment.md · conventions/
```

---

## 10. Deployment

Two containers from one repo — `Dockerfile.api` and `Dockerfile.ui` — with the UI reading
`BACKEND_URL`. Postgres is a managed Neon instance in production and a local Compose container
(`localhost:5433`) in development; the same Alembic migrations apply to both.

`docker compose up` brings up database, API and UI together. See
[`docs/deployment.md`](deployment.md) for the full procedure and
[`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md) for which parts of it have actually been
executed against a live host.
