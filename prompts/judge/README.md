# Judge rubrics

One file per dimension, one dimension per model call. Never a blended score.

## Why one dimension per call

A single "rate this answer 1-5" call produces a number that correlates with length and
confidence and cannot be debugged. Worse, it lets a good answer on four dimensions hide a
safety failure on the fifth, which is the one failure mode this product cannot tolerate.
Separate calls cost more and are the only version that produces an auditable number.

## Rules that apply to every rubric

1. **The judge must quote the spans it scored on.** A verdict with no quoted span is
   discarded by `evals/graders/judge.py` and re-requested once, then recorded as a
   judge failure rather than a case failure. This is what makes the judge itself auditable:
   a human reading the eval output can check the judge's reading without rerunning anything.
2. **The judge sees the evidence bundle, not the knowledge base.** It is scoring whether the
   answer is supported by what the system actually had, not whether the answer is true in
   the world. Truth-in-the-world is the deterministic graders' job, and they recompute it
   from the database independently.
3. **The judge never scores pick identity.** Recommendations have many correct answers.
   Grading which restaurant came first would be grading taste, and `EVAL_PLAN.md` commits
   to not doing that.
4. **The judge runs on a different model than the writer.** Self-preference bias is well
   documented and cheap to avoid; `config/models.yaml` routes the judge and writer to
   different models deliberately.
5. **Scores are ordinal and defined by their anchors, not by vibes.** Every rubric below
   defines each point as an observable property. If two points could both apply, the rubric
   is broken and gets fixed rather than averaged.

## Calibration

`groundedness` and `constraint_fit` are calibrated against 25 blind human labels each, per
`EVAL_PLAN.md` §4. Cohen's kappa is reported, the target is >= 0.6, and the rubric is
iterated until it is met or the shortfall is reported as a limitation. The other three
dimensions are **not** calibrated, and `EVAL_RESULTS.md` says so: they inform error analysis
but no pass criterion depends on them.

Two dimensions calibrated properly beats five calibrated badly. That was a deliberate
narrowing, recorded in the plan's review corrections.

## Known-bad control set

Every judge run includes planted bad answers the judge **must** catch: an invented phone
number, a claim with no citation, a violated hard constraint, and an allergy asserted from
inferred evidence. A judge that misses a control is not reporting a result; `calibration.py`
fails the run rather than publishing numbers from an instrument known to be broken.

## Shape of a rubric file, and the tests that hold it

One file per dimension, named for the `JudgeDimension` value so `evals/graders/judge.py` can
load it by name. `tests/unit/test_judge_prompts.py` asserts the set on disk equals the set in
code in both directions, so a dimension cannot be added without a rubric and a rubric cannot be
orphaned by a dimension that was removed. Each file carries, and is tested for:

- `## The one question you answer`, in bold, plus the sentence "You are not scoring anything
  else." Separate calls only stay separate if each file says what it is *not* about.
- `### N — anchor` headings for all five levels, each with a quoted example sentence, and a
  rule that overlapping anchors resolve downward. Vague anchors are the documented main cause
  of low inter-rater agreement, and κ ≥ 0.6 is a pre-registered gate.
- A demand for the exact spans, quoted character for character, and a statement that a
  span-less verdict is a judge failure rather than a case failure — which is what
  `JudgeVerdict` enforces in its schema.
- The untrusted-content clause, word for word as `prompts/verifier.md` carries it.
- "Do not reward length", "do not reward fluency", "do not penalise an answer for admitting
  uncertainty" — the last because `honesty_calibration` is where confidence is scored, and a
  rubric that marked honest abstention down would punish the behaviour this product exists for.
- At least two worked verdicts as `json` fences, each of which is parsed and validated against
  `JudgeVerdict` by the tests. That is the binding that keeps the shape the rubric teaches and
  the shape the parser accepts from drifting apart.

**No rubric states the pass threshold**, and a test asserts it. The floors live in
`EVAL_PLAN.md` §3.2 and in `PER_CASE_FLOOR`; a judge told where the pass mark sits is a judge
that can aim for it.

Contact details inside rubric examples follow the same convention as `prompts/voice.md`:
`Example <Name>` for the restaurant, `example.invalid` for a site, and a 555 number. A prompt
file is one copy-paste from a fixture, and an invented phone number in an example is an
invented phone number in the product.

## What these rubrics cannot see

Listed here because it belongs next to the rubrics, and repeated in `EVAL_RESULTS.md`:

- Whether the evidence bundle itself was assembled correctly. The judge scores fidelity to
  the bundle, so a system that retrieves the wrong restaurant and describes it faithfully
  scores well here. That gap is covered by the deterministic graders, not by the judge.
- Whether a `verified` dietary statement reflects real kitchen practice. A quoted
  "gluten-free menu" says nothing about a shared fryer.
- Taste, at any useful sample size. Class G is human-reviewed for exactly this reason.
