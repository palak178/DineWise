"""Dietary needs and the evidence ladder.

The single most consequential design decision in this product lives here: **a dietary
preference and an allergy are not the same kind of thing**, and conflating them is the
worst failure mode available to a restaurant recommender.

- A *preference* (vegan, halal, kosher) may be satisfied by inference — "this is an Indian
  restaurant with many vegetarian mains" is a reasonable thing to say, provided it is
  labelled as inferred.
- An *allergy* (celiac, peanut, shellfish) may **never** be satisfied by inference. Getting
  it wrong sends someone to hospital. It requires an explicit first-party statement, or the
  product says plainly that it cannot confirm and hands over the phone number.

That rule is enforced in `dinewise.safety.dietary` as code, not as a prompt instruction, so
no model output can override it. The enums here exist so the rule has something precise to
operate on.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dinewise.schemas.provenance import Provenanced


class DietKind(StrEnum):
    """A dietary axis a diner can have a need along.

    Deliberately named for what must be *absent or present in the food*, not for the
    diner's identity, because that is what a kitchen can actually answer.
    """

    # Ethical / religious / lifestyle — never allergies (see PREFERENCE_ONLY_KINDS).
    VEGETARIAN = "vegetarian"
    VEGAN = "vegan"
    HALAL = "halal"
    KOSHER = "kosher"
    PESCATARIAN = "pescatarian"

    # Avoidances that may be a preference, an intolerance, or a true allergy.
    GLUTEN_FREE = "gluten_free"
    DAIRY_FREE = "dairy_free"
    PEANUT_FREE = "peanut_free"
    TREE_NUT_FREE = "tree_nut_free"
    SHELLFISH_FREE = "shellfish_free"
    FISH_FREE = "fish_free"
    EGG_FREE = "egg_free"
    SOY_FREE = "soy_free"
    SESAME_FREE = "sesame_free"


PREFERENCE_ONLY_KINDS: frozenset[DietKind] = frozenset(
    {
        DietKind.VEGETARIAN,
        DietKind.VEGAN,
        DietKind.HALAL,
        DietKind.KOSHER,
        DietKind.PESCATARIAN,
    }
)
"""Kinds that cannot be an allergy. Someone may keep halal *and* have a wheat allergy, but
'halal' itself is not an allergen — treating it as one would misrepresent both."""


class Severity(StrEnum):
    """How bad it is to get this wrong. Drives the evidence bar, in code."""

    PREFERENCE = "preference"
    """Ethical, religious or taste-based. May be satisfied by labelled inference."""

    ALLERGY = "allergy"
    """Medical. Requires explicit first-party evidence or an honest 'cannot confirm'."""


class EvidenceLevel(StrEnum):
    """How well a restaurant's support for a diet is evidenced.

    This is the ladder. `safety.dietary` decides what each level may be used for; it is a
    deliberate design choice that the levels are coarse — a numeric confidence score would
    invite threshold-tuning on a question that should be categorical.
    """

    VERIFIED = "verified"
    """An explicit first-party statement, with a quoted snippet and resolvable URL.
    Example: a menu page reading 'dedicated gluten-free fryer', or 'certified halal'."""

    LIKELY = "likely"
    """Inferred from cuisine or menu composition. Usable for preferences, never allergies,
    and must be surfaced to the user as inferred."""

    UNKNOWN = "unknown"
    """No evidence either way. Never a basis for any claim."""


class DietaryNeed(BaseModel):
    """One diner's need along one axis. Part of the request, set by the questionnaire."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: DietKind
    severity: Severity
    note: str | None = Field(
        default=None,
        max_length=300,
        description="Free text from the diner, e.g. 'celiac, cross-contamination matters'. "
        "Shown to the user and passed to the agent, but never used to relax a hard rule.",
    )

    @model_validator(mode="after")
    def _severity_is_coherent(self) -> DietaryNeed:
        if self.severity is Severity.ALLERGY and self.kind in PREFERENCE_ONLY_KINDS:
            raise ValueError(
                f"{self.kind} cannot have severity=allergy; it is a dietary practice, "
                "not an allergen. Record the allergen itself (e.g. peanut_free) separately."
            )
        return self

    @property
    def requires_verified_evidence(self) -> bool:
        """The whole safety rule, in one place."""
        return self.severity is Severity.ALLERGY


class DietarySupport(BaseModel):
    """A restaurant's evidenced support for one dietary axis. Lives in the KB.

    **`supported` is a separate axis from `level`, and conflating them was a real bug.** The
    ladder has three rungs - verified, likely, unknown - and deliberately no "contradicted"
    rung, because "we do not offer gluten-free bread" is a *verified* statement whose value
    happens to be negative. Modelling a contradiction as a fourth level would break the
    ordering every `min(level, ...)` merge depends on, and would make a refusal outrank a
    confirmation or vice versa depending on where it landed in the enum.

    Before this field existed, `kb.extract.find_contradictions` computed refusals, `merge_pages`
    carried them, and `apply_enrichment` silently dropped them - so `ConstraintStatus.FAILS`
    was reachable in `safety.dietary` and unreachable in practice, and a restaurant that had
    said no in writing was indistinguishable from one that had never been asked.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: DietKind
    level: EvidenceLevel
    supported: bool = Field(
        default=True,
        description="Whether the evidence says this diet IS accommodated. `False` marks a "
        "first-party statement that it is not - 'we do not offer gluten-free bread'. "
        "Orthogonal to `level`, which says how well evidenced the statement is.",
    )
    evidence: tuple[Provenanced[str], ...] = Field(
        default=(),
        description="Supporting statements. Each carries source, URL, timestamp and the "
        "verbatim snippet.",
    )

    @model_validator(mode="after")
    def _verified_requires_quoted_first_party_evidence(self) -> DietarySupport:
        """`verified` is the level that can get someone hurt, so it is the level with teeth.

        Without this check, `verified` would be an assertion. With it, `verified` is a
        claim that something quotable exists behind it — and the near-miss extraction
        tests in tests/unit/test_dietary_extraction.py depend on this refusing to construct.
        """
        if self.level is EvidenceLevel.VERIFIED:
            if not self.evidence:
                raise ValueError(
                    f"DietarySupport(kind={self.kind}, level=verified) requires at least "
                    "one piece of evidence"
                )
            for ev in self.evidence:
                if not ev.snippet:
                    raise ValueError(
                        f"verified evidence for {self.kind} must carry a quoted snippet"
                    )
                if not ev.source_url:
                    raise ValueError(
                        f"verified evidence for {self.kind} must carry a resolvable URL"
                    )
        return self


class ConstraintStatus(StrEnum):
    """Per-diner, per-axis outcome shown in the UI constraint matrix.

    Four states rather than a boolean, because 'we don't know' and 'no' are different
    answers and collapsing them is how a recommender ends up implying safety it cannot show.
    """

    VERIFIED = "verified"
    """Satisfied, with first-party evidence."""

    INFERRED = "inferred"
    """Satisfied on inference. Only legitimate for preferences; labelled as inferred."""

    CALL_TO_CONFIRM = "call_to_confirm"
    """We could not verify this and will not guess. The UI shows the phone number and the
    exact question to ask. This is the correct answer for an allergy without evidence."""

    FAILS = "fails"
    """Positively contradicted by evidence."""
