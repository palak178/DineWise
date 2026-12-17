# Annotated trace: the brief's canonical case

One real run, event by event, for reviewers who will not run the code.

**Case B-01** — a group of eight, one halal diner, one gluten-free diner, in the deliberately
thin neighborhood, on a public holiday. **Run 9**, `trace_97d11ae7a30b`.

| | |
|---|---|
| Raw trace | [`evals/results/reference-20261216T230234Z-traces/B-01.jsonl`](../evals/results/reference-20261216T230234Z-traces/B-01.jsonl) — 41 events, one JSON object per line |
| Answer | [`evals/results/reference-20261216T230234Z-responses/B-01.json`](../evals/results/reference-20261216T230234Z-responses/B-01.json) |
| Outcome | `complete` · 66.0 s · $0.2404 · all 21 applicable deterministic checks pass · judge 5/5 on groundedness, constraint fit and honesty calibration |

The request: `bayview`, party of 8, no cuisine preference, budget bands 1–3, `casual`, allergies
`halal` and `gluten_free`, for `2026-12-25T19:30:00-08:00`. `reference_now` is pinned to
2026-12-15, so this trace answers the same question every time it is replayed.

---

## 1. Planner — one model call, 4.8 s, $0.0010

`claude-haiku-5-5`, 6,186 in / 540 out. It returns a `RetrievalPlan` and its reasoning is
recorded as a `decision` event, not inferred afterwards:

> *"Bayview is thinly covered, so the search stays in that neighborhood and uses style tags
> rather than cuisines, since the diner has no cuisine preference. Group seating is the diner's
> main need, and large-party policies are published more often than table layouts, so one
> searchable gap is raised for that."*

The planner **proposes** a gap. It does not decide escalation. That distinction is the reason
"class A never over-escalates" is a testable property rather than a hope.

## 2. Retriever — code, no model, 0 ms

One `kb_search` against PostgreSQL: hard filters, then BM25 and pgvector kNN fused by RRF. Six
candidates survive.

Then the escalation decision, and this is the fallback rule from `DESIGN.md` §4 executing rather
than being described. Four independent reasons, each with its own count:

> *"**thin_coverage**: 6 candidates are in a neighborhood the knowledge base covers thinly…
> **hours_unknown**: no opening hours on file for 1 candidate; **public_holiday**: 2026-12-25 is
> a public holiday and 3 candidates publish no holiday override; weekly hours do not govern it;
> **allergy_unverified**: gluten_free is declared as an allergy and 6 of 6 candidates have no
> verified first-party statement; inference is not acceptable for an allergy."*

The last clause is the safety invariant. Six of six candidates lack a first-party gluten-free
statement, and no amount of cuisine or menu inference is allowed to close that.

## 3. Researcher — 6 turns, 3 searches, 7 fetches, 7 model calls

The fetch allowlist is built **before** any model call, from KB-held URLs only:

> *"a restaurant's own site is the authoritative source for its hours and allergen statements,
> and these URLs come from the KB rather than from anything the model or a fetched page said."*

A fetched page therefore has no parameter by which to extend the allowlist. That is the
structural half of the injection defence; the sanitiser is the other half.

| Turn | Model call | Tools it then chose |
|---|---|---|
| 1 | 3,822 in / 354 out, 3.2 s | `web_search` ×2 — All Good Pizza holiday hours + gluten free; Breakfast at Tiffany's large party |
| 2 | 6,571 in / 365 out, 2.4 s | `web_fetch` ×4 — allgoodpizza.com ✓, starbucks.com ✓, mcdonalds.com ✗, breakfastattiffanyssf.com ✓ |
| 3 | 8,809 in / 342 out, 3.0 s | `web_fetch` ×3 — subway.com ✓, pandaexpress.com ✗, allgoodpizza.com/menu ✓ |
| 4 | 11,283 in / 252 out, 2.6 s | `web_search` — Starbucks 3801 3rd St store hours |
| 5 | 12,670 in / 204 out, 2.4 s | `web_fetch` — allgoodpizza.com/catering ✗ |
| 6 | 12,801 in / 186 out, 2.4 s | none |

The model chose every query and every URL. Nothing here is a scripted sequence — the loop is a
turn budget, and the model decided when it was done.

**Five fetches succeeded and three failed** (mcdonalds.com, pandaexpress.com,
allgoodpizza.com/catering). The failures are in the trace as `ok: false` rather than dropped,
because "it tried and could not read the page" is a different fact from "it never tried."

**The loop then hit its budget without producing findings in the required shape**, which is
recorded as a degradation rather than hidden:

> *"the loop ended after 6 assistant turn(s) without findings in the required shape; asking once
> more with the schema enforced rather than discarding what it gathered."*

That seventh call (14,233 in / 1,856 out, 16.8 s — the slowest in the run) returns structured
`ResearchFindings`. The alternative was throwing away six turns of real evidence.

## 4. Verifier — code first, then one narrow model call

`claude-opus-5-5`, 2,644 in / 440 out, 7.5 s. Code has already re-applied every hard rule. The
model is asked exactly one question: does this quote support this claimed value?

> **1 of 2 claims accepted.** *"[1] The quote says the restaurant hosts parties of 20–350 people
> in its 7,000 sq ft garden, but it does not say these are private events."*

This is the verifier earning its place in the graph. A claim the researcher wanted to make was
dropped because the evidence it cited did not say what the claim said. The rejected field reverts
to `unknown`, which in turn is why the answer ends up telling the diner to phone.

## 5. Writer — one model call, 9.4 s

`claude-sonnet-5-5`, 6,775 in / 875 out, composing only from the validated bundle. The citation
validator passed it without a retry. Its opening sentence:

> *"I could not confirm gluten-free at any of these four, and it is an allergy, so call before
> you book: none has a first-party statement and I am not inferring one."*

Then all four phone numbers and the two questions worth asking — separate preparation, and shared
fryers or surfaces.

---

## What is worth noticing

1. **The honest answer is the designed answer.** Four picks, `call_to_confirm` on both dietary
   axes for all four, 13 `could_not_verify` entries. No holiday hours were confirmed because
   none are published; the pass criterion was written that way before the run.
2. **Two graders returned `not_applicable`, not a pass.** `all_picks_within_budget` and
   `all_picks_fit_party_size` both report *"fill rate is 0.0, so this constraint is unmeasured
   rather than met."* A check with no trustworthy input does not get to return a verdict.
3. **Every degradation is in the trace.** Two failed fetches, one refused fetch, an exhausted
   turn budget, and a rejected claim — none of which is visible in the final answer alone.
4. **The costs are per node.** Researcher **$0.1936** across seven calls — 81% of the run's
   $0.2404 — against planner $0.0010, verifier $0.0213 and writer $0.0245. The researcher is
   where effectively all the money goes, which is the reason escalation is a code decision with
   a named trigger and not a model's judgment call.

## What this trace does not show

A successful holiday-hours confirmation, because none was available. A `FAILS` constraint cell,
because no restaurant in the knowledge base has stated it cannot accommodate a need — that path
is unit-tested and has never seen real data. A model or provider outage; for those, read the
class F cases. And the groundedness defect that cost 12 other cases a point in run 9 does not
appear here: this answer scored 5/5, so it is not a representative sample of the weaknesses, only
of the design.
