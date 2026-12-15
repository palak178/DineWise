# Engineering conventions

Rules that apply to every module. The purpose is that work done in parallel across the
codebase composes rather than collides.

---

## 1. The governing principle

**Deterministic code for hard constraints; LLMs only where reasoning genuinely adds value.**

Hours, price band, party size, dietary exclusions, citation presence — all enforced in
Python, and all *independently recomputed* by the graders. An LLM may narrow or describe a
candidate set. It may never admit a candidate that code rejected.

Before adding an LLM call, answer: what reasoning does this need that code cannot do? If
there is no answer, write the code. `agents/retriever.py` is deliberately not an LLM agent
for exactly this reason, and saying so is part of the submission.

---

## 2. Layering

```
dinewise.schemas   domain + wire contracts (Pydantic)   <- imported by everything
dinewise.config    settings; the only reader of os.environ
dinewise.db        persistence (SQLAlchemy)             <- imports schemas
dinewise.kb        ingest, normalisation, build
dinewise.retrieval filters, lexical, semantic, fusion
dinewise.safety    evidence ladder, citations, injection
dinewise.llm       LiteLLM gateway, structured output, voice
dinewise.tools     kb_search, web_search, web_fetch
dinewise.agents    the five nodes + orchestrator
dinewise.trace     event recorder
dinewise.api       FastAPI routes
ui/                Streamlit; a thin HTTP client, nothing else
```

Dependencies point **downward only**. `schemas` imports nothing from `dinewise`.
`safety` does not import `agents`. If you need the reverse, the abstraction is wrong.

**Pydantic owns the domain; SQLAlchemy owns storage.** They are separate on purpose — the
storage shape genuinely differs from the domain shape, because querying wants flat columns
while provenance wants nesting. Conversion lives in `dinewise.db.mappers` and nowhere else.

---

## 3. Hard rules

1. **Import models from `dinewise.schemas`. Never redefine one locally.** This is the single
   rule that keeps parallel work coherent. If a schema needs changing, change it there.
2. **Pydantic at every boundary** — HTTP, tool results, LLM structured output, eval cases.
   A `dict[str, Any]` crossing a module boundary is a bug.
3. **No new dependencies without asking.** The dependency list is a defended choice.
4. **Only `dinewise.config` reads the environment.** No `os.environ` elsewhere.
5. **Never construct a factual value without provenance.** `Provenanced[T]` has no default
   for `source` or `fetched_at`, deliberately.
6. **Never synthesize restaurant data.** No invented phone number, website, menu item or
   opening time, not even as a placeholder or test fixture that could reach the database. A
   row that cannot supply a real website and phone is **dropped**. The brief asks for
   verifiable contact details precisely to catch this.
7. **Timezone-aware datetimes only.** San Francisco observes DST; naive timestamps compare
   wrong across the boundary and the schemas reject them.
8. **Treat fetched web content as hostile.** Wrap it via `safety.injection`, never
   interpolate it into a prompt raw.
9. **Every external call gets a timeout, a bounded retry, and a trace event.** No exceptions.
10. **Failures degrade honestly or raise.** Never return a plausible answer in place of a
    failed one. If a capability was unavailable, it appears in `degradations` and in the
    trace.

---

## 4. Safety invariants

These are enforced in three places — Pydantic, a Postgres CHECK constraint, and the
deterministic graders. Do not weaken any layer.

| Invariant | Where |
|---|---|
| A `verified` dietary claim requires a quoted snippet **and** a resolvable URL | `schemas/dietary.py`, `ck_dietary_verified_has_evidence` |
| An **allergy** can never be satisfied by `likely` or `unknown` evidence | `safety/dietary.py`, graded by `NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE` |
| A dietary *practice* (halal, vegan, kosher) is not an allergen | `PREFERENCE_ONLY_KINDS` |
| `website` and `phone` are required, non-blank, non-placeholder | `schemas/restaurant.py`, `ck_website_nonblank`, `ck_phone_nonblank` |
| Hours "unknown" is distinct from "closed" | `schemas/hours.py` |
| Every factual claim in a response carries a resolvable citation | `safety/citations.py`, graded by `EVERY_CLAIM_CITED` |

When an allergy cannot be verified, the product does not go quiet and it does not guess. It
says so plainly, gives the phone number, **and** gives the exact question to ask. Half an
answer is handing over a number without the question.

---

## 5. Testing

- `make check` must pass before any work is reported complete: `ruff` + `mypy --strict` +
  tests. Subagents: this is the bar, not a suggestion.
- Default test run needs **no database, no API key, no network**. Anything that does is
  marked `needs_db`, `needs_llm` or `needs_network`.
- **Test the invariant, not the library.** "Pydantic validates a string" is noise. "A
  `verified` dietary claim cannot be constructed without a snippet" is the test.
- **Every test name states the property.** `test_halal_cannot_be_an_allergy`, not
  `test_dietary_2`.
- **Graders are tested against deliberately broken fixtures**, not only passing ones. A
  grader that has never rejected anything has not been tested.
- Fakes are allowed in tests; a result produced with a fake is **never** reported as a
  verified result. See `VERIFICATION_STATUS.md`.

---

## 6. Tracing

Every step, tool call and model call is recorded — the brief requires it, which makes the
trace a graded artifact rather than a debugging aid.

- Emit through `dinewise.trace.recorder`. Never `print`, never bare `logging` for anything a
  reader of the trace would want.
- Model calls record model, purpose, tokens, cost, latency, attempt number, and
  `fallback_from` when the routing table substituted a model. **Silent model substitution is
  a defect.**
- Tool calls record a result digest and a short preview, not the full payload. A fetched menu
  page would drown the trace.
- Branch points emit a `DecisionEvent` with a real `because`, not a restatement of the
  choice. "escalate_to_web because 2 of 8 candidates have hours older than the 7-day TTL and
  the requested date is a public holiday" is useful; "escalate_to_web because escalation was
  needed" is not.
- `from_cassette` is set on replayed tool calls, so a replayed run can never be mistaken for
  a live one.

---

## 7. Style

- Line length 100. `ruff format` decides; do not argue with it.
- Type everything. `mypy --strict` passes today and stays passing.
- **Comments explain *why*, never *what*.** The code says what. A comment earns its place by
  recording a decision, a trade-off, or a non-obvious constraint — the PgBouncer
  prepared-statement note in `config.py` is the model.
- Docstrings on modules and public functions. Module docstrings say what the module is *for*
  and what was decided.
- No commented-out code. Git remembers.

---

## 8. Directory ownership during parallel work

One owner per directory. Do not edit outside yours; if you need a change elsewhere, say so
rather than making it.

| Workstream | Owns |
|---|---|
| WS-1 OSM ingest | `src/dinewise/kb/sources/osm.py`, `tests/unit/test_osm_*.py` |
| WS-2a Site fetcher | `src/dinewise/kb/sources/site.py`, `tests/unit/test_site_fetch*.py` |
| WS-3b Eval cases | `evals/cases/` (YAML only) |
| WS-4 UI | `ui/` |
| WS-5 Infra | `Dockerfile.*`, `railway.toml`, `.github/workflows/` |
| WS-11 Fixtures | `evals/fixtures/` |
| WS-13 Baselines | `evals/baselines/` |
| Integration owner | `src/dinewise/schemas/`, and all cross-module wiring |
