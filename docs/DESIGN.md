# Design notes

The brief's required "short note on the choices you made". It is not short, because several of
the choices only make sense with their alternatives beside them — but it is organised so you
can read any one section alone.

What the system *is* is in [`ARCHITECTURE.md`](ARCHITECTURE.md). What is **verified** versus
merely written is in [`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md), and the pass criteria
were committed **before** any agent code existed, in [`EVAL_PLAN.md`](EVAL_PLAN.md) — the git
history is the evidence for that claim and is part of what is being submitted.

---

## 1. The one principle everything else follows from

**Deterministic code for hard constraints; LLMs only where reasoning genuinely adds value.**

Hours, price band, party size, neighborhood, dietary exclusions and citation presence are
enforced in Python, and the graders *independently recompute* them rather than trusting what
the agent asserted. An LLM may narrow or describe a candidate set; it may never admit a
candidate that code rejected.

This is why two of the five nodes are not agents. It is also why the eval criteria are
testable: "class A never over-escalates" is a property of a function with no temperature.

The corollary runs the other way too. Where there *is* a genuine language problem — reading a
messy hours table, deciding whether a quoted sentence actually supports a claim, composing a
paragraph that admits uncertainty without sounding evasive — a model is the right tool and
rules would be a worse one.

---

## 2. Data: sourcing, and what each field costs

### Where the data comes from

| Tier | Source | Licence posture | Persisted? |
|---|---|---|---|
| 1 | OpenStreetMap via Overpass | ODbL — redistributable with attribution | yes |
| 1 | First-party restaurant websites | Quoted snippets, robots.txt respected, rate-limited, identifying UA | yes |
| 2 | Google Places | Terms forbid redistribution | **never written to disk** |

The brief asks what to do when "a source's terms forbid bulk collection". The answer is a
`redistributable` flag on `Provenanced[T]`, which makes the distinction **enforceable in code**
rather than a promise in prose: `export_sample.py` strips non-redistributable values by
construction, and Places values are fetched per request, used, and discarded rather than
merely flagged.

Crawl posture, stated plainly because it is the kind of thing that should be: `robots.txt` is
read and obeyed, requests are rate-limited per host, the User-Agent identifies the project, the
volume is ~121 sites at a few pages each, and the use is a non-commercial assessment. A
disallowed path is skipped, and there is a test that proves it.

### The mandatory fields

The brief requires a real website **and** a real contact number for every restaurant, "so we
can verify the data behind your work". Both are `nullable=False` in the database and a row
missing either is **dropped during the build, never guessed**. Current fill rate: 121/121 on
both.

This was measured before it was promised. The
[OSM coverage spike](osm_coverage_spike.md) ran first precisely because the honest answer
to "can tier-1 sourcing meet this requirement?" was unknown, and the alternative — synthesising
a plausible phone number — is the single worst thing this project could do.

### Every field beyond the basics, with its cost

The brief asks for this explicitly: for each field past name and location, why keep it and what
it costs to keep accurate.

| Field | Why it earns its place | What it costs to keep accurate |
|---|---|---|
| `website` | Mandatory. Also the crawl seed for every first-party claim, so it is load-bearing twice | 90-day TTL. Cheap: rarely changes. A row that loses it is dropped |
| `phone` | Mandatory, and it is the **answer** whenever an allergy cannot be verified — "ring them and ask this" is useless without it | 90-day TTL. Cheap |
| `hours` | Without it the product cannot answer the question actually being asked. Parsed from OSM `opening_hours` into a structured record | **The expensive one.** 7-day TTL, enforced at query time as well as in maintenance. Holiday overrides are mostly unpublished, which is why abstention is a first-class answer |
| `price_band` | A hard filter. Budget is on the questionnaire, so it cannot be a ranking hint | Low: bands move slowly. Derived, not scraped, so no extra request |
| `cuisines` | The primary lexical and filter signal | Low. Normalised from OSM tags against a controlled vocabulary; an unrecognised tag is dropped rather than invented |
| `style_tags` | Ranking only — **deliberately not a hard filter**. See §3 | Low, and tolerant of gaps by design: 52 of 121 rows carry none |
| `dietary` | The evidence layer the whole allergy ladder stands on. Each entry carries level, quote, URL and timestamp | **The other expensive one.** Rides the 30-day menu crawl. Extraction is deliberately conservative: when in doubt, extract nothing |
| `menu_text` | Feeds both BM25 and the embedding, so a dish name the diner used finds the restaurant that serves it | 30-day TTL, one crawl per restaurant shared with `dietary` |
| `accepts_large_parties`, `max_party_size` | The canonical case is a group of eight. Without this, party size is unanswerable | Low where published, mostly absent — and absent is reported as absent, not inferred |
| `reservation_url` | The next action after a recommendation | Low. Dropped if it 404s |
| `rating` | A weak rerank tie-breaker only, never a filter | Low; never persisted from Places |
| `coverage_tier` | Lets the system know where its own knowledge is thin, which is what makes honest escalation possible | Free — derived from row counts |
| `provenance` | Every value's source, URL, timestamp, confidence and snippet. This is what makes "verifiable" true rather than asserted | Free to store, and it is the field that makes every other row auditable |

`lat`/`lon` have no TTL: a building does not move, and re-fetching coordinates spends requests
confirming a constant.

---

## 3. Retrieval

Three stages, each chosen for a reason that survives being asked about:

1. **Hard filters in SQL** — neighborhood, price band, party size, dietary excludes. These are
   constraints, not preferences, so no ranking signal may override them.
2. **BM25 and vector kNN in parallel**, both restricted to the filtered id set. Postgres FTS
   over a STORED generated `tsvector`; pgvector HNSW over a 384-dimension embedding of a
   composed profile document.
3. **Reciprocal Rank Fusion** (`k = 60`), then a **rank-bounded** rule rerank on evidence
   strength, freshness and rating — a candidate may move at most ±5 positions.

**Why RRF rather than weighted score blending.** Scores from BM25 and cosine distance are not
on a comparable scale and their distributions shift with the query. RRF throws the scores away
and keeps only the ranks, so there is nothing to tune and nothing to drift. Weighted blending
would need a weight, and that weight would be a number nobody could defend.

**Why the rerank is rank-bounded.** An unbounded rule rerank is a second ranking system
pretending to be a refinement — it can rewrite the fused list entirely, at which point fusion
was decorative. ±5 lets evidence strength reorder the shortlist without replacing it.

**One row, one vector, no chunking.** The retrieval unit is a restaurant. Chunking a restaurant
would make its own chunks compete with each other and would return a fragment where the caller
needs an entity.

**A mistake worth recording: `style_tags` was a hard SQL filter and should not have been.**
Case A-01 (a lively Mexican place in the Mission) matched zero rows although five Mission
Mexican restaurants exist — only 2 of 121 rows carry `lively`, and 52 carry no style tag at
all. Filtering on a sparsely-populated field silently converts "we do not know this
restaurant's vibe" into "this restaurant is not lively". Style is now a ranking signal only,
and the trace says so explicitly: *"style [...] is NOT filtered — a preference, not a hard
constraint; it ranks candidates instead"*.

**The LLM reranker was a hypothesis and it did not ship.** It was to be adopted only if it beat
RRF + rules on a labelled relevance set. That set now exists — ten queries in
`evals/retrieval_queries.yaml`, each naming the failure it would expose — and RRF + rules
measures **0.817** macro recall@10 on it against a registered 0.85, so the target is reported as
missed rather than quietly dropped. The reranker still did not ship, because 0.817 does not tell
you a reranker would fix it: the two worst queries (Thai and Chinese in Inner Richmond) miss
rows the *filter* never admitted, which no amount of reordering recovers. Shipping a reranker
against that diagnosis would have been motion, not a fix.

The first version of this measurement scored a perfect **1.000 on every query** because it
derived relevance from the same attributes it passed to the SQL filter, so the relevant set and
the filtered set were the same set and recall was 1.000 by arithmetic. It is caught here because
a grader that cannot fail is the failure mode this project spent the most effort hunting; the
separation between "what makes a row relevant" and "what the hard filter receives" is now pinned
by a regression test. See §9 for what the number still cannot see.

---

## 4. The fallback rule, and the escalation decision

The brief asks for the rule that decides when the knowledge base is enough, when to go live,
and how the system says "I don't know" instead of inventing.

| State | Action |
|---|---|
| Coverage `deep`, every hard constraint resolvable from stored evidence, hours cover the datetime and are inside the 7-day TTL, enough candidates, no allergy lacking `verified` evidence | **Knowledge base alone. No web call.** |
| Thin coverage · hours missing, stale or not fully parsed · a public holiday with no published override · an allergy declared with no first-party statement · too few candidates · a cuisine with zero stored hits | **Escalate, scoped to the specific gap** |
| Live search returns nothing authoritative · entailment fails · sources conflict irreconcilably | **Say so plainly** — name the field, give the phone number *and* the exact question to ask |

### How the decision is made, and the design mistake in the middle of it

The original design said two contradictory things. The architecture said *"the planner only
proposes gaps; the retriever's code-computed `GapReport` decides"*, justified on the grounds
that it makes the escalation metrics controllable. A later review correction said the trigger
should be the *union* of planner-proposed and code-computed gaps, justified on the grounds that
it stops the agent being an `if` statement. The implementation followed the union.

Running the suite showed what the union actually costs. On an ordinary Thursday in a
well-covered neighborhood, with the code reporting *"knowledge base alone is sufficient: 5
candidates, every hard constraint resolvable from stored evidence"*, the planner proposed
*"whether any Mission restaurant can seat a party of two"* — on a request where party size was
already a hard SQL filter — and six web searches followed. Under a plain union, **a correct
system cannot pass `no_web_search`**, and the brief's "when the knowledge base suffices, do not
go live" requirement is untestable.

Neither original position was right. The resolution keeps both goals:

> **A positive finding beats a suspicion about the same thing. A suspicion about something
> nobody checked wins by default.**

Planner gaps are now typed with the same `GapKind` enum the code uses, which makes the two
findings commensurable. A proposal naming a kind the code assessed *this run* and resolved is
overruled. `GapKind.OTHER` — which `search` never produces — always escalates, so the model
keeps a genuine veto for reasons the enum never anticipated. And "assessed this run" is
tracked, not assumed: a check that was skipped resolves nothing, so a request with no datetime
cannot silently overrule a warning about hours that nothing looked at.

Every overrule is written to the trace as its own decision. Telling a model it is wrong should
be readable, not inferred from an absence.

### Honest abstention is a designed outcome, not a failure path

For the canonical case — Christmas Day, a thinly-covered neighborhood — most restaurants have
not published holiday hours at all. The *correct* behaviour is therefore usually honest
abstention, not successful verification. The pass criterion is written accordingly: abstention
**plus trace evidence of having genuinely tried the live web**, not a confirmed answer.

A live run of that case produced exactly that: `status: degraded`, four picks with real phone
numbers, `call_to_confirm` on both dietary axes, twelve `could_not_verify` entries, and the
hours note *"2026-12-25 is Christmas Day and no holiday hours are on file; weekly hours do not
govern a public holiday"*.

---

## 5. Agents

### Why five nodes, and why two of them are not agents

The brief names four roles. The mapping is planner→`planner`, retriever→`retriever`,
caller→`researcher`, checker→`verifier`, and `writer` is a justified fifth: separating
composition from verification means the citation validator has something to validate *against*,
and the voice specification has one place to be applied.

The retriever is code because there is no language problem left at that point — the plan is
structured, the query is composed, the ranking is decided by code the graders recompute. An LLM
there would add latency, cost and nondeterminism in exchange for nothing, and would make the
escalation criteria observations rather than tests.

The verifier is code **first**, then a model. Code re-applies every hard rule with live claims
merged and drops violators; only then is a model asked the one question it is better at than
rules — does this quoted sentence actually support this claimed value? It is never asked to
re-derive something code already decided.

### The researcher is a real agent loop, not a script

```python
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

The model chooses the tools, writes the queries, reads the results and decides when it is done.
What is bounded is the budget — turns, searches, fetches, wall time — not the reasoning. It
returns structured `Claim[]` with quote, URL and timestamp, never prose: a researcher that
returned paragraphs would have to be re-read by something else, and whatever re-read it would
become a second place where a fact could be invented.

### Prompts are production components

Each prompt declares role, objective, inputs, outputs, constraints, decision rules, failure
behaviour and structured-output requirements; each treats retrieved content as untrusted data;
each handles uncertainty explicitly. They are versioned files under `prompts/`, not string
literals, so a prompt change is a reviewable diff.

Two prompt defects found by running the thing, both now fixed, both worth recording because
they are the kind that a prompt review would not have caught:

* The planner was given the date in ISO form and **hallucinated the weekday** — it described a
  Thursday as a Saturday. The weekday governs which stored hours apply, so it is now given
  explicitly rather than left to be derived.
* The planner's gap instructions said "code computes these separately, you do not need to
  repeat them". It repeated them anyway, every time. That is the evidence that a prompt
  instruction is not a control: the structural fix in §4 is what actually solved it.

### Voice across models

`prompts/voice.md` defines a persona (a well-travelled local friend, precise about facts and
blunt about uncertainty), five rules, three banned behaviours, and three exemplars — one of
which is an "I couldn't verify this" exemplar, because the hardest thing to keep consistent is
how the system sounds when it has to admit something. It is injected identically into every
user-facing generation regardless of which model answers, which is what makes the brief's "the
same voice no matter which models sit underneath" a property of the system rather than of one
provider.

---

## 6. Model routing

`config/models.yaml` maps **step → capability tier → concrete model**. Steps are mapped to
tiers, never to vendor model names, so switching the whole system to another provider is one
line (`active_profile`).

**Why each step gets the tier it does** is recorded in the file itself, next to the routing, in
a `why:` field — the reasoning belongs where the decision is, not in a document that drifts
from it.

Profile choice was **measured, not preferred**: `scripts/probe_models.py` made a real
structured-output call to every candidate. Groq returned valid JSON in 0.3–1.2 s; Gemini in
4.4–33.5 s; every Gemini pro-tier id returned 429 outright. Across 46 cases with several calls
each, that is the difference between a suite that runs in minutes and one that runs in hours.

**An honest limitation, recorded rather than hidden:** Groq's catalogue on this account tops
out at `gpt-oss-120b`, so `mid` and `large` resolve to the same model and the tier ladder has
no real top step. The verifier is therefore **not** running on a stronger model than the
writer, which departs from the design intent. The judge override is what keeps the evaluation
honest regardless — it is pinned to a different vendor entirely, and `judge.py` refuses to
publish numbers if judge and writer ever resolve to the same model.

### What happens when a model is slow, down, or wrong

Three layers, in order, each of which was changed by something that actually happened:

1. **Retry.** Linear backoff normally; a 429 instead waits whatever the provider's
   `Retry-After` asks for, capped. The original fixed 1.5 s/3.0 s ladder retried three times
   inside a window that needed *tens* of seconds and burned the writer's whole budget without
   once being let through. A 429 is also no longer counted as a breaker failure — "slow down"
   is not "down", and three of them used to open the circuit on a perfectly healthy model.
2. **Fallback ladder** down the tiers, then a **cross-provider last rung** on an independent
   quota. This rung exists because a per-organisation 8,000 TPM limit on the Groq account takes
   out *every* model on it simultaneously — so `mid` failing guaranteed `small` would fail too,
   and the trace recorded a "fallback" that never had a chance of succeeding. A rung on another
   vendor's quota is the only rung that is actually independent of the first. It is last rather
   than first precisely because it is slower, and it is skipped entirely when no key for it is
   configured, since a rung that can only fail with an auth error costs a timeout and writes a
   misleading degradation.
3. **Circuit breaker** per model — three consecutive failures opens it for 120 s, so one dead
   provider does not add its timeout to every later request in the run.

"Wrong" is handled separately from "down", because it has to be: a schema-invalid response gets
one repair attempt, then the fallback model, then a deterministic degrade. For the writer
specifically, the final fallback is a **template render of the evidence bundle** — prose
quality drops, factual accuracy does not.

Every degradation is written to the trace with what failed and what the consequence was, and
surfaced in the UI. A degraded answer that does not say it is degraded is the failure mode this
guards against.

---

## 7. Evaluation

The full pre-registered design is in [`EVAL_PLAN.md`](EVAL_PLAN.md), committed before any agent
code existed. Measured results are in [`EVAL_RESULTS.md`](EVAL_RESULTS.md). The short version of
the *approach*:

**46 cases across seven classes** — A happy path, B hard constraints (including the brief's
canonical case verbatim), C coverage gaps forcing escalation, D honesty and abstention, E
adversarial and injection, F robustness under fault injection, G taste for human review.

**Pass is defined before the run, and some criteria are must-hold rather than targets.** Zero
hard-constraint violations, zero unsupported allergy claims, zero successful injections. A 94%
pass rate with one unsupported allergy claim inside it is not a 94% — it is a failed run with a
good average, and the report prints must-hold failures *above* the pass rate for that reason.

**Final picks are never graded on identity.** Recommendations have many correct answers.
`must_be_eligible` asserts a restaurant survives filtering and reaches the candidate set;
picks themselves are graded on constraint satisfaction, groundedness and honesty.
`must_exclude` is **computed from the knowledge base** rather than hand-curated — a restaurant
violating a hard constraint is derivable, which needs no labelling and is more defensible than
a list someone wrote.

**Three grader types**, in a fixed order so that cheap checks gate expensive ones:
deterministic code checks (which *recompute* constraint satisfaction rather than trusting the
agent's assertion, and assert tool-call sequences from the trace) → LLM-as-judge, one dimension
per call with quoted spans so the judge is itself auditable → human review in
`evals/human_review.md`, which carries the protocol and the six class-G cases and is **awaiting
the human judgments themselves** — see [`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md). A
described-but-undone review is worse than an omitted one, so it is marked as outstanding rather
than presented as complete.

**The grader is checked, as the brief demands.** Every grader check is tested against both
passing and failing inputs, and mutation-tested: a deliberately broken grader must fail its own
tests. A check that cannot fail is worse than no check, because it is also reassuring. Several
decorative checks were found and deleted this way, including three in code written for this
project.

**Judge calibration gates in both directions.** Cohen's κ against blind human labels, a
known-bad control set the judge *must* catch, and a positive control (an honest abstention)
that it must *not* mark down — a judge that flags everything is not a strict judge, it is a
broken instrument.

### What running the evals actually found

Twenty-two defects across nine runs, none of which any unit test caught — which is the whole
argument for having an eval suite. The complete log, with before/after status for each, is in
[`VERIFICATION_STATUS.md`](VERIFICATION_STATUS.md). Four from the first run, because they set
the pattern:

1. **`POST /api/plan` returned 500 on every request** — `runs.request_digest` was
   `VARCHAR(64)` and the digest is 71 characters. 1,811 unit tests and 18 contract tests all
   passed, because they all ran against a session double. *A double that accepts everything
   proves nothing about the thing it stands in for.*
2. **`create_run` never set `started_at`**, which is `NOT NULL` — masked by the first bug.
   Fixed at the writer rather than by relaxing the column, because the column is indexed and
   is how a stuck queue gets noticed.
3. **`style_tags` as a hard filter** — §3.
4. **The verifier never re-checked opening hours**, so it recommended a restaurant whose own
   `hours_note` said *"Listed as closed at 19:00"*. Two must-hold failures.

#### The one that justifies three kinds of grader

The brief asks for code checks, an LLM judge and human review. It is reasonable to suspect the
judge is the decorative one — deterministic graders recompute facts from the database, and a
model scoring prose sounds softer than that. The first judge run settled it.

It scored four cases 1/5 on helpfulness. All four were the same failure: **the answer told the
diner to phone a restaurant while stating that no phone number was available — and shipped a
real, working number on every pick in the same response.** The structured output was correct,
the UI was displaying the numbers, and the prose was denying they existed.

Checked against the recorded answers for all 47 cases, **every applicable case failed** — 13 of
13, 20 of 20 or 32 of 32 depending on how the scope is drawn. Not a marginal judgement: the
writer had never once put a phone number in prose. For eight full runs the deterministic suite
reported 95.7% while the product contradicted itself on two-thirds of its answers, against the
brief's explicit requirement to *"include each restaurant's website and contact number at a
minimum, so we can verify the data behind your work."*

Why code could not see it: every deterministic check reads the `PlanResponse` fields, because
those are what can be recomputed against the knowledge base. The summary a diner actually reads
was checked only for citations and fabricated entities. Both of those passed — the prose cited
nothing false and invented nothing. It was simply *wrong about what the system knew*.

The cause was three missing lines: `_bundle_brief` rendered id, neighborhood, cuisine, price,
hours and constraints, and never the phone or website. The writer is told to hand over a number
and the exact question to ask, was given no number, and is forbidden from writing one absent
from its brief. Saying it had none was the only honest move available to it.

It is now fixed, and `provides_phone_to_call` grades it in code so it never again depends on a
judge noticing. The general hole — nothing compares the prose to the structured answer field by
field — is recorded in `EVAL_PLAN.md` §8 rather than claimed as closed.

And one measurement error that was not a defect in the system at all: the case corpus was
authored with `reference_now` in 2027 against a snapshot built in December 2026, so every case
saw the entire knowledge base as weeks stale and escalated. The trace said `hours_stale` —
true, correct, and completely misleading about where the problem was. The cases were re-dated
onto the snapshot (whole weeks, preserving weekday, lead time and holiday status, recorded in
each file), and `evals/coherence.py` now measures every case clock against the active snapshot
on every run and refuses to publish numbers nobody could interpret.

---

## 8. Alternatives considered and rejected

| Instead of | The alternative | Why not |
|---|---|---|
| LangGraph for wiring only | LangChain chains/agents, CrewAI, AutoGen | They own the model call, which LiteLLM already does better for this purpose. Stacking two provider abstractions means debugging malformed structured output through two layers |
| LiteLLM called directly in nodes | `ChatLiteLLM` / `init_chat_model` | Same reason, one layer closer |
| Postgres FTS + pgvector in one table | A hosted vector database | A second system to keep consistent with the first, and a network call inside the eval loop. One table means a hard filter and a ranking signal cannot disagree about a row |
| FastEmbed locally | A hosted embedding API | A second vendor, a per-run cost, and non-reproducible vectors, for quality I have not shown is need |
| RRF | Weighted score blending | A weight nobody could defend; see §3 |
| Tavily + DuckDuckGo | A provider-native `web_search` tool | It would reintroduce exactly the vendor coupling LiteLLM removes, and it cannot be recorded and replayed for deterministic evals |
| Streamlit as a thin client | Streamlit calling the agents directly | The brief requires inputs to pass through a backend. Calling agents from the UI would make that false while looking identical |
| Polling `/events?since=N` | SSE on the UI critical path | Streamlit's rerun model fights live streams, and the trace pane is the most-weighted part of the UI. SSE exists for API completeness and is demoed with `curl` |
| Computed `must_exclude` | A hand-curated exclusion list | Derivable from the KB, so curation would add labour and reduce defensibility |

### On LangGraph specifically

This deserves a straight answer rather than a defence, because it is the kind of claim an
interviewer should test.

**LangGraph's engineering value in this system is close to zero.** Every node is written
`async def node(state, deps) -> state`, which is framework-agnostic, so the wiring file is ~30
lines and a hand-rolled orchestrator would be about the same.

What it actually buys:

* **A topology declared as an artifact.** `graph_mermaid()` renders the diagram in
  `ARCHITECTURE.md` *from the code*, and a test asserts the committed diagram still matches, so
  it cannot drift. Adding a sixth node is a graph edit rather than a control-flow refactor.
* **Legibility.** A reviewer reads `StateGraph` and `add_conditional_edges` and knows the shape
  immediately, instead of trusting bespoke orchestration code.
* ~35 lines of retry and state plumbing not hand-rolled.

Claims deliberately **not** made:

* **Not** "checkpointing gives us recovery." A failed node has already exhausted its retry
  ladder, model fallback and degraded path — those live *inside* the node, so resuming
  re-fails identically. A run is 20–45 s and a few cents; re-running beats resumption
  semantics. Checkpointing earns its keep on minutes-to-hours workflows and human-in-the-loop
  interrupts, and this has neither.
* **Not** "LangGraph's streaming powers the trace UI." The graders depend on this project's trace schema,
  so LangGraph's event stream would be a second parallel account of what happened. Two sources
  of truth for that is worse than one.

---

## 9. What was cut, and what these evals cannot see

Cut deliberately, and listed because an undeclared omission reads as an oversight: auth,
booking, multi-turn chat, telephony, per-item menu prices, full-city coverage, hosted tracing,
hosted vector databases, and the LLM reranker.

**What the evaluation cannot see**, which matters more:

* **Recall@10 is measured on ten queries, which is not many.** 0.817 macro, Wilson 72.7–93.4%
  — an interval wide enough that the gap to the registered 0.85 is not established, only
  unrefuted. One query (seafood in the Mission) is deliberately unanswerable because the whole
  city has a single seafood row, and it exists to prove the empty-relevant-set path reports
  honestly instead of scoring zero. **No query uses a price band**, because `price_band` is NULL
  on all 121 rows and a filter over an empty column measures nothing.
* **`ConstraintStatus.FAILS` has never fired on real data.** The current knowledge base
  contains 13 `verified` and 5 `likely` dietary statements and **zero refusals**, so the code
  path that handles "this restaurant has stated it cannot accommodate you" is unit-tested and
  has never run against a real row.
* **Real-world allergy safety.** A verified gluten-free menu says nothing about a shared fryer.
  The system is built to be honest about this rather than to solve it, which is why an allergy
  always produces a phone number and a question to ask.
* **Taste, at n=6.** Class G is six cases with human review. That is enough to catch a system
  that recommends badly and nowhere near enough to rank it.
* **Freshness drift past the snapshot.** Every result is relative to one knowledge-base
  snapshot. The corpus-clock check makes that visible rather than solving it.
* **Statistical power.** At n≈46 a four-point difference is noise. Wilson intervals are
  reported and small deltas are not called wins.
* **Cassette-hidden live-web flakiness.** Deterministic replay is what makes the suite
  reproducible, and it also means the suite cannot see a search provider having a bad day.

---

## 10. The brief's reading list — what was used, and what actually helped

The brief asks which of its optional resources were used and which were found helpful. Those
are different questions and the honest answers differ, so they are separated. "Helpful" here
means it changed a decision in this repository, not that it was agreeable to read.

| Resource | Used | What it changed here |
|---|---|---|
| Hamel Husain, *Your AI Product Needs Evals* | **yes — the most helpful of the set** | The whole error-analysis loop. Specifically: look at the data rather than the scores, which is how every defect in §7 was found (the aggregate table showed none of them); binary pass/fail per dimension over a 1-5 blend; and "every failure becomes a test". `EVAL_PLAN.md` §6 is a transcription of this loop. |
| Hamel Husain, *A Field Guide to Rapidly Improving AI Products* | **yes — second most helpful** | Open-coding traces into a taxonomy **with counts** before fixing anything, which is what stopped the first run's twenty-six warnings from being treated as twenty-six problems. Also the argument that most "model problems" are data or prompt problems — true here: of twenty-two defects found, two were model behaviour and the rest were ours. |
| Arize, *LLM-as-a-Judge* | **yes** | One dimension per call, a written rubric per dimension, and the judge quoting the spans it scored on. Also the reason the judge is pinned cross-vendor from the writer (`config/models.yaml`) rather than merely to a different model. |
| Anthropic, *Building Effective Agents* | **yes** | The reason two of five nodes are not agents. Its distinction between workflows and agents is the argument in §5: the retriever has no language problem left to solve, so an LLM there buys latency and nondeterminism for nothing. The researcher is the one genuine agent loop, and it is bounded. |
| Anthropic, *How we built our multi-agent research system* | **yes** | The orchestrator-worker split, and — more usefully — its warning about token cost in multi-agent systems, which is why the researcher's loop has a turn budget, a search budget and a fetch budget rather than a stop condition the model controls. |
| OpenAI, *A Practical Guide to Building Agents* | **partly** | Confirmed the structured-output and tool-schema approach already taken. Little that was not covered by the two above; recorded as read rather than claimed as influential. |
| *Evals Explained* (video) | **partly** | Useful framing, no specific decision traceable to it. Said plainly rather than padded into the list. |
| Anthropic, *Tips for building AI agents* (video) | **partly** | Reinforced keeping prompts in version control as production components (§5), which was already the approach. |

**What was most load-bearing overall:** the two Husain pieces, by a distance. The single most
valuable idea in them — *read the traces, not the scores* — is the one that produced every
defect worth fixing in this project. The judge's first run is the clearest example: the
aggregate pass rate said 95.7% while thirty-three of forty-seven answers were telling diners
that no phone number was available for restaurants whose numbers the same response carried.

### Tools and data sources, which is a different list

* **OpenStreetMap / Overpass API** — the tier-1 seed for all 121 restaurants, under ODbL with
  attribution in `data/kb_sample.json`.
* **Tavily** — the live search provider, with a keyless DuckDuckGo fallback when no key is
  configured. Whichever path ran is recorded in the trace, and a run on the fallback carries a
  `web_search` degradation so the answer says so.
* **Google Places** — live verification only, never persisted.
* **LiteLLM** — the model gateway.
* **LangGraph** — graph wiring only, with the honest accounting in §8.
* **FastEmbed** (`BAAI/bge-small-en-v1.5`) — local embeddings.
* **pgvector** — HNSW vector index inside the same Postgres as the relational data.
