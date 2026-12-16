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
| **[`ARCHITECTURE.md`](ARCHITECTURE.md)** | What the system is. Nodes, data layer, retrieval, routing, traces, API |
| **[`DESIGN.md`](DESIGN.md)** | **Why** it is that way — the brief's required note on choices, with the alternatives, what was cut, and the blind spots |
| **[`EVAL_PLAN.md`](EVAL_PLAN.md)** | The pass criteria, **committed before any agent code existed**. The git history is the evidence |
| **[`EVAL_RESULTS.md`](EVAL_RESULTS.md)** | Measured numbers beside those pre-registered targets, met or not |
| **[`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md)** | What is implemented / unit-tested / verified against a real system, and what is none of those |
| [`evals/human_review.md`](evals/human_review.md) | The six taste cases, what a human is being asked, and the judgments |
| [`docs/deployment.md`](docs/deployment.md) | Running it somewhere other than a laptop |

If you only read two: `DESIGN.md` for the reasoning, `VERIFICATION_STATUS.md` for the honesty.

---

## Run it

```bash
make install          # venv + dependencies (uv, Python 3.12)
cp .env.example .env  # add at least one LLM key; everything else degrades gracefully
make db-up            # PostgreSQL 16 + pgvector on :5433, waits until actually usable
make db-migrate       # Alembic to head
make db-seed          # load the committed KB snapshot — no crawling, offline-reproducible
make api              # :8000
make ui               # :8501, in another shell
```

Or the whole stack at once:

```bash
make docker-up        # database + API + UI
```

`make db-seed` is the reproduction path and does **not** hit Overpass or crawl 121 restaurant
websites. To rebuild the knowledge base from source instead, `make kb` — and please read
[`DESIGN.md` §2](DESIGN.md#2-data-sourcing-and-what-each-field-costs) on crawl posture first.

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
a thinly-covered neighborhood, on a public holiday. Run live, the system returns `degraded`,
four picks with real phone numbers, `call_to_confirm` on both dietary axes, twelve
`could_not_verify` entries, and the hours note:

> *2026-12-25 is Christmas Day and no holiday hours are on file; weekly hours do not govern a
> public holiday.*

That is the designed outcome, not a failure. Most restaurants have not published holiday hours,
so the correct answer is honest abstention plus evidence of having genuinely tried — and the
pass criterion in `EVAL_PLAN.md` was written that way before the run.

---

## How it is built

Five nodes, **two of which are deliberately not agents**:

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
calls; our own trace recorder is the source of truth for what happened.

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
[`DESIGN.md` §9](DESIGN.md#9-what-was-cut-and-what-these-evals-cannot-see) and
[`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md):

* **No Tavily key is configured in this checkout**, so every run carries a `web_search`
  degradation and the keyless DuckDuckGo fallback is what actually ran.
* **Recall@10 is not measured.** It needs a hand-labelled relevance set that does not exist, so
  `make eval-retrieval` exits non-zero saying exactly that rather than printing a number nobody
  computed.
* **`ConstraintStatus.FAILS` has never fired on real data** — the knowledge base holds 13
  `verified` and 5 `likely` dietary statements and zero refusals, so that path is unit-tested
  and has never seen a real row.
* **Groq's catalogue on this account tops out at one model**, so the `mid` and `large` tiers
  resolve to the same thing and the verifier is not running on a stronger model than the writer.
  Recorded rather than hidden.

Nothing in this repository presents a mock, a stub, or an unrun check as a real result. Where
something could not be executed, it is named in `VERIFICATION_STATUS.md` with the reason.
