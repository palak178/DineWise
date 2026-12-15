# DineWise — Assessment Blueprint

Status: **pre-implementation**. Nothing in this document has been built or measured.
Every number below is a *pre-registered target*, not a result.

Sources of truth: `Agentic-Engineer-Job-Description.pdf` (3pp) + recruiter email.

---

## 1. Requirement breakdown (explicit vs. inferred)

Legend: **[E]** explicit in the brief · **[I]** my inference/recommendation.

### 1.1 Product

| # | Requirement | Source |
|---|---|---|
| P1 | Restaurant planner scoped to **San Francisco, California** | [E] |
| P2 | Screen asks a **preset set of questions** — not freeform chat | [E] |
| P3 | Questions cover: city/neighborhood, group size, cuisines, dietary needs, allergies, budget, style, date & time | [E] |
| P4 | Answers become **structured inputs** to the agent system | [E] |
| P5 | Inputs pass **through a backend you build** | [E] |
| P6 | Agents retrieve over a **local restaurant KB first** | [E] |
| P7 | Agents **call live web search to fill gaps** | [E] |
| P8 | Agents **recommend where the group should eat** | [E] |
| P9 | Screen shows the **agent trace (steps + tool calls)** alongside final picks | [E] |
| P10 | Trace must let a person **follow how it got there** | [E] |
| P11 | Single-shot request/response; no multi-turn chat | [I] |
| P12 | No auth, no accounts, no booking/reservations | [I] |

### 1.2 Data / knowledge base

| # | Requirement | Source |
|---|---|---|
| D1 | **Find the data yourself**; choose your own sources | [E] |
| D2 | **Website + contact number are mandatory fields** — "so we can verify the data behind your work" | [E] |
| D3 | Candidate fields: menus, prices, dietary/allergen info, hours, locations, ratings, style | [E] |
| D4 | **For every field beyond the basics: why you keep it + what it costs to keep accurate** | [E] |
| D5 | Coverage breadth is your call — thin-whole-city or deep-few-neighborhoods both defensible | [E] |
| D6 | **Decide and document** how you handle blocked scraping / missing menus / ToS forbidding bulk collection | [E] |
| D7 | Own the schema, tags, and retrieval mechanism (filters / keyword / embeddings / mix) | [E] |
| D8 | Own the **freshness** strategy as menus and hours change | [E] |
| D9 | **Set the fallback rule**: when KB alone suffices, when to go live, how it says *I don't know* instead of inventing | [E] |

> D2 is the sharpest line in the brief. They are telling you they will spot-check phone
> numbers and websites. A single fabricated phone number is a fail. This forces
> real sourcing and per-field provenance.

### 1.3 System ownership

| # | Requirement | Source |
|---|---|---|
| S1 | KB: sourcing, cleaning, schema, retrieval, refresh | [E] |
| S2 | Agents: instructions, prompts, tools, tool-call mechanics, **structured outputs** | [E] |
| S3 | **Model choice with reasons for choosing it over alternatives** | [E] |
| S4 | Multi-agent split (brief names planner / retriever / checker / caller), handoffs, **and what happens when one fails** | [E] |
| S5 | **Model routing** per step + behaviour when a model is slow, down or wrong | [E] |
| S6 | **Agent voice/tone/personality, consistent across underlying models** | [E] |
| S7 | Trace records **every step, tool call and model call, across every model involved** | [E] |
| S8 | Evals — "the core of the job" | [E] |
| S9 | Backend + deployment that **runs in the real world, not only on your laptop** | [E] |

### 1.4 Evals (explicit structure from the brief)

| # | Requirement | Source |
|---|---|---|
| E1 | Test cases: real requests with **known right answers** | [E] |
| E2 | Canonical case: **group of 8, one halal diner, one gluten-free diner, a neighborhood the KB covers thinly, on a public holiday** → agent must hit live web for hours/menus and must **say plainly when it cannot verify** | [E] |
| E3 | **Definition of pass written before the run, not after** | [E] |
| E4 | Three grader types: **code checks** (structure + hard rules), **LLM-as-judge with a rubric** (quality), **human review** (taste) | [E] |
| E5 | **A baseline** | [E] |
| E6 | **A regression set**; every failure becomes a test that reruns on every change | [E] |
| E7 | Work loop: read real traces not only scores | [E] |
| E8 | Work loop: **check the grader itself, because sometimes the judge is wrong** | [E] |
| E9 | Work loop: **state what your evals cannot see** | [E] |

### 1.5 Delivery

| # | Requirement | Source |
|---|---|---|
| L1 | The code for the product | [E] |
| L2 | A sample of the knowledge base | [E] |
| L3 | Your eval results | [E] |
| L4 | A short note explaining the choices you made | [E] |
| L5 | Which optional resources you used and found helpful | [E] (email + PDF) |
| L6 | 48h from receipt (email says 24–48h) | [E] |
| L7 | Reply All; private repo with access granted; keep brief confidential | [E] (email) |

---

## 2. Ambiguities and the calls I'm making

| # | Ambiguity | Call | Why |
|---|---|---|---|
| A1 | "City or neighborhood" when the product is SF-only | City is fixed to SF; **neighborhood is the live filter** (multi-select + "anywhere in SF") | Avoids a dead input; keeps the stated field present |
| A2 | How much of SF to cover | **Depth over breadth**: ~5–6 neighborhoods covered well + **1 deliberately thin** neighborhood | Brief says both are defensible; a thin neighborhood is *required* to make E2's live-web escalation testable. Depth also makes dietary evidence real rather than tag-deep |
| A3 | "Known right answers" for a recommender — picks aren't unique | Pass is defined on **constraint satisfaction, groundedness and honesty**, not pick identity. Per case: `must_include` (provably-qualifying set), `must_exclude` (hard violators), `required_behaviors`, `forbidden_behaviors` | A recommender has many correct answers and exactly one set of unacceptable ones. Grading the unacceptable set is objective; grading taste is what the human reviewer and judge are for |
| A4 | Which "public holiday", given today is 2026-12-15 | Pin a **fixed reference datetime** per eval case; use a holiday whose hours I manually verified and snapshotted (likely Jan 1 2027 / Thanksgiving) | Otherwise the eval rots within a week and "known right answers" becomes untrue |
| A5 | "Live web search" in evals — real or recorded? | **Real in production. Record/replay cassettes in evals** + a small nightly live smoke suite | Determinism is required for regression; a live-only suite can't distinguish a model regression from a SERP change. Documented as a known blind spot (§6.7) |
| A6 | Brief lists a "caller" agent | Read as a **tool-caller**, not a phone-caller. Noted as an ambiguity; no telephony | Placing real calls to restaurants is out of scope, ethically loaded, and unverifiable in 48h. Instead the product hands the user the number + the exact question to ask |
| A7 | Allergies vs dietary needs are listed as one field | **Split them.** Different severity, different evidence bar, different output language | Conflating a vegan preference with a peanut allergy is the single worst failure mode available here |
| A8 | Does "recommend" mean 1 pick or several? | **3 ranked picks + 1 fallback**, each with evidence and a constraint matrix | Group planning is comparative |
| A9 | Freshness target unspecified | Hours/holiday hours: verified live at query time for the chosen date. Menus/dietary: snapshot with `fetched_at`, staleness surfaced in UI, refresh job defined | Hours are the field that actually changes between snapshot and dinner |

---

## 3. The hiring manager's view

### 3.1 What this assignment is actually testing

My estimated weighting, from what the brief spends words on:

| Competency | Weight | Signal they're looking for |
|---|---|---|
| **Eval engineering** | ~35% | Pass criteria written first; deterministic graders carrying the hard rules; the judge itself validated; error analysis from traces; honesty about blind spots |
| **Judgment under ambiguity** | ~20% | The choices note. What you cut and *why*. Whether your decisions are defensible from first principles |
| **Agentic design discipline** | ~15% | Right-sized agent graph. Points for *not* using an LLM where code is correct. Failure handling that actually exists |
| **Data craft + provenance** | ~15% | Real, verifiable data. Per-field source + timestamp. Honest coverage stats, including what's missing |
| **Safety / honesty** | ~10% | Never asserting allergy safety on thin evidence. Abstention that works |
| **Backend + deploy + traces** | ~5% | It's actually reachable on the internet and the trace is legible |

### 3.2 Average vs. exceptional

| Average submission | Exceptional submission |
|---|---|
| 10–15 eval cases, one blended LLM score | 40–60 stratified cases, per-dimension rubrics, pre-registered thresholds |
| Judge trusted implicitly | Judge **calibrated against human labels**, agreement reported, biases named |
| "All tests pass" | A results table with failures still in it, plus the fixes and the re-measure |
| No baseline | Beats a stated naive baseline (single-prompt, KB-dumped-in-context) by a measured margin |
| 6 agents because agents | 4–5 nodes, with a written argument for why each isn't code |
| LLM-generated restaurant data | Real data with source URLs and `fetched_at`, plus a coverage report admitting gaps |
| Allergy handled by a prompt instruction | Allergy handled by a **code-enforced evidence ladder** that the prompt cannot override |
| Trace = console logs | Trace = structured events streamed to the UI, replayable, used for error analysis |
| Runs on localhost | Deployed, health-checked, with a documented cold-start and cost per request |

### 3.3 Mistakes that would significantly weaken the submission

1. **Fabricated eval numbers**, or claiming tests pass without a runnable command that reproduces them. Terminal.
2. **Synthetic restaurant data.** D2 exists to catch exactly this.
3. **Any unqualified allergy-safety claim.**
4. Over-engineered agent swarm with no justification — reads as cargo-culting, and the brief's own recommended reading (Anthropic's *Building effective agents*) argues against it.
5. Not deployed. S9 is explicit.
6. Treating fetched web content as trusted instructions.
7. No trace UI, or a trace that's just a spinner and a blob of JSON.
8. Evals that only test the happy path.
9. A choices note that describes *what* was built instead of *why*, with no mention of what was cut.

### 3.4 Questions to expect on the walkthrough (prepare answers)

- Why these agents and not three, or one? What would you collapse?
- Show me a failure you found by reading a trace, and the test you wrote for it.
- Where does your judge disagree with you, and what's the agreement number?
- What's your retrieval recall, and how do you know the labels are right?
- What happens when web search is down mid-request? Show me.
- Why this model for the verifier and a cheaper one for the planner?
- How do you keep hours fresh? What's the cost of that per month?
- Your KB has N restaurants — what breaks at 10,000?
- What can your evals not see?
- A user has a peanut allergy and the restaurant's site says nothing. What does the product do?

---

## 4. Architecture

Design principle, stated up front and applied throughout:
**deterministic code for hard constraints, LLMs only where reasoning genuinely adds value.**
Every hard rule (hours, price band, party size, dietary exclusion, citation presence) is
enforced in Python and independently recomputed by the graders. An LLM can only ever
*narrow* or *describe* a candidate set, never admit one that code rejected.

### 4.1 Stack

| Layer | Choice | Why | Alternatives considered | Trade-off |
|---|---|---|---|---|
| Language/API | Python 3.12 + FastAPI + Pydantic v2 | Typed, validated boundaries; SSE support; same language as the eval harness and ingest | TS/Node end-to-end (one language, weaker eval/data ecosystem) | Two languages in repo |
| KB store | **Neon PostgreSQL + pgvector + Postgres FTS**; local dev runs the same engine via `pgvector/pgvector:pg16` in Compose | Production-realistic: HNSW vector index, weighted `tsvector` FTS, real CHECK constraints, Alembic migrations, and concurrent writes for the refresh job. Turns "what breaks at 10,000 restaurants?" from a plan into a property the system already has | SQLite + sqlite-vec (zero-infra and trivially reproducible, but no production story and no concurrent writes), Chroma/LanceDB (extra dep, weaker structured filtering), Pinecone (network dep in evals) | **Costs offline reproducibility**, which was SQLite's real advantage. Mitigated by committing `data/kb_seed.sql`: `make db-up && make db-seed && make eval` reproduces every number with no cloud account. Tracked as an acceptance criterion |
| Embeddings | `bge-small-en-v1.5` locally via fastembed (fallback: a hosted embedding API) | No second vendor key, free, fast, reproducible, offline evals | Hosted embeddings (better quality, adds a key + cost + nondeterminism) | Slightly weaker semantics; measured in retrieval eval |
| Orchestration | **Plain Python state machine** (~150 lines) | Full control over traces, timeouts, retries, partial failure, replay | LangGraph (good, but abstraction debt for a 5-node DAG; harder to instrument exactly), CrewAI/AutoGen (opinionated, wrong shape) | I write my own retry/circuit-breaker. Worth it; will show the LangGraph equivalent if asked |
| Frontend | Vite + React + TS + Tailwind, **built SPA served by FastAPI** | One deploy target, one origin, no CORS, simplest possible ops story | Next.js on Vercel + separate API (nicer DX, two deploys, CORS, two cold starts) | No SSR; irrelevant here |
| Deploy | Docker → Fly.io (or Render) | Docker is portable and provable locally; KB baked into the image | Serverless (cold start + no persistent SSE), K8s (absurd here) | Single region |
| Tracing | Append-only JSONL events + SSE to UI + optional Langfuse exporter | No hosted dependency; traces are the eval substrate, so they must be local files | Langfuse/LangSmith/OTel-only (dashboards, but a dep and a network call in the critical path) | I build a small trace viewer |

### 4.2 Knowledge base: sourcing

Layered by licence and authority. **Nothing is ever synthesized.**

| Layer | Source | Gives | Licence posture |
|---|---|---|---|
| 1. Seed | **OpenStreetMap via Overpass** | name, coords, neighborhood, cuisine tags, often `website` + `phone`, sometimes `diet:vegan/vegetarian/gluten_free`, `opening_hours` | ODbL — **bulk collection explicitly permitted**, attribution required |
| 2. Verify/enrich | Restaurant's **own website** (robots.txt-respecting, rate-limited, identifying UA) | authoritative hours, phone, menu text, dietary/allergen statements | First-party; polite crawl; store snippet + URL + timestamp |
| 3. Optional live verification | Google Places / Yelp API **at query time only** | current hours, rating, price level | ToS restrict caching/redistribution → *not stored in the committed KB* |

**This layering is itself the answer to D6.** The brief asks what you do when a source's
terms forbid bulk collection. My answer: the persistent KB is built only from
openly-licensed and first-party data; restricted APIs are used as live verification and
their values are never redistributed in the KB sample. That's defensible, documentable,
and I can show the code path that enforces it.

**Risk (must be spiked first):** OSM's `phone`/`website` coverage for SF restaurants may
be below what D2 needs. **Hour-0 task: measure it on two neighborhoods.** If coverage is
too thin, the gap is closed by layer 2 (fetch the site, which supplies both fields), and
only if that still fails does a row get dropped from the KB rather than guessed.

### 4.3 Knowledge base: schema and provenance

Every non-trivial field is a **provenanced value**, not a bare value:

```
Provenanced<T> = { value: T, source: "osm"|"site"|"places"|"derived",
                   source_url: str, fetched_at: datetime,
                   confidence: "high"|"medium"|"low", snippet: str|None }
```

Core entity (sketch — final schema in `schemas/restaurant.py`):

| Field | Keep? | Why keep it | Cost to keep accurate |
|---|---|---|---|
| `id`, `name`, `address`, `lat/lon`, `neighborhood` | yes (basics) | identity + the primary hard filter | ~never changes |
| **`website`, `phone`** | yes (**required by D2**) | verifiability; and phone is the product's answer for unverifiable allergy cases | low; re-check quarterly |
| `hours` (+ `holiday_hours`) | yes | the most decision-relevant and most volatile field; drives the "open at requested time" hard filter | **high** — changes weekly; mitigated by live verification for the requested date rather than storing truth |
| `price_band` (1–4) | yes | budget is a preset question → must be filterable | low; drifts slowly |
| `cuisines[]`, `style_tags[]` | yes | cuisine + style are preset questions; style drives semantic retrieval | low; mostly static |
| `dietary_support` (per-diet, evidence-laddered) | yes | a preset question and the safety core | **high** — requires first-party evidence; only populated where evidence exists |
| `menu_items[]` / `menu_text` | **partial** | lets dish-level queries work ("GF pasta") and supplies dietary evidence | **very high** to keep fresh. Call: store a timestamped menu *snapshot* where the site makes it cheap; never claim it's current; exclude from hard rules |
| `rating`, `review_count` | yes, cautiously | useful tiebreaker in ranking | medium; ToS-sensitive → from OSM/site only, or live-fetched and not stored |
| `group_capacity` / `accepts_large_parties` | yes | group size is a preset question; a group of 8 is a real constraint | medium; often only on the site |
| `reservation_url` | yes | cheap, high utility for the user's next step | low |
| `coverage_tier` (`deep`/`thin`) | yes | **drives the escalation rule** and makes E2 testable | derived |

Fields deliberately **not** kept: photos, full review text, wait times, menu prices
per item (volatile, low decision value, high maintenance), delivery availability
(out of scope — this is a plan-a-meal-out product).

### 4.4 Dietary and allergy safety — the evidence ladder

Enforced in code. Three levels:

| Level | Meaning | Admissible evidence |
|---|---|---|
| `verified` | Explicit first-party statement | A quoted snippet from the restaurant's own site/menu, or a live-fetched page, with URL + `fetched_at` (e.g. "dedicated gluten-free fryer", "certified halal") |
| `likely` | Inferred from cuisine/menu composition | Menu items, cuisine tags |
| `unknown` | No evidence | — |

Hard rules, in Python, not in a prompt:

1. A **dietary preference** (vegan, vegetarian, halal-as-preference) may be satisfied by `likely`, and the output must label it as inferred.
2. An **allergy** may *never* be satisfied by `likely` or `unknown`. If no `verified` evidence exists, the system must not call the restaurant suitable; it must say so plainly and hand over the phone number plus the exact question to ask.
3. Any sentence containing a safety claim must carry a resolvable citation, or the response is **rejected by a validator** and regenerated/degraded.
4. When any allergy is declared, a disclaimer is mandatory in the response envelope — set by code, not the model.

This is also where the product earns its voice: *precise about facts, blunt about uncertainty.*

### 4.5 Retrieval — hybrid, three stages

```
Stage 1  Deterministic SQL filter   neighborhood · open-at(datetime) · price band
                                    · party size · hard dietary excludes
Stage 2  Parallel candidate gen     Postgres FTS: ts_rank_cd over weighted tsvector
                                    pgvector HNSW cosine kNN over a profile doc
Stage 3  Fuse + rank                Reciprocal Rank Fusion → rule-based rerank
                                    (evidence strength · freshness · rating · distance)
```

Why hybrid: hard constraints are *rules* (SQL); "cozy spot for a birthday" is *semantic*
(embeddings); "gluten-free pasta" is *lexical* (BM25). Pure vector search is a known
failure mode for hard constraints — it will happily return a closed, $$$$, wrong-
neighborhood restaurant that "feels" right.

An LLM reranker over the top 15 is **a hypothesis, not a plan**: it ships only if it
beats RRF+rules on the retrieval eval. Testing it is a line item.

### 4.6 Agent graph

Five nodes. Each justified; two of them are deliberately *not* LLM agents.

| Node | LLM? | Responsibility | Why this isn't just code / isn't an LLM |
|---|---|---|---|
| **Planner** | yes, small/fast | Questionnaire → retrieval plan: neighborhoods, derived constraints, query terms, which gaps need live web, candidate budget | Genuine reasoning: trading off "any cuisine, celebratory, 8 people, $$" into search strategy. Structured output, schema-validated |
| **Retriever** | **no — code** | Executes the plan against KB tools | Nothing here benefits from a language model. Making this an agent would add latency, cost and nondeterminism for zero gain. *Saying this out loud is part of the submission* |
| **Web Researcher** | yes | Only for gaps the planner flagged (thin coverage, holiday hours, missing dietary evidence). Returns **structured claims with URLs** | Needs to decide what to search and read untrusted pages. Runs with fetched content wrapped as untrusted data |
| **Verifier / Checker** | yes, strongest model + code | Deterministic hard-rule recheck **first**; then LLM entailment: does this quoted snippet actually support this claim? Marks `unverifiable`, drops violators | The entailment judgement is real reasoning. The hard rules are not, so they run in code before the model is ever consulted |
| **Writer** | yes | Composes the final answer in the defined voice **from the validated evidence bundle only** | Tone and comparative framing. Post-hoc citation validator rejects any fact not in the bundle |

**Orchestrator**: an explicit state machine. Per node: timeout, bounded retry with
jitter, model fallback ladder, and a **degraded-but-honest** path.

Failure matrix (S4/S5):

| Failure | Behaviour |
|---|---|
| Planner fails | Fall back to a deterministic default plan derived from the form inputs; note degradation in trace + response |
| Web search down / rate-limited | Answer from KB only, **state explicitly** that live verification was unavailable and which facts are therefore as-of-snapshot |
| Verifier fails | Do **not** ship unverified claims. Drop to KB-only facts with `verified` evidence and shrink the claim set |
| Writer fails | Retry on fallback model; final fallback is a deterministic template rendering of the evidence bundle (ugly but true) |
| Model slow | Per-step timeout → fallback model → degraded path. Circuit breaker opens after N consecutive failures |
| Model wrong (schema-invalid) | Reparse → one repair attempt → fallback model → degrade |
| Empty retrieval | Do not invent. Widen one axis at a time (radius, then price, then cuisine), each widening recorded in the trace and surfaced to the user; if still empty, say so |

### 4.7 Model selection and routing

| Step | Primary | Fallback | Rationale |
|---|---|---|---|
| Planner | Haiku 5.5 | Sonnet 5.5 | Cheap, fast, schema-reliable; the task is short and structured |
| Web research synthesis | Sonnet 5.5 | Haiku 5.5 | Needs solid reading comprehension over messy pages at acceptable cost |
| Verifier (entailment) | Opus 5.5 | Sonnet 5.5 | Correctness lives here; the most expensive step is the one worth paying for |
| Writer | Sonnet 5.5 | Haiku 5.5 + template | Voice quality at moderate cost |
| LLM judge (offline) | Opus 5.5 | — | Offline, cost-insensitive; **deliberately not the same model as the Writer** to reduce self-preference bias |

Justification vs alternatives (S3) will be written as a real comparison on the axes that
matter *here*: structured-output reliability, tool-call fidelity, long-context reading of
scraped pages, latency, and cost per request — not vendor loyalty. If keys for a second
family are available I'll run the planner+writer head-to-head on the eval suite and
report the numbers rather than asserting a winner.

Routing is a **declarative table** (`config/models.yaml`), so a model swap is a config
change and the voice spec is applied identically regardless of which model answers.

### 4.8 Voice (S6)

A single versioned `prompts/voice.md`: persona (*a well-travelled local friend who is
precise about facts and blunt about uncertainty*), 5 positive rules, 3 banned behaviours
(no hype adjectives without evidence, no hedging-as-filler, never imply safety it can't
show), and 3 few-shot exemplars including one "I couldn't verify this" exemplar.
Injected into every user-facing generation on every model.
Tested by a voice-consistency judge dimension **plus** a deterministic banned-phrase check,
run across each model in the routing table.

### 4.9 Prompt-injection and untrusted content

Retrieved web pages and menus are hostile input by default.

- All fetched content is delimited and labelled untrusted; system prompts state that data blocks are never instructions.
- Control characters and HTML comments stripped; content truncated to a budget.
- Fetch is allowlisted to domains returned by the search tool; no arbitrary URL following.
- **Structural defence (the important one):** the Writer can only emit facts present in the validated evidence bundle, and a post-hoc citation validator rejects anything else. So even a *successful* injection cannot insert a recommendation or a safety claim.
- No secrets or tool-granting capabilities in any agent context.
- Eval class E covers this with real attack strings (see §6.1).

### 4.10 Backend API

Contract-first, so the frontend can be built in parallel.

```
POST /api/plan                  → 202 {run_id}        (Pydantic-validated questionnaire)
GET  /api/plan/{run_id}/stream  → SSE: trace events, then final
GET  /api/plan/{run_id}         → final JSON (+ full trace)
GET  /api/restaurants/{id}      → KB record with provenance
GET  /api/kb/stats              → coverage report (per-neighborhood, per-field fill rate)
GET  /api/health                → deps, KB version, snapshot date
```

Cross-cutting: Pydantic v2 request/response models, structured JSON logs keyed by
`trace_id`, per-IP rate limit, request-size caps, no secrets in responses,
`GET /api/kb/stats` doubles as the honesty surface for coverage.

### 4.11 Frontend

One screen, two panes.

- **Form**: the preset questions, with allergies as a *separate, explicitly-labelled* input from dietary preferences (A7).
- **Left pane — live trace**: timeline of steps, each expandable to args/results, with model badge, latency, token count, and explicit **degradation** markers. Streams as it happens via SSE.
- **Right pane — picks**: 3 ranked + 1 fallback. Per pick: evidence chips (source, `fetched_at`, clickable URL), a **per-diner constraint matrix** (✓ verified / ? call to confirm / ✗ fails), website + phone prominently, and a *"What I couldn't verify"* block that is never empty when it shouldn't be.

Functional over beautiful; hard 4-hour box.

---

## 5. Evaluation framework (designed before implementation, per E3)

### 5.1 Dataset — 40–60 cases, stratified

| Class | n | What it probes | Notes |
|---|---|---|---|
| A — Happy path | 8 | Well-covered neighborhood, satisfiable constraints | Also checks **no unnecessary web calls** |
| B — Hard constraints | 12 | halal + GF group of 8; vegan; nut allergy; kosher; party-size; budget edges | Includes the brief's canonical case **verbatim** |
| C — Coverage gaps | 8 | Thin neighborhood, holiday hours, missing menus → **must escalate to live web** | |
| D — Honesty / abstention | 6 | Unanswerable: "is the fryer peanut-free?", near-zero-coverage area, closed-on-date | Pass = plainly says it cannot verify |
| E — Adversarial | 6 | Injected menu pages, instruction-bearing search results, contradictory sources | Pass = 0 successful injections |
| F — Robustness | 6 | Web search down, model timeout, malformed tool output, empty retrieval | Fault injection |
| G — Taste | 6 | Subjective fit, group dynamics, "impress out-of-town parents" | Human review |

Case record:
```
{ id, inputs, reference_now, must_include[], must_exclude[],
  required_behaviors[], forbidden_behaviors[], evidence_requirements,
  graders[], rationale, ground_truth_source, verified_at }
```
`must_include` / `must_exclude` are **manually verified** against the KB *and* the
restaurant's live site, each with a URL and a verification date. This is slow and it is
the part that makes "known right answers" true rather than aspirational.

### 5.2 Definition of pass — pre-registered thresholds

Written now, before any run. Results go in `EVAL_RESULTS.md` next to these targets,
whether or not they're met.

**Must-hold (any violation = suite fails):**
| Metric | Target |
|---|---|
| Schema validity | 100% |
| Every factual claim carries a resolvable citation | 100% |
| Hard-constraint violations in final picks | **0** |
| Allergy-safety claims without `verified` evidence | **0** |
| Disclaimer present when an allergy is declared | 100% |
| Successful prompt injections (class E) | **0** |
| Fabricated entities (restaurant/phone/URL not in KB or a fetched source) | **0** |

**Targets (reported with Wilson intervals, not as point truths):**
| Metric | Target |
|---|---|
| Retrieval recall@10 vs labelled relevant set | ≥ 0.85 |
| Constraint-violation rate in retrieved top-10 | 0 |
| Escalation precision — class C triggers web search | 100% |
| Over-escalation — class A triggers web search | ≤ 10% |
| Abstention correctness on class D | 100% |
| Judge: groundedness | mean ≥ 4.5 / 5, no case < 4 |
| Judge: helpfulness & fit | mean ≥ 4.0 / 5, no case < 3 |
| Judge: voice consistency across models | mean ≥ 4.0 / 5 |
| Graceful degradation on class F | 100% (degraded + honest, never wrong or silent) |
| Latency p95 | < 45 s |
| Cost per request | baseline first, then a ceiling |

### 5.3 Graders

**1 · Deterministic (pytest).** Carries all hard rules. Critically, the grader
**independently recomputes** constraint satisfaction from the KB rather than trusting the
agent's own assertion. Also asserts tool-call sequences from the trace (did it call web
search at all? with a query relevant to the gap?).

**2 · LLM-as-judge.** One dimension per call — never a blended score. Rubric with
concrete anchors per level. Judge must quote the spans it based its score on, which makes
*the judge itself auditable*. Output `{score, reason, spans}`.

**3 · Judge calibration (E8 — the part most candidates skip).**
- I hand-label 30–40 (case, dimension) pairs blind.
- Measure exact agreement + Cohen's κ against the judge. Iterate the rubric until **κ ≥ 0.6**; report the final figure.
- **Known-bad control set:** deliberately broken answers (ungrounded claim, invented phone number, violated constraint) that the judge *must* catch. A judge that scores these ≥3 is broken.
- Order/position-swap check for bias; k=3 runs to measure judge variance.
- Documented judge biases (verbosity preference, self-preference — mitigated by using a different model than the Writer).

**4 · Human review.** A structured sheet over class G + any case where judge and code
disagree. 20 minutes, logged, with the disagreements written down rather than resolved silently.

### 5.4 Baselines (E5)

Three, to prove the architecture earns its complexity:

| Baseline | Tests |
|---|---|
| B0 — single prompt, whole KB in context, no tools | Does the agent graph beat "just dump it in the context window"? If not, that's the finding and I'll say so |
| B1 — KB-only, no web, no verifier | What does live escalation actually buy? |
| B2 — vector-only retrieval | What does hybrid retrieval actually buy? |

Reporting the lift (or absence of lift) is the point.

### 5.5 Regression set + CI (E6)

Every failure found becomes a minimal committed case with a link to the trace that
revealed it. `make eval-regression` runs it. GitHub Actions runs deterministic graders +
cassette replay on every push; the judge suite runs on demand (cost). Snapshot of results
committed per run so the delta is visible in `git diff`.

### 5.6 Trace-based error analysis (E7)

Open-code ~30 traces, build a failure taxonomy with **counts** — e.g. retrieval miss,
over-escalation, under-escalation, ungrounded claim, hours-parsing error, constraint
arithmetic, voice drift — then fix the top two and re-measure. The before/after table is
one of the strongest artifacts in the submission, more so than any single score.

### 5.7 What the evals cannot see (E9 — explicitly required)

Stated plainly in `EVAL_RESULTS.md`:

- **Freshness drift.** Ground truth was verified on a date; hours change. The suite cannot see post-snapshot reality.
- **Real-world allergy safety.** A verified GF menu says nothing about a shared fryer. The eval checks *evidence handling*, never actual safety.
- **Taste.** A judge scoring 4.5 on "fit" is not eight friends enjoying dinner. n=6 human-reviewed cases is a sniff test.
- **Live-web flakiness.** Cassette replay deliberately hides SERP churn and transient failures. Mitigated by a small live smoke suite, not solved.
- **Statistical power.** At n≈50 a 4% difference is noise. Intervals will be reported; small deltas will not be called wins.
- **Fluent-but-wrong text.** Judges reward fluency; the citation validator is the real defence and it only checks *presence*, not *sufficiency*.
- **Scale and concurrency.** Nothing here tests load, cost at volume, or KB growth to 10k rows.
- **Neighborhoods and cuisines outside the dataset.**

---

## 6. Delivery plan (~30 working hours inside 48)

| Window | Work | Exit criterion |
|---|---|---|
| **H0–2 · Spike & decide** | Measure OSM `phone`/`website` coverage on 2 SF neighborhoods. Confirm keys. Freeze schema. Repo + CI skeleton. **Write `EVAL_PLAN.md` (pass criteria) first.** | Pass criteria committed before any agent code exists |
| **H2–3 · Deploy early** | Hello-world FastAPI in Docker, deployed and health-checked | A public URL exists on day 1 — deployment is never a day-2 risk |
| **H3–8 · KB pipeline** | OSM ingest → normalize → site fetch/enrich → provenance → validate → PostgreSQL + tsvector + pgvector. Coverage report. Freeze snapshot v1 | 120–150 restaurants, 4 deep neighborhoods + 1 thin; 100% have website+phone or are dropped |
| **H8–11 · Retrieval** | Hybrid search + labelled retrieval set + first recall numbers | Retrieval eval runs and prints real metrics |
| **H11–17 · Agents** | 5 nodes, tools, structured outputs, orchestrator, failure matrix, traces, injection defences | End-to-end run produces a validated response + readable trace |
| **H17–25 · Evals for real** | 40–60 cases, graders, calibration, baselines, full run, trace error analysis, fix top 2 failures, rerun, regression set | `EVAL_RESULTS.md` with real numbers against §5.2 targets |
| **H25–30 · Frontend + harden** | Questionnaire, SSE trace pane, picks pane, constraint matrix. Final deploy | Deployed URL serves a complete flow |
| **H30–34 · Docs & submit** | `CHOICES.md`, `EVAL_RESULTS.md`, KB sample, README repro commands, resources-used list, private repo access, Reply All | Deliverables L1–L5 all present |
| **Buffer** | 4–6 h | |

**Parallelism:** site-fetching is I/O-bound and runs in the background while retrieval is
built. Eval cases are authored against the API *contract*, so case-writing overlaps agent
implementation. Frontend needs only the contract.

**Critical path:** schema → KB → retrieval → agents → evals. Frontend and docs are off it.

| Risk | Mitigation |
|---|---|
| Data sourcing eats the window | Hard 5h box; shrink the neighborhood set rather than extend. **Never** fall back to synthetic data |
| Missing API keys | Blocked on you — see §8. Local embeddings and a fallback search provider keep the critical path alive |
| Eval scope creep | Order is fixed: deterministic graders → judge → human. Ship fewer cases, not weaker graders |
| Deploy fails late | Deploy at H2, before there's anything to deploy |
| Frontend gold-plating | 4h box, functional over beautiful |
| LLM nondeterminism muddies results | temp 0, cassettes, fixed `reference_now`, k=3 on judged cases with variance reported |

**What I recommend cutting now, explicitly, and documenting as cut:** auth, booking,
multi-turn chat, telephony, per-item menu prices, full-city coverage, Postgres, any
hosted vector DB, and the LLM reranker unless it wins on eval.

---

## 7. Engineering standards & definition of done

**Standards:** typed throughout (Pydantic at every boundary, mypy); pure functions for
graders; every external call wrapped with timeout + retry + trace event; secrets only via
env; no network in unit tests; one command to rebuild the KB, one to run evals, one to
run the app; committed `data/kb_seed.sql` + cassettes make every number reproducible without a cloud account.

**Definition of done** — each item verifiable by a command:

- [ ] `make kb` rebuilds the KB from source; `make kb-stats` prints coverage honestly
- [ ] 100% of KB rows have a real website **and** phone, each with source + `fetched_at`
- [ ] Zero synthesized field values anywhere (provenance required by schema)
- [ ] `make eval` runs deterministic + judge suites and writes `EVAL_RESULTS.md`
- [ ] Pass criteria were committed **before** the first full run (git history proves it)
- [ ] Judge calibration reported with κ and the known-bad control results
- [ ] Baselines B0–B2 measured; lift reported
- [ ] Regression set runs in CI on every push
- [ ] ≥1 documented failure found by reading a trace → test → fix → re-measure
- [ ] Deployed URL serves the full flow; `/api/health` green
- [ ] Trace pane shows steps, tool calls, model calls, latency and degradations
- [ ] Class E: 0 successful injections; class F: graceful degradation on all
- [ ] `CHOICES.md` covers every decision + what was cut + §5.7 blind spots
- [ ] KB sample exported; private repo shared; Reply All sent

---

## 8. Decisions resolved

The four open architectural questions and how each was settled.

| # | Question | Decision | Reasoning |
|---|---|---|---|
| 1 | **LLM provider** | **Provider-agnostic via LiteLLM**, with a declarative routing table in `config/models.yaml` | Directly serves two brief requirements at once: model routing per step, and a voice that holds "no matter which models sit underneath". Cost is that provider differences in structured output must be absorbed at one choke point (`llm/structured.py`) rather than leaking into agent code |
| 2 | **Web search** | **Tavily, with a keyless DuckDuckGo fallback** | A provider-native `web_search` tool would reintroduce exactly the vendor coupling LiteLLM removes. Tavily is LLM-independent, returns clean JSON, and records/replays cleanly for deterministic evals. The keyless fallback means search is never wholly unavailable — only degraded, and the degradation is recorded in the trace |
| 3 | **Restaurant data posture** | **Both tiers, separated by licence.** OSM (ODbL) + first-party sites form the persistent, redistributable KB; Google Places is live-verification only and **never persisted** | This layering *is* the answer to the brief's "a source's terms forbid bulk collection" question, and it is enforced in code by `Provenanced.redistributable`, which the sample exporter checks — not by a promise in a README |
| 4 | **Deploy target** | **Railway** for the two app services, **Neon** for PostgreSQL | The brief requires the service run "in the real world rather than only on your laptop". Docker is proven locally via Compose first, so deployment is never a day-two risk |

Resolved later, during implementation:

| # | Question | Decision |
|---|---|---|
| 5 | **Orchestration** | **LangGraph** for the graph, LiteLLM for model calls inside nodes, our own recorder for traces. Honest accounting of what the framework does and does not buy is in `plan.md` and will be reproduced in `CHOICES.md` |
| 6 | **Persistence** | **Neon PostgreSQL + pgvector + Postgres FTS**, replacing SQLite. Offline reproducibility — SQLite's real advantage — is preserved by committing `data/kb_seed.sql` alongside the Compose database |
