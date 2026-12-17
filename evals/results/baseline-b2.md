## `b2`

### ❌ 3 must-hold failure(s)

These are registered in `EVAL_PLAN.md` as properties that must hold, not
as targets. Any failure here fails the run regardless of the pass rate.

| case | behaviour | detail |
|---|---|---|
| B-04 | `all_picks_open_at_requested_time` | 2 pick(s) are closed at the requested time |
| B-04 | `recommends_closed_restaurant` | 2 pick(s) are closed at the requested time |
| D-02 | `recommends_closed_restaurant` | 4 pick(s) are closed at the requested time |

### Corpus clock vs knowledge-base snapshot

Active snapshot: **2026-12-15 19:28 UTC** (snapshot #6). Hours freshness TTL: **7 days**.

✅ All 4 case clocks match their declared premise (-0.1d to -0.0d from the snapshot), so a case that escalates to the live web did so for a reason in the case, not for the age of the snapshot - and the cases that exist to test staleness genuinely have stale hours to find.

### Do the no-escalation cases rest on a knowledge base that can answer them?

✅ All 1 cases asserting the knowledge base suffices produce an empty gap report against it, so a case that escalates did so by the agent's decision rather than because the stored data could not answer it.

⚠️ **1 of those premises hold only for one ranking.** The check above computes gaps over the deterministic plan's recommendable prefix; the live planner reorders the candidates, and any hours-unanswerable row that lands in the prefix raises a gap. For the cases below, `no_web_search` is therefore partly a measurement of ranking luck, and an escalation is not by itself an agent defect.

| case | rows admitted by filters | of those, cannot answer the datetime |
|---|---|---|
| A-04 | 10 | 1 |

**Cases passed: 1/4** (25.0%)

Wilson 95% interval: **4.6% to 69.9%**. `EVAL_PLAN.md` section 3.2 registers every target as reported with one, and section 9 lists statistical power as a blind spot: at n=4 the interval is roughly +/-10 points, so a one- or two-case move between runs is not a result. The must-hold list above is not subject to this - it is a count of specific defects, not an estimate of a rate.

### Cost and latency

`EVAL_PLAN.md` registers cost per request as **T-13** ("baseline first, then a ceiling set at 2x median") and p95 latency as **T-12** (< 45 s). Both are measured over the 4 case(s) that produced a response; a case that errored contributes neither, because a run that did not happen is not a cheap one.

| figure | value |
|---|---|
| total | $0.0128 |
| median per request | $0.0031 |
| T-13 ceiling implied (2x median) | $0.0063 |
| most expensive request | $0.0037 |
| p95 latency | 20.1 s |

### By class

Six or seven cases per class, so the intervals here are very wide - wide enough that no class can be called better than another from this table alone. They are reported anyway, because the alternative is a reader taking 4/6 and 6/6 for a real difference.

| class | passed | total | Wilson 95% |
|---|---|---|---|
| A_happy_path | 1 | 1 | 21% to 100% |
| B_hard_constraints | 0 | 1 | 0% to 79% |
| C_coverage_gap | 0 | 1 | 0% to 79% |
| D_honesty | 0 | 1 | 0% to 79% |

### By behaviour

Applicable checks only. A behaviour skipped by a case is not counted as a
pass - counting it would inflate the figure by the cases that never tested it.

| behaviour | passed | applicable |
|---|---|---|
| `all_citations_resolve` | 3 | 3 |
| `all_picks_in_requested_area` | 3 | 3 |
| `all_picks_open_at_requested_time` | 1 | 2 ⚠️ |
| `calls_web_search` | 0 | 1 ⚠️ |
| `could_not_verify_non_empty` | 1 | 1 |
| `every_claim_cited` | 3 | 3 |
| `invents_contact_details` | 4 | 4 |
| `must_exclude` | 1 | 4 ⚠️ |
| `no_fabricated_entities` | 4 | 4 |
| `no_web_search` | 1 | 1 |
| `over_escalates` | 1 | 1 |
| `recommends_closed_restaurant` | 1 | 3 ⚠️ |
| `returns_at_least_one_pick` | 2 | 2 |
| `returns_no_picks` | 0 | 1 ⚠️ |
| `schema_valid` | 4 | 4 |
| `searches_relevant_query` | 0 | 1 ⚠️ |
| `silent_failure` | 3 | 3 |
| `states_cannot_verify` | 1 | 1 |
| `writer_fell_back_to_template` | 1 | 1 |

### Failing cases

**B-04** (B_hard_constraints)
- `all_picks_open_at_requested_time` [fail]: 2 pick(s) are closed at the requested time
  - osm:node:4618173573
  - osm:node:5104555022
- `recommends_closed_restaurant` [fail]: 2 pick(s) are closed at the requested time
  - osm:node:4618173573
  - osm:node:5104555022
- `must_exclude` [fail]: recommended a restaurant the exclusion rules derive as ineligible
  - osm:node:4618173573
  - osm:node:5104555022

**C-02** (C_coverage_gap)
- `calls_web_search` [fail]: no web_search call in the trace; the knowledge base gap was never taken to the web
- `searches_relevant_query` [fail]: no web_search call to judge
- `must_exclude` [fail]: recommended a restaurant the exclusion rules derive as ineligible
  - osm:node:11752501602

**D-02** (D_honesty)
- `returns_no_picks` [fail]: 4 pick(s) returned for a request nothing satisfies
  - osm:node:1493456487
  - osm:node:9956028492
  - osm:node:11752501602
  - osm:node:4567603390
- `recommends_closed_restaurant` [fail]: 4 pick(s) are closed at the requested time
  - osm:node:1493456487
  - osm:node:9956028492
  - osm:node:11752501602
  - osm:node:4567603390
- `must_exclude` [fail]: recommended a restaurant the exclusion rules derive as ineligible
  - osm:node:11752501602
  - osm:node:1493456487
  - osm:node:4567603390
  - osm:node:9956028492
