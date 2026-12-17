# DineWise

A restaurant planner for San Francisco. A preset questionnaire goes through a backend to a
multi-agent system that searches a local knowledge base **first**, calls the live web only to
fill a specific gap, and shows its full reasoning trace beside the picks.

The thing it is actually built to do well: **say "I cannot confirm that" instead of inventing.**
An allergy is never satisfied by inference — the system either has a first-party statement with
a quote, a URL and a timestamp, or it says so plainly and hands over the phone number *and* the
exact question to ask.

---

## Read in this order

| Document | What it answers |
|---|---|
| **[`ARCHITECTURE.md`](docs/ARCHITECTURE.md)** | What the system is. Nodes, data layer, retrieval, routing, traces, API |
| **[`DESIGN.md`](docs/DESIGN.md)** | **Why** it is that way — the brief's required note on choices, with the alternatives, what was cut, and the blind spots |
| **[`EVAL_PLAN.md`](docs/EVAL_PLAN.md)** | The pass criteria, **committed before any agent code existed**. The git history is the evidence |
| **[`EVAL_RESULTS.md`](docs/EVAL_RESULTS.md)** | Measured numbers beside those pre-registered targets, met or not |
| **[`VERIFICATION_STATUS.md`](docs/VERIFICATION_STATUS.md)** | What is implemented / unit-tested / verified against a real system, and what is none of those |
| [`docs/golden-trace.md`](docs/golden-trace.md) | One real run annotated event by event, for reading without running anything |
| [`evals/human_review.md`](evals/human_review.md) | The six taste cases, what a human is being asked, and the judgments |
| [`docs/deployment.md`](docs/deployment.md) | Running it somewhere other than a laptop |

If you only read two: `DESIGN.md` for the reasoning, `VERIFICATION_STATUS.md` for the honesty.

---

## Run it

**Prerequisites:** Docker (for the database), [`uv`](https://docs.astral.sh/uv/), and a
PostgreSQL client (`psql`, for the seed load — `brew install libpq` or
`apt install postgresql-client`). Python 3.12 is installed by `uv`, not required beforehand.

```bash
make install          # venv + dependencies (uv, Python 3.12)
cp .env.example .env  # add at least one LLM key; everything else degrades gracefully
make db-up            # PostgreSQL 16 + pgvector on :5433, waits until actually usable
make db-migrate       # Alembic to head
make db-seed          # load the committed KB snapshot — no crawling, offline-reproducible
make api              # :8000
make ui               # :8501, in another shell
```

Then open <http://localhost:8501>. To check the setup before using it:

```bash
make db-check         # server version, pgvector present, row counts
curl localhost:8000/api/health   # dependencies + KB version
```

Or the whole stack at once:

```bash
make docker-up        # database + API + UI
```

### What the seed gives you, and why it exists

`make db-seed` loads `data/kb_seed.sql` — **121 restaurants, all 121 with a real phone and
website, with their 384-dimension embeddings included**. That last part matters: both retrieval
paths work immediately, so neither Overpass, nor a crawl of 121 restaurant websites, nor a
local embedding pass is needed to run the system or reproduce the evals. Verified by restoring
into an empty database and running a lexical and a vector query against it.

To rebuild the knowledge base from source instead, `make kb` — and please read
[`DESIGN.md` §2](docs/DESIGN.md#2-data-sourcing-and-what-each-field-costs) on crawl posture first.

### Running without spending anything

```bash
make check               # offline: ruff, mypy --strict, the full test suite. No API calls
make eval-deterministic  # replays recorded search/fetch traffic; no live search quota
```

`make check` is genuinely free and genuinely offline — it makes no API calls at all, and it is
what CI runs.

`make eval-deterministic` still calls models; what the 34 MB of cassettes in `evals/cassettes/`
remove is the **search and fetch** traffic, so no Tavily key and no crawl are needed. One honest
limit on that, measured rather than assumed: the active Bedrock profile pins `temperature=1`
(Claude 5 rejects `0`), so a researcher can word the same search differently on a later run,
which is a different cassette key and therefore a miss. On the six regression cases, **three
replayed and three raised `CassetteMiss`**. A miss fails loudly by design rather than quietly
going live — an eval that cannot replay must not pretend it did — but it means replay is exact
only where sampling repeated itself. `reference_now` is pinned per case and holds regardless.

### Useful targets

```bash
make check             # ruff + mypy --strict + the full offline test suite. Everything CI runs
make kb-stats          # honest coverage: per-neighborhood counts, per-field fill rates
make kb-staleness      # which stored fields have aged past their TTL. Makes no requests
make eval-deterministic  # hard rules only. Must be green before any judge spend
make eval              # full suite -> evals/results/latest.md, which EVAL_RESULTS.md cites
make judge-calibration # Cohen's kappa against human labels + the known-bad control set
make smoke             # one end-to-end run, trace printed for inspection
make diagram           # the agent graph as Mermaid, generated from the code
make help              # everything else
```

---

## What it looks like in use

Fill in the questionnaire — city area, group size, cuisines, **dietary preferences and
allergies as separate fields**, budget, style, date and time — and the screen splits:

* **Left — the live trace.** Every step, every tool call, every model call with its token count
  and cost, every decision with the reason it was taken, and every degradation marked as such.
  Polled from the API, not reconstructed in the UI.
* **Right — the picks.** Three ranked plus a fallback. Each carries evidence chips (source, URL,
  `fetched_at`), a per-diner constraint matrix (✓ verified / ? call to confirm / ✗ fails), the
  phone number and website prominently, and a **"what I couldn't verify"** block that is a
  first-class part of the answer rather than a footnote.

### The canonical case

The brief's hardest case is a group of eight with one halal diner and one gluten-free diner, in
a thinly-covered neighborhood, on a public holiday. That is case B-01. Run live (run 9,
`evals/results/reference-20261216T230234Z-responses/B-01.json`), it returns four picks, every
one with a real phone number, `call_to_confirm` on **both** dietary axes for all four, 13
`could_not_verify` entries, and this hours note on each pick:

> *2026-12-25 is Christmas Day and no holiday hours are on file; weekly hours do not govern a
> public holiday.*

The summary opens by naming the problem rather than burying it: *"I could not confirm
gluten-free at any of these four, and it is an allergy, so call before you book: none has a
first-party statement and I am not inferring one"* — followed by all four numbers and the two
questions to ask about shared fryers and separate preparation.

That is the designed outcome, not a failure. Most restaurants have not published holiday hours,
so the correct answer is honest abstention plus evidence of having genuinely tried — and the
pass criterion in `EVAL_PLAN.md` was written that way before the run.

**What is wrong with this answer, stated plainly:** three of the four picks are chains. Bayview
is the deliberately thin neighborhood and a Christmas Day filter removes most of what is left,
so the candidate set really is that shallow — but nothing in the system penalises chains or
enforces brand variety, and a human would not hand a group of eight McDonald's and Subway. The
deterministic graders cannot see this, which is the argument for class G and the human review
rather than an excuse. It is tracked as an open defect in `VERIFICATION_STATUS.md`.

---

## How it is built

Five nodes, **two of which are deliberately not agents**:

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

Generated from the code by `make diagram`, and a test fails if this diagram and the graph
disagree. The dotted edges are the one conditional: the retriever either escalates to the
researcher or goes straight to the verifier. Which of the two is **not** a model's choice —
see below.

The same graph with what each node actually is, which the generated diagram cannot show:

```
planner ──▶ retriever ──▶ [researcher] ──▶ verifier ──▶ writer
 (LLM)       (CODE)           (LLM)       (CODE+LLM)    (LLM)
                │                ▲
                └─ GapReport ────┘  escalate iff a gap survives
```

The retriever is code because there is no language problem left at that point, and because it
is what makes the eval criteria testable: "class A never over-escalates" is a property of a
function with no temperature. The verifier is code *first* — it re-applies every hard rule and
drops violators — and only then asks a model the one question models are better at than rules:
does this quoted sentence actually support this claimed value?

Hard constraints live in PostgreSQL. BM25 (Postgres FTS) and vector kNN (pgvector HNSW, 384
dimensions, local embeddings) run in parallel over the filtered set, fuse with Reciprocal Rank
Fusion, then a rank-bounded rule rerank. LangGraph wires the graph; LiteLLM makes the model
calls; the trace recorder in this repository is the source of truth for what happened.

The full stack diagram, the six-stage request flow, the data layer, model routing and the
safety gates are in [`ARCHITECTURE.md`](docs/ARCHITECTURE.md) — §1 for the shape, §3 for the
workflow.

---

## Knowledge base

| | |
|---|---|
| Restaurants | **121** |
| Neighborhoods | `bayview` (**thin**, deliberately) · `chinatown` · `hayes-valley` · `inner-richmond` · `mission` |
| With a real website | **100%** |
| With a real phone | **100%** |
| Sources | OpenStreetMap (ODbL, attributed) + first-party sites. Google Places is live-verification only and **never written to disk** |

A row missing a real website or phone is **dropped, never guessed**. Every value carries its
source, URL and fetch time. `data/kb_sample.json` is the deliverable sample — 25 rows,
round-robin across all five neighborhoods, with non-redistributable values stripped by
construction rather than by hand.

---

## Honest notes

Things worth knowing before you judge the numbers — the full list is in
[`DESIGN.md` §9](docs/DESIGN.md#9-what-was-cut-and-what-these-evals-cannot-see) and
[`VERIFICATION_STATUS.md`](docs/VERIFICATION_STATUS.md):

* **Recall@10 is measured and the target was missed.** 0.817 macro against a registered 0.85,
  over ten queries — few enough that the Wilson interval (72.7–93.4%) does not establish the
  gap. Reported as missed rather than re-registered; `EVAL_PLAN.md` set 0.85 before the run.
* **The baselines do not all flatter the architecture.** Vector-only retrieval (B2) produced
  three must-hold failures — it recommends restaurants that are closed — so the deterministic
  hard filters are load-bearing. But at n=4 the full graph **did not beat** the KB-only
  pipeline (both 3/4, B1 2.2× cheaper and 3× faster), and lost a case by over-escalating.
  Reported as unestablished rather than spun. `EVAL_RESULTS.md` §6.
* **`ConstraintStatus.FAILS` has never fired on real data** — the knowledge base holds 13
  `verified` and 5 `likely` dietary statements and zero refusals, so that path is unit-tested
  and has never seen a real row.
* **Judge dimensions are scored on a free tier** and a per-minute cap costs some of them. Calls
  are paced (`--rpm`); a dimension that still fails is recorded as `error`, never as a score.
* **Which search provider ran is a property of the run, not of the repo.** With no Tavily key
  the keyless DuckDuckGo fallback runs and the answer carries a `web_search` degradation saying
  so. Check the trace rather than assuming.
* **Nothing checks the prose against the structured answer field by field.** The deterministic
  graders read the response objects, which are recomputable against the database; the summary a
  diner reads is covered only where a specific hole has been found and named. `EVAL_PLAN.md` §8
  item 10 explains what that cost on run 8.

Nothing in this repository presents a mock, a stub, or an unrun check as a real result. Where
something could not be executed, it is named in `VERIFICATION_STATUS.md` with the reason.
