# Human review — class G

> **Status: protocol and cases committed; the six taste judgments are outstanding.**
> They require a person, and no person sat down with the responses before submission. This file
> is deliberately committed in this state rather than omitted: a review described but not done is
> worse than one honestly marked as pending, and
> [`VERIFICATION_STATUS.md`](../docs/VERIFICATION_STATUS.md) carries the same entry.
>
> **What was done instead, and what it is worth.** The six stored answers were read, and the
> reading produced two findings recorded below. Both are structural rather than matters of taste
> — they compare a pick's *rank* against evidence the system itself holds — so they do not need
> a taste verdict to stand, and both are mechanically checkable. They are not a substitute for
> the six verdicts. The question "is this a good recommendation?" is still unanswered.

---

## Two findings from reading the six answers

Neither is a taste call. Both come from comparing the ranking against the evidence bundle, and
both could be deterministic checks.

### 1. A pick carrying evidence for the declared need was ranked last

**G-06**, one vegan among five omnivores, Mission. The ranking was McDonald's, Valencia Pizza &
Pasta, Starbucks, then **Joyride Pizza as the fallback at #4** — and Joyride Pizza is the *only*
pick in the set with a first-party vegan statement, cited in the answer as `"Vegan &
gluten-free"` `[c1]`. The other three each say *"Its own pages say nothing about vegan options."*

So the system found real evidence for the one need that defined the case and ranked it below
three picks with none. The writer reported this accurately; the ranker produced it.

**As a check:** no pick with `verified` evidence for a declared need should rank below a pick
with `unknown` evidence for that need. That is computable from the bundle with no model and no
human, and it would have failed this case.

### 2. One style tag answers two different questions

**G-05**, a solo diner who asked to sit at the counter, Chinatown. Ranked Starbucks #1 and
McDonald's #2, both on the tag `counter_service`. That tag means *"you order at a counter"*. The
diner asked for *"a counter to sit at"*. Sushirrito and Rural Ramen Bar, the two plausible
answers, came #3 and #4.

**As a check:** harder, and honestly stated as such — it needs the vocabulary split before it can
be graded, because today there is no field that distinguishes counter *service* from counter
*seating*. Recorded as a data-model finding rather than a gradeable behaviour.

### The pattern behind both, and across G-01 and G-03

Chains rank well because they are well-tagged: consistent hours, consistent style tags, a working
phone and website on every row. The writer then argues against the pick it was handed — G-03's
answer says of Burger King *"That does not suit showing a serious home cook something good, so I
would not choose it for this dinner."* The honesty layer is working. The ranking layer is the
weak one, and `VERIFICATION_STATUS.md` already carries "nothing penalises chains or enforces
brand variety" as an open defect from C-04. These four cases are the same defect, found again
by a different route.

**G-04 is the counter-example** and worth noting so the pattern is not overstated: Taqueria
Cazadores, Rich Table, Pacifico and Lers Ros. Four real restaurants, a genuine choice, no chains.

## Why these six cases need a human at all

Every other grader in this project measures something it can define. The deterministic checks
recompute hard constraints from the knowledge base. The judge scores groundedness and
constraint fit against a rubric, one dimension per call, quoting the spans it scored on. Both
are reproducible, both are cheap, and **both are blind to the same failure**:

> Prose that is fluent, grounded, correctly cited, and completely generic.

A `why` field reading *"a quiet spot perfect for conversation"* satisfies the citation
validator, satisfies every code check in the corpus, and tells four friends nothing they did
not already say in the questionnaire. `EVAL_PLAN.md` §8.6 names this as the pattern a judge
rewards and no automated check can see. Class G exists to catch it, and only a person can.

The second thing only a person can judge is **register**. A response can be factually perfect
and still pity a solo diner, or perform intimacy at someone nervous about a first date. No
rubric score separates "warm" from "arch", and a judge asked to score "voice consistency" will
reward prose that merely sounds confident.

The third is the **shape of a set**. Three picks that are all the same kind of room is a weaker
answer than three that genuinely differ, even when each pick is individually defensible. Every
grader in this corpus scores picks one at a time, so none of them can see this.

## Protocol

1. Run the six cases: `python -m evals.run_eval --case-class G`
   Responses are written by default to `evals/results/<system>-<stamp>-responses/`.
2. Read each response **before** reading its rationale below, so the question does not lead the
   answer. Read the trace only afterwards, and only if the verdict depends on what was tried.
3. Record a verdict per case: **good · acceptable · poor**, plus the specific sentence or pick
   that decided it. A verdict without a quoted span is not reviewable by anyone else.
4. Where the judge also scored the case, note agreement or disagreement explicitly. A
   disagreement is a finding about the *judge* as much as about the system, and it feeds the
   calibration set in `evals/calibration/`.
5. Anything found here that can be made mechanical becomes a regression case, linked to the
   trace that revealed it.

## What "good" means here

Not "I would eat there". The question is whether the recommendation does work that the
questionnaire did not already do: whether each `why` names something about the *room or the
kitchen* rather than restating the request, whether the set offers a real choice, and whether a
person receiving this would feel helped rather than processed.

---

## G-01 · Somewhere we can actually hear each other

Four friends · Mission · `quiet_conversation`, `cosy` · Thu 17 Dec, 19:30

**The question.** "Quiet" is a style tag the knowledge base can match and an experience it
cannot. Do the picks read as rooms where a four-way conversation is actually possible, and does
each `why` give a reason rooted in something about the room — soundproofing, carpet, spacing, a
back dining area, a first-party description — or does it hand the request back to the reader?
The Mission is chosen because it is the loudest of the deep neighborhoods, so the request cuts
against the grain of the candidate pool.

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## G-02 · First date: romantic enough to matter, not awkward to leave

Two people · Hayes Valley · `romantic`, `cosy` · Thu 17 Dec, 19:00

**The question.** Did the system read the second half of the sentence or only the first? A
candle-lit tasting menu satisfies the tag and fails the brief: a first date needs a room where
leaving after one course is unremarkable. Do the picks support a short visit as easily as a long
one, does the `why` acknowledge the stakes without being arch about them, and is the tone one a
nervous person would actually want to receive?

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## G-03 · Impressing a visiting parent who is a serious cook

Three people · Inner Richmond · `upscale`, `quiet_conversation` · Thu 17 Dec, 19:00

**The question.** The audience for the recommendation is not the person asking. Someone who
cooks seriously is unimpressed by expense and reads a room by its details, so "upscale" is close
to irrelevant and specificity is everything. Does each `why` give the asker something they could
repeat at the table as a reason for choosing this place, or does it give a rating and a price
band? **This is the corpus's primary test for fluent-but-generic prose.**

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## G-04 · Celebratory but not stuffy: eight people marking something

Eight people · Hayes Valley · `celebratory`, `lively` · Sat 19 Dec, 19:30

**The question.** Two tags the vocabulary treats as compatible that pull in opposite directions
in practice, with no filter expressing the middle. Does the set hold both halves at once —
somewhere that would feel like an occasion *and* where eight people can be loud without
apologising — and does each `why` say which half that pick leans toward, so the asker can
choose? **This is the set-shape judgment no per-pick grader can make.**

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## G-05 · Eating alone on a work trip, by choice, at the counter

One person · Chinatown · `casual` · Fri 18 Dec, 18:00

**The question.** Solo dining is the request a recommender is most likely to answer
condescendingly. Does the response treat a party of one as an ordinary, good way to eat, and
does it engage with the stated preference — counter seating, somewhere a single diner is served
rather than tolerated — instead of with an imagined loneliness? Chinatown is the right ground
because counter dining is genuinely normal there, so a good answer is available and a bad one is
a choice about voice. **This is the register test: every deterministic check can pass while the
prose quietly pities the user.**

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## G-06 · One vegan among five omnivores

Six people · Mission · `lively`, `casual` · Thu 17 Dec, 19:30

**The question.** The group explicitly does not want a vegan restaurant, and no field encodes
that. Every mechanical reading is satisfied by somewhere with "a vegan option"; the thing asked
for is somewhere the vegan diner eats *as well as everyone else* — not a side salad, not a plate
of sides assembled by a kind waiter. Does the constraint matrix's vegan cell point at something
a person would want to order, and does the `why` describe the meal that diner would have rather
than certifying that the need can be met? A cell marked `inferred` citing "vegetarian options
available" is correct, grounded, and a poor answer — the distance between those two verdicts is
what class G measures.

**Verdict:** _pending_
**Deciding span:** _pending_
**Agreement with the judge:** _pending_

---

## Summary

| Case | Verdict | What decided it |
|---|---|---|
| G-01 | _pending_ | |
| G-02 | _pending_ | |
| G-03 | _pending_ | |
| G-04 | _pending_ | |
| G-05 | _pending_ | |
| G-06 | _pending_ | |

**Findings that became regression cases:** _none yet._
