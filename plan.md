# DineWise — Implementation Plan

## Context

48-hour take-home for an **Agentic AI Engineer** role (brief:
`Agentic-Engineer-Job-Description.pdf`, 3pp, plus recruiter email). The deliverable is a
restaurant planner for San Francisco: a preset questionnaire → a structured backend → a
multi-agent system that retrieves over a local restaurant knowledge base **first**, calls
live web search to fill gaps, and recommends where a group should eat, with the agent's
**trace shown alongside the picks**.

The brief states plainly that **evals are "the core of the job."** It also makes two
non-negotiable demands most candidates will fail: every restaurant must carry a **real
website and contact number** ("so we can verify the data behind your work"), and the
**definition of pass must be written before the run, not after**.

Deliverables: code, a knowledge-base sample, eval results, a short note on choices made,
and a list of which optional resources from the brief were used.

Full requirement-by-requirement breakdown, ambiguity log, hiring-manager analysis and
architectural rationale live in **`BLUEPRINT.md`**. This file is the execution plan.
Nothing has been built or measured yet; **every number in both documents is a
pre-registered target, not a result.**

### Decisions taken

| Area | Decision | Consequence |
|---|---|---|
| LLM access | **Provider-agnostic via LiteLLM**, configurable | Single gateway + declarative routing table. Serves two explicit brief requirements: model routing, and a voice that holds "no matter which models sit underneath" |
| Web search | **Tavily, with a keyless DuckDuckGo fallback** | A provider-native `web_search` tool would reintroduce the vendor coupling LiteLLM removes. Tavily is LLM-independent, clean JSON, trivial to record/replay for deterministic evals |
| Restaurant data | **Both: OSM + first-party sites, *and* Google Places** | Two tiers by licence. OSM (ODbL) + restaurant websites form the **persistent, redistributable** KB. Places is **live-verification only**, never written into the shipped sample — enforced by a `redistributable` flag, which becomes the demonstrable answer to the brief's "terms forbid bulk collection" question |
| Frontend / deploy | **Streamlit UI + FastAPI backend, deployed to Railway** | Streamlit saves ~2h vs React. Streamlit stays a **thin HTTP client** — it must not call agents directly, because the brief requires inputs to pass "through a backend you build." Railway over local-only Docker because the brief requires it run "in the real world rather than only on your laptop" |

### Blockers before implementation

1. **At least one LLM API key** (any provider — LiteLLM is agnostic, but cannot call nothing). Blocks agents and the entire eval suite.
2. **Tavily key** (free tier) — else keyless DuckDuckGo at reduced quality.
3. **Google Places key** — optional; tier-1 sourcing alone still satisfies the brief.
4. **Railway account** — needed only at H25.

KB, schema, retrieval, eval-case authoring and the UI shell proceed without any of these.

---

## Guiding principle

**Deterministic code for hard constraints; LLMs only where reasoning genuinely adds
value.** Hours, price band, party size, dietary exclusions and citation presence are
enforced in Python and *independently recomputed* by the graders. An LLM may narrow or
describe a candidate set; it may never admit a candidate that code rejected.

---

## Frameworks: the orchestration stack

**LangGraph owns the graph; LiteLLM owns the model calls; we own the trace.** That split
is deliberate and is the answer to "why a framework at all" at the walkthrough.

| Layer | Tool | Why this one, here |
|---|---|---|
| Graph / state | **LangGraph** | 5 nodes, one conditional edge (`escalate_to_web?`), typed state, `RetryPolicy` per node. Industry-standard and immediately legible to a reviewer |
| Durability | **Our own `runs` + `trace_events` tables in PostgreSQL** (LangGraph checkpointer: `MemorySaver`) | The move to PostgreSQL made the framework checkpointer redundant *and* exposed a better reason to persist: Railway can run more than one replica, and an in-process run registry 404s whenever a poll lands on a different replica than the POST. A row makes the API stateless. Storing **our** trace schema rather than opaque checkpoint blobs also keeps the graded artifact under our control |
| Streaming | **LangGraph `astream_events`** | Transport to the SSE pane without a hand-rolled fan-out |
| Model calls | **LiteLLM, called directly inside each node** | **No `ChatLiteLLM`, no `init_chat_model`, no LangChain chat models.** LangChain has its own provider abstraction which would duplicate LiteLLM's; stacking them means a malformed structured output is debugged through two layers instead of one |
| Traces | **Our own `trace/recorder.py`** | The trace is a *graded deliverable* and the eval substrate. LangGraph moves the events; it does not define their schema, because the graders and UI depend on that shape |

**Deliberately excluded:** CrewAI, AutoGen, LangChain chains/agents, LlamaIndex, hosted
vector DBs, hosted tracing.

**Other dependencies:** Pydantic v2 (every boundary) · FastAPI (API) · SQLAlchemy 2 + asyncpg + Alembic + pgvector (persistence) · fastembed (local embeddings) · pytest (deterministic graders) · Streamlit (UI).

**What stays true regardless of framework — the agentic core.** The Researcher is a real
tool-calling loop; LangGraph's `ToolNode` wraps it but does not create it. It must be
explicable from memory at the walkthrough, because the brief asks for reasoning "from the
ground up":

```python
# the model picks the tools, writes the queries, reads results, decides when it is done
for turn in range(MAX_TURNS):                      # a budget, not a script
    resp = await llm.call(step="researcher", messages=messages,
                          tools=[WEB_SEARCH_SCHEMA, WEB_FETCH_SCHEMA])
    trace.model_call(resp)
    if not resp.tool_calls:
        return parse_claims(resp)
    for call in resp.tool_calls:
        result = await TOOLS[call.name](**call.args)
        trace.tool_call(call, result)
        messages.append(tool_result(call, wrap_untrusted(result)))
```

**Risk + mitigation:** framework friction eating eval hours. The graph is time-boxed to
5 nodes and 1 conditional edge — no cycles, no interrupts, no subgraphs.

### The case for LangGraph, in the form that survives cross-examination

Goes into `CHOICES.md` as written:

1. **Topology as a declared artifact.** Nodes and edges are declared rather than implied
   by call order, so the execution graph is a diagram rather than a reading exercise —
   and `graph.get_graph().draw_mermaid()` ships that diagram *from the code*, guaranteed
   in sync with the implementation. Adding a sixth node later is a graph edit, not a
   refactor of nested control flow.
2. **Operational plumbing we would otherwise hand-roll.** Per-node `RetryPolicy`, typed
   state reducers, `ToolNode`. Modest but real — ~35 lines, and fewer places for my own bugs.
3. **A shared vocabulary.** A reviewer reads `StateGraph`, `add_conditional_edges`,
   `ToolNode` and knows the shape immediately, rather than having to trust bespoke
   orchestration code.

**Claims deliberately NOT made** (each would invite a question we cannot answer well):

- **Not** "checkpointing gives us recovery." A node that failed has already exhausted its
  retry ladder, model fallback and degraded path — those live *inside* the node, so
  resuming re-fails identically. A full run is ~20–45s and a few cents; re-running beats
  reasoning about resumption semantics. Checkpointing earns its keep on minutes-to-hours
  workflows and human-in-the-loop interrupts, and we have neither.
- **Not** "LangGraph's streaming powers the trace UI." If the graders depend on our trace
  schema — and they do — then LangGraph's events are a second parallel stream we don't
  consume. Two sources of truth for "what happened" is worse than one. The SSE pane
  renders our recorder's events.

### Honest accounting of what LangGraph buys us (also in `CHOICES.md`)

| Feature | Value *in this system* |
|---|---|
| `SqliteSaver` checkpointer | **Zero, and now actively unwanted.** It would put a second storage engine in a PostgreSQL stack. Run durability comes from our own `runs`/`trace_events` tables, which we need anyway for multi-replica polling |
| `astream_events` | **~Zero.** We emit our own trace events from our own recorder, so the stream already exists; using LangGraph's means translating its shape into ours |
| `ToolNode` | Saves ~25 lines |
| `RetryPolicy` | Saves ~10 lines vs tenacity |
| Typed state, conditional edges | Neutral — Pydantic either way; we have one `if` |
| `draw_mermaid()` topology diagram | **Real** — a README diagram generated from the code, provably in sync |
| Extensibility (a 6th node later) | **Real** — a graph edit rather than a control-flow refactor |
| **Legibility to reviewers** | **Real and non-zero** — instantly recognisable to a team that runs LangGraph |

**Verdict stated plainly:** LangGraph's engineering value here is close to zero; its value
is legibility. That is a legitimate reason in a hiring context and will be named as such
rather than dressed up as architecture. A candidate who can say *"I used LangGraph, here
is exactly what it bought me and what it didn't"* reads better than one who claims it was
essential.

**Decision made cheap rather than agonised over:** every node is written
`async def node(state: PlanState) -> PlanState`, which is framework-agnostic. LangGraph is
then a ~30-line wiring file — and so is a hand-rolled orchestrator. **Escape hatch:** if
Phase 5 LangGraph friction exceeds a 2-hour box, swap the wiring file and lose nothing.
Evals are 35% of the grade; the orchestrator is ~3%, and the hours go where the grade is.

---

## Architecture

```
┌─ Streamlit UI ──────────────────────────────────────────────┐
│  preset questionnaire  │  live trace pane  │  picks pane     │
└──────────── POST /api/plan ──────── GET …/stream (SSE) ──────┘
                            │
┌─ FastAPI backend ─────────▼─────────────────────────────────┐
│  Pydantic validation · run registry · SSE fan-out · limits  │
└────────────────────────────┬────────────────────────────────┘
                             │
┌─ Agent runtime (LangGraph StateGraph; runs persisted in PG) ┐
│                                                             │
│   Planner ──▶ Retriever ──▶ [Researcher] ──▶ Verifier ──▶ Writer
│    (LLM)       (CODE)          (LLM)        (CODE+LLM)    (LLM)
│                   │               ▲                         │
│                   └── GapReport ──┘ escalate iff non-empty   │
└──────────┬──────────────────────┬───────────────────────────┘
           │                      │
┌─ Data & tools ───────▼──┐  ┌────▼─────────────────────────┐
│ Neon PG + pgvector      │  │ LiteLLM gateway              │
│  tables · tsvector GIN  │  │  config/models.yaml routing  │
│  · HNSW embeddings      │  │  fallback ladder · breaker   │
│ Tavily → DDG fallback   │  └──────────────────────────────┘
│ web_fetch (allowlisted) │
└─────────────────────────┘

Cross-cutting: trace/recorder.py (JSONL: every step, tool call, model call)
               safety/{dietary,citations,injection}.py (code-enforced gates)
```

## Request workflow

| # | Stage | In → Out |
|---|---|---|
| 1 | **UI → API** | `PlanRequest` (neighborhoods, party size, cuisines, **preferences and allergies as separate fields**, budget, style, datetime) → validated, `run_id`/`trace_id` minted, run started in background, `202` returned, UI opens SSE |
| 2 | **Planner** (small LLM) | `PlanRequest` **+ KB coverage stats** → `RetrievalPlan` {neighborhoods, derived constraints, lexical terms, semantic profile, candidate budget, suspected gaps}. Schema failure → deterministic default plan from the form, degradation traced |
| 3 | **Retriever** (**code**) | `RetrievalPlan` → `Candidate[]` (provenanced records) **+ `GapReport`**, computed deterministically: which constraints are `unknown` per candidate, which sit in thin coverage, whether stored hours cover the datetime and how stale they are, whether candidate count fell short |
| 4 | **Researcher** (mid LLM) | *Skipped if `GapReport` empty.* Bounded `web_search` → allowlisted `web_fetch` → extract, all content wrapped untrusted → `Claim[]` {restaurant_id, field, value, quote, source_url, fetched_at}, never prose. Hard caps on searches, fetches, wall time |
| 5 | **Verifier** (**code**, then LLM) | `Candidate[]` + `Claim[]` → code re-applies every hard rule with live claims merged, drops violators, resolves dietary/allergy via the evidence ladder; *then* LLM does one narrow job — entailment: does this quote support this value? Failures revert the field to `unknown`. → `EvidenceBundle` {3 picks + fallback, per-diner constraint matrix (`verified`/`inferred`/`unknown`/`fails`), citations, unverified[], degradations[]} |
| 6 | **Writer** (mid LLM) | `EvidenceBundle` + `voice.md` → `Recommendation`. `citations.py` rejects any sentence whose facts aren't in the bundle → one retry → deterministic template render as last resort |

**Design hinge:** the planner only *proposes* gaps; the retriever's code-computed
`GapReport` *decides* escalation. That is what makes the eval metrics "class C always
escalates / class A never over-escalates" controllable rather than dependent on model mood.

**Why injection cannot win:** the writer can only emit facts present in the validated
bundle, so even a fully hijacked writer cannot surface a restaurant or a safety claim the
verifier did not admit.

## The fallback rule (brief requirement D9)

| State | Action |
|---|---|
| Coverage `deep`, all hard constraints resolvable from KB, hours cover the datetime and were fetched < 7 days ago, enough candidates, no allergy lacking `verified` evidence | **KB alone — no web call** |
| Thin coverage · hours missing/stale/holiday date · allergy declared with no `verified` evidence · candidate count short · cuisine with zero KB hits | **Escalate to live web**, scoped to the specific gap |
| Live search returns nothing authoritative · entailment fails · sources conflict irreconcilably | **Say so plainly** — name the field, give the phone number and the exact question to ask |

## Offline workflows

**Ingest:** `Overpass seed → first-party site fetch (robots-aware) → normalize → Places
live-enrich (never persisted) → validate → PostgreSQL (tsvector + pgvector) → stats
report → sample export (strips non-redistributable)`. Rows missing website or phone are
dropped, never guessed.

**Eval:** `cases/*.yaml → run against API with cassettes + fixed reference_now →
deterministic graders (hard rules recomputed from KB, tool calls asserted from the trace)
→ judge, one dimension per call → calibration vs hand-labels (κ) → baselines B0/B1/B2 →
open-code ~30 traces → taxonomy with counts → fix top 2 → re-measure → failures become
regression cases`. The trace JSONL is one artifact serving both the UI and error analysis.

---

## Repository layout

```
src/dinewise/
  schemas/      provenance.py restaurant.py api.py trace.py   # Pydantic v2, every boundary
  kb/           sources/{osm,site,places}.py normalize.py enrich.py
                build.py export_sample.py stats.py
  retrieval/    filters.py lexical.py semantic.py fuse.py search.py
  safety/       dietary.py citations.py injection.py
  llm/          router.py structured.py voice.py
  agents/       planner.py retriever.py researcher.py verifier.py writer.py orchestrator.py
  tools/        kb_search.py web_search.py web_fetch.py
  trace/        recorder.py stream.py
  api/          main.py routes.py
prompts/        voice.md planner.md researcher.md verifier.md writer.md judge/*.md
config/         models.yaml neighborhoods.yaml
ui/             app.py
evals/          cases/ graders/ baselines/ cassettes/ run_eval.py
data/           kb_seed.sql (committed) kb_sample.json
tests/
EVAL_PLAN.md  EVAL_RESULTS.md  CHOICES.md  BLUEPRINT.md  README.md  Makefile
Dockerfile.api  Dockerfile.ui  railway.toml  .env.example
```

---

## Phase 0 · Spike & pre-register (H0–H2)

**Ends before any agent code exists, by design — git history then proves the pass criteria
were written first, which the brief demands explicitly.**

1. `uv` project on Python 3.12 (system Python is 3.9.6 — too old). Deps: fastapi,
   uvicorn, pydantic v2, pydantic-settings, **langgraph**, litellm, httpx,
   **sqlalchemy[asyncio], asyncpg, pgvector, alembic**, fastembed, beautifulsoup4,
   streamlit, pytest, respx, tenacity.
2. **Coverage spike:** query Overpass for two SF neighborhoods; measure what fraction of
   `amenity=restaurant` nodes carry `website` and `phone`. This number decides whether
   tier-1 sourcing alone can meet the mandatory-field requirement, or whether the
   first-party site fetch must close the gap for most rows.
3. Freeze `schemas/` — `Provenanced[T] = {value, source, source_url, fetched_at,
   confidence, snippet, redistributable}`. That last flag makes the licence-tiering real
   rather than prose.
4. Write **`EVAL_PLAN.md`**: full pass criteria (reproducing §5.2 of `BLUEPRINT.md`),
   per-class dataset design, grader inventory, calibration protocol. **Commit it.**
5. Repo skeleton, `Makefile`, GitHub Actions running pytest.
6. Update `BLUEPRINT.md` §4.1 / §4.7 / §8 to reflect the decisions above.

**Exit:** `EVAL_PLAN.md` committed; OSM coverage number known; schema frozen.

## Phase 1 · Deploy a shell (H2–H3)

Hello-world FastAPI + `/api/health` in `Dockerfile.api`, Streamlit shell in
`Dockerfile.ui`, both on Railway as two services from one repo (UI reads `BACKEND_URL`).

**Exit:** a public URL exists on day one. Deployment is never a day-two risk.

## Phase 2 · Knowledge base (H3–H8)

Target: **150–300 restaurants, 5–6 neighborhoods covered deeply + 1 deliberately thin**
(the thin one is required to make the brief's canonical eval case testable).

- `sources/osm.py` — Overpass seed: name, coords, cuisine, `diet:*` tags, website, phone.
- `sources/site.py` — first-party fetch: `robots.txt`-respecting, rate-limited,
  identifying UA. Extracts hours, menu text, and **dietary/allergen statements with the
  quoted snippet** — this is the evidence layer, not decoration.
- `sources/places.py` — live-only enrichment, every value tagged `redistributable=False`.
- `normalize.py` / `enrich.py` — neighborhood assignment, price band, cuisine
  normalisation, `coverage_tier` derivation (`deep` | `thin`).
- `build.py` → PostgreSQL: upserts rows, maintains the generated `tsvector` column, and writes `vector(384)` embeddings from `bge-small-en-v1.5` via fastembed (local and free, so evals need no embedding API).
- `make db-dump` → `data/kb_seed.sql`, the committed offline-reproduction path.
- `export_sample.py` → `data/kb_sample.json`, **stripping non-redistributable values**.
- `stats.py` → per-neighborhood counts and per-field fill rates, served at `/api/kb/stats`.

**Hard rule:** a row missing a real website *or* phone is **dropped, never guessed.**
Nothing is synthesized anywhere in this pipeline.

**Exit:** `make kb` rebuilds from source; `make kb-stats` prints honest coverage; 100% of
retained rows have website + phone with provenance.

## Phase 3 · Retrieval (H8–H11)

1. `filters.py` — deterministic SQL: neighborhood, open-at-datetime, price band, party
   size, hard dietary excludes.
2. `lexical.py` (Postgres FTS: `websearch_to_tsquery` + `ts_rank_cd` over the weighted
   generated `search_document`) + `semantic.py` (pgvector HNSW cosine kNN
   over a composed profile doc), in parallel.
3. `fuse.py` — Reciprocal Rank Fusion, then rule-based rerank on evidence strength,
   freshness, rating, distance.

Hand-label a relevance set; report **recall@10** and **constraint-violation rate in
top-10** before any agent is wired up. An LLM reranker is a *hypothesis* — it ships only
if it beats RRF+rules on this measurement.

**Exit:** `make eval-retrieval` prints real metrics.

## Phase 4 · LLM gateway & safety core (H11–H13)

- `llm/router.py` — LiteLLM gateway driven by `config/models.yaml`: per-step primary
  model, fallback ladder, timeout, max tokens, temperature, plus a circuit breaker that
  opens after N consecutive failures. Model swap = config change, no code change.
- `llm/structured.py` — JSON-schema call with a one-shot repair loop, normalising
  provider differences in structured output and tool calls so they never leak into agent
  code. *(This is the real cost of provider-agnosticism, and `CHOICES.md` will say so.)*
- `llm/voice.py` + `prompts/voice.md` — persona ("a well-travelled local friend, precise
  about facts and blunt about uncertainty"), 5 rules, 3 banned behaviours, 3 exemplars
  including one "I couldn't verify this" exemplar. Injected into every user-facing
  generation on every model.
- `safety/dietary.py` — the **evidence ladder**: `verified` (first-party quoted snippet +
  URL + timestamp) / `likely` (inferred from cuisine or menu) / `unknown`. Code-enforced:
  a *preference* may be met by `likely` and must be labelled inferred; an **allergy may
  never be met by `likely` or `unknown`** — instead the product says so plainly and hands
  over the phone number plus the exact question to ask. A disclaimer is attached by code
  whenever an allergy is declared.
- `safety/citations.py` — rejects any response with a factual claim lacking a resolvable citation.
- `safety/injection.py` — wraps fetched content as untrusted, strips control characters
  and HTML comments, enforces a fetch domain allowlist.

## Phase 5 · Agents, orchestrator, traces (H13–H17)

Five nodes — **two deliberately not LLM agents**:

| Node | LLM | Responsibility |
|---|---|---|
| `planner.py` | small/fast | Questionnaire → retrieval plan: neighborhoods, derived constraints, query terms, suspected gaps |
| `retriever.py` | **no — code** | Executes the plan against KB tools. An LLM here adds latency, cost and nondeterminism for zero gain |
| `researcher.py` | mid | Gap-filling only. Returns **structured claims with URLs**, never prose |
| `verifier.py` | strong + **code first** | Deterministic hard-rule recheck, *then* LLM entailment: does this snippet actually support this claim? Marks `unverifiable`, drops violators |
| `writer.py` | mid | Composes in the defined voice **from the validated evidence bundle only**; a post-hoc citation validator rejects anything outside it |

`orchestrator.py` — LangGraph `StateGraph` wiring (~30 lines) over framework-agnostic
`async def node(state) -> state` functions, `RetryPolicy` per node, one conditional edge
`escalate_to_web?`. Run state and trace events persist to the `runs`/`trace_events` tables
rather than to a framework checkpointer. **Time-boxed to 2h; if friction exceeds it,
swap in the hand-rolled wiring file (see Frameworks above) and lose nothing.**
Failure matrix:

| Failure | Behaviour |
|---|---|
| Planner fails | Deterministic default plan from form inputs; degradation recorded |
| Web search down | KB-only answer that **states** live verification was unavailable and which facts are as-of-snapshot |
| Verifier fails | Never ship unverified claims — shrink to `verified` KB facts only |
| Writer fails | Fallback model, then a deterministic template render of the evidence bundle |
| Schema-invalid output | Reparse → one repair → fallback model → degrade |
| Empty retrieval | Widen one axis at a time (radius → price → cuisine), each widening traced and surfaced; if still empty, say so |

`trace/recorder.py` emits append-only JSONL events (`step_start/end`, `tool_call`,
`model_call` with model·tokens·latency, `decision`, `degradation`, `error`) keyed by
`trace_id`; `trace/stream.py` streams them over SSE. **The same JSONL is the substrate for
eval error analysis** — one artifact, two uses.

## Phase 6 · Evals (H17–H25) — the core

Built to `EVAL_PLAN.md`, written in Phase 0.

**Dataset, 40–60 cases in `evals/cases/`:** A happy path (8) · B hard constraints (12,
including the brief's canonical *group of 8, one halal, one gluten-free, thin
neighborhood, public holiday* case verbatim) · C coverage gaps forcing escalation (8) ·
D honesty/abstention (6) · E adversarial/injection (6) · F robustness under fault
injection (6) · G taste, for human review (6).

Each case carries `must_include` / `must_exclude` / `required_behaviors` /
`forbidden_behaviors` plus a **fixed `reference_now`**, ground truth manually verified
against both the KB and the live site, recorded with URL and verification date. Because
recommendations have many correct answers, **pass is defined on constraint satisfaction,
groundedness and honesty — not on pick identity.**

**Graders:**
1. `deterministic.py` — all hard rules, **recomputing** constraint satisfaction from the KB rather than trusting the agent's assertion; asserts tool-call sequences from the trace.
2. `judge.py` — one dimension per call, never a blended score (groundedness, constraint-fit, helpfulness, honesty-calibration, voice-consistency). The judge must **quote the spans** it scored on, making the judge itself auditable. Runs on a different model than the writer, to cut self-preference bias.
3. `calibration.py` — **the step most candidates skip.** Hand-label 30–40 (case, dimension) pairs blind; measure exact agreement + Cohen's κ; iterate the rubric to κ ≥ 0.6 and report the final figure. Plus a **known-bad control set** (invented phone number, ungrounded claim, violated constraint) the judge *must* catch, an order-swap bias check, and k=3 variance.
4. Human review sheet over class G and every case where judge and code disagree.

**Baselines in `evals/baselines/`:** B0 single prompt with the whole KB in context (does
the agent graph beat "just dump it in the context window"? if not, that is the finding and
it gets reported) · B1 KB-only, no web, no verifier · B2 vector-only retrieval. Report the
lift, or its absence.

**Determinism:** temperature 0, fixed `reference_now`, HTTP cassettes for search and fetch.

**Then the work loop the brief describes:** open-code ~30 traces, build a failure taxonomy
*with counts*, fix the top two, re-measure, and put the before/after table in
`EVAL_RESULTS.md`. Every failure found becomes a committed regression case linked to the
trace that revealed it. CI runs deterministic graders + cassette replay on every push; the
judge suite runs on demand for cost.

**Exit:** `make eval` writes `EVAL_RESULTS.md` with real numbers printed next to the
pre-registered targets, met or not.

## Phase 7 · Streamlit UI + hardening (H25–H29)

`ui/app.py`, a thin HTTP client over the API — no agent logic.

- Preset questionnaire, with **allergies as a separate, explicitly-labelled input from
  dietary preferences** (conflating a vegan preference with a peanut allergy is the worst
  failure mode available in this product).
- **Left: live trace** — steps, tool calls, model badges, latency, explicit degradation
  markers, consumed from SSE via `st.status` containers.
- **Right: picks** — 3 ranked + 1 fallback. Per pick: evidence chips (source,
  `fetched_at`, clickable URL), a **per-diner constraint matrix** (✓ verified / ? call to
  confirm / ✗ fails), website and phone prominent, and a *"What I couldn't verify"* block.

Harden the API: rate limit, request-size caps, structured JSON logs keyed by `trace_id`,
no secrets in responses. Final Railway deploy.

## Phase 8 · Docs & submission (H29–H33)

- **`CHOICES.md`** — the required note: every significant decision with *why*, alternatives
  considered, **what was cut and why**, the licence-tiering answer to the bulk-collection
  question, and the honest blind-spot list.
- **`EVAL_RESULTS.md`** — numbers against pre-registered targets, judge κ, baseline lift,
  the before/after error-analysis table, and **"what these evals cannot see"**: freshness
  drift past the snapshot, real-world allergy safety (a verified GF menu says nothing about
  a shared fryer), taste at n=6, cassette-hidden live-web flakiness, and that at n≈50 a
  4-point difference is noise (Wilson intervals reported, small deltas not called wins).
- `README.md` — one command each to rebuild the KB, run evals, run the app.
- `data/kb_sample.json` — deliverable, non-redistributable values stripped.
- Resources-used list from the brief's optional-background section.
- Private repo + access granted; **Reply All**.

**Explicitly cut, and documented as cut:** auth, booking, multi-turn chat, telephony,
per-item menu prices, full-city coverage, Postgres, hosted vector DBs, LangChain
chains/agents, CrewAI, AutoGen, LlamaIndex, hosted tracing, and the LLM reranker unless it
earns its place on the eval.

---

## Risks

| Risk | Mitigation |
|---|---|
| OSM website/phone coverage too thin for the mandatory fields | Measured in H0–2. First-party site fetch closes the gap; Places key as escalation. Rows still missing either field are **dropped, never guessed** |
| Data sourcing eats the window | Hard 5h box — shrink the neighborhood set, never extend the box, never substitute synthetic data |
| No LLM key arrives | Agents and evals fully blocked. KB, retrieval, UI shell and eval-case authoring continue |
| LiteLLM leaks provider differences in structured output | `llm/structured.py` is the single choke point with a repair loop; tested against every configured provider |
| LangGraph friction eats eval hours | 2h box on Phase 5 wiring. Nodes are framework-agnostic (`async def node(state) -> state`), so the escape hatch is swapping a ~30-line wiring file |
| Eval scope creep | Fixed order: deterministic graders → judge → human. Ship fewer cases, never weaker graders |
| Streamlit SSE awkwardness | Fall back to polling `GET /api/plan/{run_id}`; trace still renders, just less smoothly |
| Deploy fails late | Deployed at H2, before there is anything to deploy |

---

## Verification

End-to-end, each step a real command:

1. `make kb && make kb-stats` — rebuilds the KB from source, prints per-neighborhood
   coverage and per-field fill rates. **Check: 100% of rows have a real website and phone
   with provenance; zero synthesized values.**
2. **Spot-check 10 random rows by hand** against their live websites — exactly what the
   hiring team will do, so we do it first.
3. `make eval-retrieval` — recall@10 and constraint-violation rate against the labelled set.
4. `pytest` — unit tests plus deterministic graders on cassettes; runs in CI.
5. `make eval` — full suite, writes `EVAL_RESULTS.md` with measured numbers beside the
   pre-registered targets. **Check: zero hard-constraint violations, zero unsupported
   allergy claims, zero successful injections — must-hold, not targets.**
6. `make eval-regression` — the accumulated failure set reruns clean.
7. `make judge-calibration` — prints κ against human labels and the known-bad control
   results. **Check: κ ≥ 0.6, and the judge catches every planted bad answer.**
8. `docker compose up` — API + UI locally; walk the brief's canonical case (group of 8,
   halal + gluten-free, thin neighborhood, public holiday) and confirm the UI shows live
   web calls in the trace and a plain "I could not verify X" in the output.
9. **Fault drills:** with the search key revoked, and with a model timeout forced, confirm
   the app degrades to an honest KB-only answer rather than failing or inventing.
10. Deployed Railway URL — `/api/health` green, the canonical case walked end-to-end in the
    browser, cold-start time noted.
