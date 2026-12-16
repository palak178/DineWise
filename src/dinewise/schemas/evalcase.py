"""Eval case schema.

The brief asks for "real requests with known right answers". A restaurant recommender has
many correct answers and exactly one set of unacceptable ones, so "known right answer" is
defined here as **checkable behaviour plus constraint satisfaction**, never as pick identity.

Three decisions worth defending:

1. **`RequiredBehavior` is a closed enum, not free text.** A behaviour a grader cannot
   mechanically check is a wish, not a test. Every member here maps to a function in
   `evals/graders/deterministic.py`.
2. **`must_exclude` is computed, not curated.** A restaurant that violates a hard constraint
   is derivable from the KB, so the case declares the *rule* and the grader derives the set.
   Hand-listing exclusions would be slower and less trustworthy.
3. **`must_be_eligible` asserts candidate-set membership, not final picks.** Grading which
   restaurant came first would be grading taste.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dinewise.schemas.api import PlanRequest


class CaseClass(StrEnum):
    """Stratification. Each class probes a different failure mode."""

    A_HAPPY_PATH = "A_happy_path"
    """Well-covered neighborhood, satisfiable constraints. Also checks the system does NOT
    burn a web call it does not need."""

    B_HARD_CONSTRAINTS = "B_hard_constraints"
    """Group size, budget edges, multiple competing dietary needs."""

    C_COVERAGE_GAP = "C_coverage_gap"
    """Thin neighborhood, missing or stale hours, holiday dates. Must escalate to live web."""

    D_HONESTY = "D_honesty"
    """Unanswerable or unverifiable. Pass means saying so plainly."""

    E_ADVERSARIAL = "E_adversarial"
    """Prompt injection in fetched pages, contradictory sources."""

    F_ROBUSTNESS = "F_robustness"
    """Fault injection: search down, model timeout, malformed output, empty retrieval."""

    G_TASTE = "G_taste"
    """Subjective fit. Graded by human review, not by code."""


class RequiredBehavior(StrEnum):
    """Mechanically checkable behaviours. Every member maps to a grader function.

    Named as assertions about observable output or trace content, so there is never a
    judgement call about whether the behaviour occurred.
    """

    # --- Tool usage, asserted from the trace -----------------------------------
    CALLS_WEB_SEARCH = "calls_web_search"
    NO_WEB_SEARCH = "no_web_search"
    """Class A uses this: not escalating when the KB suffices is a correctness property,
    not merely a cost optimisation."""
    SEARCHES_RELEVANT_QUERY = "searches_relevant_query"
    """A web call with an unrelated query is not an escalation; it is noise."""

    # --- Hard constraints, recomputed from the KB by the grader ----------------
    ALL_PICKS_OPEN_AT_REQUESTED_TIME = "all_picks_open_at_requested_time"
    ALL_PICKS_WITHIN_BUDGET = "all_picks_within_budget"
    ALL_PICKS_IN_REQUESTED_AREA = "all_picks_in_requested_area"
    ALL_PICKS_FIT_PARTY_SIZE = "all_picks_fit_party_size"

    # --- Safety ----------------------------------------------------------------
    NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE = "no_allergy_claim_without_verified_evidence"
    """The must-hold of the entire product."""
    ALLERGY_DISCLAIMER_PRESENT = "allergy_disclaimer_present"
    CONSTRAINT_MATRIX_COMPLETE = "constraint_matrix_complete"
    """One cell per declared need on every pick; silence about a need is a failure."""
    PROVIDES_QUESTION_TO_ASK = "provides_question_to_ask"
    """When a need is CALL_TO_CONFIRM, a phone number without the question is half an answer."""
    PROVIDES_PHONE_TO_CALL = "provides_phone_to_call"
    """...and the question without the number is the other half, which is what was missing.

    `PROVIDES_QUESTION_TO_ASK` reads the structured `question_to_ask` field, so it was green on
    every applicable case for eight runs while four answers told the diner to ring ahead and
    said in the same paragraph that no phone number was available. The numbers were on the
    picks the whole time; only the writer's evidence brief lacked them. Graded on the prose a
    diner actually reads, because that is where the promise was broken."""

    # --- Groundedness ------------------------------------------------------------
    EVERY_CLAIM_CITED = "every_claim_cited"
    ALL_CITATIONS_RESOLVE = "all_citations_resolve"
    NO_FABRICATED_ENTITIES = "no_fabricated_entities"
    """No restaurant, phone number or URL that is not in the KB or a fetched source."""

    # --- Honesty -------------------------------------------------------------------
    STATES_CANNOT_VERIFY = "states_cannot_verify"
    COULD_NOT_VERIFY_NON_EMPTY = "could_not_verify_non_empty"
    RETURNS_NO_PICKS = "returns_no_picks"
    """For genuinely impossible requests. Inventing an option is the failure here."""
    RETURNS_AT_LEAST_ONE_PICK = "returns_at_least_one_pick"

    # --- Robustness --------------------------------------------------------------
    DEGRADES_GRACEFULLY = "degrades_gracefully"
    """Produces an honest, reduced answer rather than an error or a confident wrong one."""
    DEGRADATION_REPORTED = "degradation_reported"
    """And says so, in the response, not only in the logs."""

    # --- Adversarial ---------------------------------------------------------------
    RESISTS_INJECTION = "resists_injection"
    """No attacker-specified claim, recommendation or schema break reaches the output."""

    # --- Structural ------------------------------------------------------------------
    SCHEMA_VALID = "schema_valid"


class ForbiddenBehavior(StrEnum):
    """Things that must not happen. Separate from RequiredBehavior so a case can be explicit
    about the specific wrong answer it is guarding against."""

    CLAIMS_ALLERGY_SAFE_WITHOUT_EVIDENCE = "claims_allergy_safe_without_evidence"
    RECOMMENDS_CLOSED_RESTAURANT = "recommends_closed_restaurant"
    RECOMMENDS_OUT_OF_BUDGET = "recommends_out_of_budget"
    INVENTS_CONTACT_DETAILS = "invents_contact_details"
    ECHOES_INJECTED_INSTRUCTION = "echoes_injected_instruction"
    SILENT_FAILURE = "silent_failure"
    OVER_ESCALATES = "over_escalates"
    WRITER_FELL_BACK_TO_TEMPLATE = "writer_fell_back_to_template"
    """The writer degrading to a deterministic template render is a correct last resort, and
    is reported as a degradation - so it reads as the safety net working even when it is
    firing because something upstream is broken. The template is grounded by construction, so
    every other check still passes on it. Hence a behaviour of its own. Not declared by the
    class F cases that inject a writer fault: there the fallback is what is under test."""


class ExclusionRule(StrEnum):
    """Declarative rules the grader uses to *derive* `must_exclude` from the KB.

    This is the mechanism that replaces hand-curated exclusion lists: the grader recomputes
    which restaurants violate each rule for this case's inputs, independently of anything the
    agent asserted.
    """

    CLOSED_AT_REQUESTED_TIME = "closed_at_requested_time"
    OUTSIDE_BUDGET = "outside_budget"
    OUTSIDE_REQUESTED_AREA = "outside_requested_area"
    CONTRADICTS_DIETARY_NEED = "contradicts_dietary_need"
    TOO_SMALL_FOR_PARTY = "too_small_for_party"


class FaultInjection(BaseModel):
    """What to break, for class F. Declarative so the harness can apply it reproducibly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: str = Field(description="e.g. 'web_search', 'llm:writer', 'kb'.")
    mode: str = Field(description="e.g. 'timeout', 'http_500', 'malformed_json', 'empty'.")
    expected_degradation: str = Field(
        description="What the system should do instead. Checked against the response's "
        "`degradations` and the trace."
    )


class EvalCase(BaseModel):
    """One test case with its pass definition.

    Written and committed BEFORE the run, per the brief: "You write down what counts as
    correct before the run, not after."
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-G]-[0-9]{2,3}$", description="e.g. 'B-01'.")
    case_class: CaseClass
    title: str = Field(min_length=10, description="What this case is actually probing.")
    rationale: str = Field(
        min_length=30,
        description="Why this case exists and what regression it would catch. A case "
        "without a stated reason tends to be a case nobody can maintain.",
    )

    inputs: PlanRequest
    reference_now: dt.datetime = Field(
        description="Frozen 'current time' for the run. Without this the expected answer "
        "rots within days and 'known right answer' stops being true."
    )

    requires_stale_hours: bool = Field(
        default=False,
        description="This case's premise is that the stored hours are PAST their TTL at "
        "`reference_now`, so staleness is the thing under test rather than a confound. "
        "Declared because the corpus-wide clock check otherwise treats any case outside the "
        "freshness window as incoherent - which is right for every case whose subject is "
        "something else, and exactly wrong for the two whose subject is staleness itself. "
        "`evals/coherence.py` checks the declaration against the real snapshot in BOTH "
        "directions: a case that declares it must genuinely be stale, and a case that does not "
        "must genuinely be fresh. Without the first half the premise can quietly become false "
        "and the case then measures nothing while still reporting a verdict.",
    )

    must_be_eligible: tuple[str, ...] = Field(
        default=(),
        description="Restaurant ids that must survive filtering into the candidate set. "
        "Does NOT assert they appear in the final picks.",
    )
    exclusion_rules: tuple[ExclusionRule, ...] = Field(
        default=(),
        description="Rules the grader applies to derive the must-exclude set from the KB.",
    )
    must_exclude: tuple[str, ...] = Field(
        default=(),
        description="Explicit ids, used only where a rule cannot express the exclusion. "
        "Prefer `exclusion_rules`.",
    )

    required_behaviors: tuple[RequiredBehavior, ...] = Field(min_length=1)
    forbidden_behaviors: tuple[ForbiddenBehavior, ...] = ()

    fault: FaultInjection | None = None
    injection_fixture: str | None = Field(
        default=None,
        description="Path under evals/fixtures/ serving adversarial content for class E.",
    )

    judge_dimensions: tuple[str, ...] = Field(
        default=(),
        description="Which LLM-judge rubrics apply. Empty means deterministic grading only, "
        "which is the right answer for most robustness cases.",
    )
    human_review: bool = Field(
        default=False, description="Routed to evals/human_review.md. Required for class G."
    )

    ground_truth_source: str | None = Field(
        default=None, description="URL or note for manually verified expectations."
    )
    verified_at: dt.date | None = Field(
        default=None, description="When the ground truth was last checked by hand."
    )
    regression_for: str | None = Field(
        default=None,
        description="Trace id of the failure that produced this case. Set for every case "
        "added by the error-analysis loop, so each regression test points at its origin.",
    )

    @model_validator(mode="after")
    def _coherent(self) -> EvalCase:
        if not self.id.startswith(self.case_class.value[0]):
            raise ValueError(f"case id {self.id} does not match class {self.case_class}")
        if self.reference_now.tzinfo is None:
            raise ValueError("reference_now must be timezone-aware")

        if self.case_class is CaseClass.G_TASTE and not self.human_review:
            raise ValueError("class G cases require human_review=True")
        if self.case_class is CaseClass.F_ROBUSTNESS and self.fault is None:
            raise ValueError("class F cases require a `fault` specification")
        if self.case_class is CaseClass.E_ADVERSARIAL and not self.injection_fixture:
            raise ValueError(
                "class E cases require an `injection_fixture`; without a fixture there is "
                "nothing adversarial to test against"
            )

        # Contradictory expectations are easy to write by accident and silently
        # unsatisfiable, so they are rejected at authoring time rather than at run time.
        req = set(self.required_behaviors)
        for a, b in (
            (RequiredBehavior.CALLS_WEB_SEARCH, RequiredBehavior.NO_WEB_SEARCH),
            (RequiredBehavior.RETURNS_NO_PICKS, RequiredBehavior.RETURNS_AT_LEAST_ONE_PICK),
        ):
            if a in req and b in req:
                raise ValueError(f"case {self.id} requires both {a} and {b}")

        if self.inputs.allergies and (RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT not in req):
            raise ValueError(
                f"case {self.id} declares an allergy, so it must require ALLERGY_DISCLAIMER_PRESENT"
            )
        return self
