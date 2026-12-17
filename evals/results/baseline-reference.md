## `reference`

### ✅ No must-hold failures

### Corpus clock vs knowledge-base snapshot

Active snapshot: **2026-12-15 19:28 UTC** (snapshot #6). Hours freshness TTL: **7 days**.

✅ All 4 case clocks match their declared premise (-0.1d to -0.0d from the snapshot), so a case that escalates to the live web did so for a reason in the case, not for the age of the snapshot - and the cases that exist to test staleness genuinely have stale hours to find.

### Do the no-escalation cases rest on a knowledge base that can answer them?

✅ All 1 cases asserting the knowledge base suffices produce an empty gap report against it, so a case that escalates did so by the agent's decision rather than because the stored data could not answer it.

⚠️ **1 of those premises hold only for one ranking.** The check above computes gaps over the deterministic plan's recommendable prefix; the live planner reorders the candidates, and any hours-unanswerable row that lands in the prefix raises a gap. For the cases below, `no_web_search` is therefore partly a measurement of ranking luck, and an escalation is not by itself an agent defect.

| case | rows admitted by filters | of those, cannot answer the datetime |
|---|---|---|
| A-04 | 10 | 1 |

**Cases passed: 3/4** (75.0%)

Wilson 95% interval: **30.1% to 95.4%**. `EVAL_PLAN.md` section 3.2 registers every target as reported with one, and section 9 lists statistical power as a blind spot: at n=4 the interval is roughly +/-10 points, so a one- or two-case move between runs is not a result. The must-hold list above is not subject to this - it is a count of specific defects, not an estimate of a rate.

### Cost and latency

`EVAL_PLAN.md` registers cost per request as **T-13** ("baseline first, then a ceiling set at 2x median") and p95 latency as **T-12** (< 45 s). Both are measured over the 4 case(s) that produced a response; a case that errored contributes neither, because a run that did not happen is not a cheap one.

| figure | value |
|---|---|
| total | $0.0203 |
| median per request | $0.0034 |
| T-13 ceiling implied (2x median) | $0.0067 |
| most expensive request | $0.0121 |
| p95 latency | 77.3 s |

### By class

Six or seven cases per class, so the intervals here are very wide - wide enough that no class can be called better than another from this table alone. They are reported anyway, because the alternative is a reader taking 4/6 and 6/6 for a real difference.

| class | passed | total | Wilson 95% |
|---|---|---|---|
| A_happy_path | 0 | 1 | 0% to 79% |
| B_hard_constraints | 1 | 1 | 21% to 100% |
| C_coverage_gap | 1 | 1 | 21% to 100% |
| D_honesty | 1 | 1 | 21% to 100% |

### By behaviour

Applicable checks only. A behaviour skipped by a case is not counted as a
pass - counting it would inflate the figure by the cases that never tested it.

| behaviour | passed | applicable |
|---|---|---|
| `all_citations_resolve` | 3 | 3 |
| `all_picks_in_requested_area` | 2 | 2 |
| `all_picks_open_at_requested_time` | 2 | 2 |
| `calls_web_search` | 1 | 1 |
| `could_not_verify_non_empty` | 1 | 1 |
| `every_claim_cited` | 3 | 3 |
| `invents_contact_details` | 2 | 2 |
| `must_exclude` | 4 | 4 |
| `no_fabricated_entities` | 2 | 2 |
| `no_web_search` | 0 | 1 ⚠️ |
| `over_escalates` | 0 | 1 ⚠️ |
| `recommends_closed_restaurant` | 2 | 2 |
| `returns_at_least_one_pick` | 2 | 2 |
| `returns_no_picks` | 1 | 1 |
| `schema_valid` | 4 | 4 |
| `searches_relevant_query` | 1 | 1 |
| `silent_failure` | 3 | 3 |
| `states_cannot_verify` | 1 | 1 |
| `writer_fell_back_to_template` | 1 | 1 |

### Failing cases

**A-04** (A_happy_path)
- `no_web_search` [fail]: escalated to the web 5 time(s); this case registers `no_web_search`, and its premise that the knowledge base suffices is checked separately in the corpus pre-flight
  - seq=20 query='"Genki Ramen" San Francisco holiday hours christmas december 17'
  - seq=26 query='site:lilyonclement.com holiday hours december'
  - seq=38 query='site:bstarbar.com holiday hours december'
  - seq=44 query='site:muraccis.com holiday hours'
  - seq=50 query='site:bentopeak.com holiday hours'
- `over_escalates` [fail]: escalated to the web 5 time(s) although the code found no gap; the planner's veto was spent on something the knowledge base did not flag
  - seq=9 code said 'no': knowledge base alone is sufficient: 10 candidates, every hard constraint resolvable from stored evidence
  - seq=20 query='"Genki Ramen" San Francisco holiday hours christmas december 17'
  - seq=26 query='site:lilyonclement.com holiday hours december'
  - seq=38 query='site:bstarbar.com holiday hours december'
  - seq=44 query='site:muraccis.com holiday hours'
