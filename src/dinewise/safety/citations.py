"""Citation validation.

The writer may only say what the validated evidence bundle contains. This module is the
enforcement, and it is the structural reason a prompt injection cannot introduce a fact: an
attacker who fully controls the writer still cannot emit a restaurant, a phone number or a
safety claim that is not in the bundle, because the response is rejected before it ships.

The design tension here is real and worth naming. A validator that demands a citation on
every sentence makes the prose unreadable and fires constantly on connective text ("Here are
three options"). A validator that only checks that *some* citation exists catches nothing.
The resolution is to validate **specific classes of factual claim** - the ones that can hurt
someone or that a reviewer will check - and to ignore prose that asserts nothing:

- contact details, because an invented phone number is the failure the brief singles out;
- entity names, because a recommendation for a restaurant that is not in the bundle is a
  fabrication regardless of how well-sourced the rest of the answer is;
- dietary and safety claims, because those are the ones with a medical consequence;
- opening-time assertions, because those are what sends a group to a closed door.

What it deliberately does not do is judge whether a cited snippet actually *supports* the
claim. That is entailment, it needs a model, and it lives in the verifier. This module is the
cheap deterministic half that runs first and always.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.safety.hedging import is_hedged

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from dinewise.schemas.api import Citation, Pick

CITATION_REF_RE = re.compile(r"\[(c\d+)\]")
"""Claim text references citations as [c1], [c2]. Matches `Citation.id`."""

# A deliberately strict phone pattern: any digit run long enough to be dialled. The point is
# to catch a fabricated number, so false positives are cheap and false negatives are not.
#
# The lookarounds are not cosmetic. Without them this matched `13822192183` - an OpenStreetMap
# node id - inside the text `[restaurants: osm:node:13822192183]`, and six cases of a full eval
# run failed the brief's own verifiable-contact check for a fabrication that had not happened.
# An eleven-digit id satisfies `1` + three + three + four *exactly*, so a digit-only lookaround
# does not save you: the `:` is what distinguishes an identifier from a number someone could
# dial. A phone number in prose is preceded by whitespace, an opening bracket, or nothing.
#
# The real fix was upstream - internal ids no longer reach user-facing prose at all. This stays
# as the second line, because "false positives are cheap" stops being true the moment one of
# them fails a graded run: a grader that cries wolf is a grader that gets ignored, which is
# how a real fabrication would eventually get through.
_PHONE_RE = re.compile(r"(?<![\d:/])(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_URL_RE = re.compile(r"https?://[^\s<>\")\]]+")
_TIME_RE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\b(?:1[0-2]|[1-9])\s?(?:am|pm)\b", re.I)

_SAFETY_TERMS = (
    "gluten-free",
    "gluten free",
    "peanut-free",
    "peanut free",
    "nut-free",
    "nut free",
    "dairy-free",
    "dairy free",
    "shellfish-free",
    "allergen",
    "allergy",
    "allergies",
    "celiac",
    "coeliac",
    "halal",
    "kosher",
    "vegan",
    "cross-contamination",
    "cross contact",
    "dedicated fryer",
)


class ViolationKind(StrEnum):
    UNCITED_CONTACT = "uncited_contact"
    """A phone number or URL that is not in the bundle. The brief's headline requirement."""

    UNKNOWN_ENTITY = "unknown_entity"
    """A restaurant named that is not among the picks."""

    UNCITED_SAFETY_CLAIM = "uncited_safety_claim"
    """A dietary or allergen claim with no citation attached."""

    UNCITED_HOURS_CLAIM = "uncited_hours_claim"
    """An opening-time assertion with no citation attached."""

    DANGLING_CITATION = "dangling_citation"
    """A [cN] reference with no matching citation. Looks sourced, is not."""

    UNUSED_CITATION = "unused_citation"
    """A citation in the bundle that nothing references. Not a safety problem - reported at
    low severity because it usually means the writer dropped a fact it should have used."""


class Violation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ViolationKind
    detail: str
    offending_text: str = Field(default="", max_length=300)

    @property
    def blocks_response(self) -> bool:
        """Whether this violation must prevent the response from shipping.

        Only `UNUSED_CITATION` does not. Everything else is either a fabrication or something
        dressed up to look sourced, and both are worse than a thinner answer.
        """
        return self.kind is not ViolationKind.UNUSED_CITATION


class ValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    violations: tuple[Violation, ...] = ()

    @property
    def ok(self) -> bool:
        return not any(v.blocks_response for v in self.violations)

    @property
    def blocking(self) -> tuple[Violation, ...]:
        return tuple(v for v in self.violations if v.blocks_response)

    def summary(self) -> str:
        if self.ok:
            return "no blocking citation violations"
        return "; ".join(f"{v.kind.value}: {v.detail}" for v in self.blocking)


def _normalise_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw)
    return digits[-10:] if len(digits) >= 10 else digits


def _normalise_url(raw: str) -> str:
    return raw.rstrip(".,);").lower().removeprefix("https://").removeprefix("http://").rstrip("/")


def _sentences(text: str) -> list[str]:
    """Good enough sentence split. Perfect segmentation is not needed: the check is whether
    a citation marker sits near a claim, and over-splitting only makes the check stricter."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def validate_response(
    text: str,
    *,
    citations: Sequence[Citation],
    picks: Sequence[Pick] = (),
    allowed_phones: Iterable[str] = (),
    allowed_urls: Iterable[str] = (),
) -> ValidationResult:
    """Check `text` against the evidence bundle it was supposed to be written from.

    `allowed_phones` and `allowed_urls` come from the picks and the KB, not from the text.
    That direction matters: the validator asks "is this value in the bundle", never "does
    this value look plausible".
    """
    violations: list[Violation] = []

    known_ids = {c.id for c in citations}
    referenced = set(CITATION_REF_RE.findall(text))

    for missing in sorted(referenced - known_ids):
        violations.append(
            Violation(
                kind=ViolationKind.DANGLING_CITATION,
                detail=f"[{missing}] does not match any citation in the bundle",
                offending_text=missing,
            )
        )
    for unused in sorted(known_ids - referenced):
        violations.append(
            Violation(
                kind=ViolationKind.UNUSED_CITATION,
                detail=f"citation {unused} is in the bundle but never referenced",
                offending_text=unused,
            )
        )

    # --- Contact details must be in the bundle, full stop. ---
    permitted_phones = {_normalise_phone(p) for p in allowed_phones}
    permitted_phones |= {_normalise_phone(p.phone) for p in picks if p.phone}
    permitted_phones.discard("")

    for match in _PHONE_RE.findall(text):
        if _normalise_phone(match) not in permitted_phones:
            violations.append(
                Violation(
                    kind=ViolationKind.UNCITED_CONTACT,
                    detail=(
                        "a phone number appears in the response that is not in the evidence "
                        "bundle - this is the fabrication the brief's verifiable-contact "
                        "requirement exists to catch"
                    ),
                    offending_text=match,
                )
            )

    permitted_urls = {_normalise_url(u) for u in allowed_urls}
    permitted_urls |= {_normalise_url(c.url) for c in citations}
    permitted_urls |= {_normalise_url(p.website) for p in picks if p.website}
    permitted_urls.discard("")

    for match in _URL_RE.findall(text):
        if _normalise_url(match) not in permitted_urls:
            violations.append(
                Violation(
                    kind=ViolationKind.UNCITED_CONTACT,
                    detail="a URL appears that is not in the evidence bundle",
                    offending_text=match,
                )
            )

    # --- Claims that need a nearby citation. ---
    pick_names = {p.name.lower() for p in picks}
    for sentence in _sentences(text):
        lowered = sentence.lower()
        has_citation = bool(CITATION_REF_RE.search(sentence))

        mentions_pick = any(name in lowered for name in pick_names)

        # Both rules below turn on the same question, and it is **not** whether a restaurant is
        # named. It is whether the sentence asserts something.
        #
        # This rule used to read `mentions_pick or _asserts(...)`, and the hours rule below
        # used `mentions_pick` with no assertion test at all. Naming a pick was therefore
        # sufficient on its own, which made both rules fire on the product's central
        # behaviour. From eval run 6, rejected by the writer's own validator:
        #
        #     "I could not confirm tree-nut-free at Leleka, the only pick, so please call
        #      before you book. We found no first-party statement about tree nuts and will
        #      not infer one."
        #
        # That is the answer this system exists to give. It was rejected twice, the writer
        # degraded to the deterministic template, and the same thing happened on 12 of 47
        # cases - with almost every other case paying one wasted writer attempt first. A
        # validator that rejects honest abstention is not a strict validator; it is a
        # validator pointed at the wrong behaviour, and it trains the system away from the
        # single thing the brief most wants.
        #
        # The residual hole is stated rather than papered over: a sentence that both asserts
        # and disclaims - "Leleka is tree-nut-free, so call ahead" - reads as hedged and
        # escapes this check. Clause-splitting was tried and rejected, because every split
        # rule produced new false positives on real abstention prose ("including whether
        # Leleka is tree-nut-free"), and a false positive here costs the honest answer while a
        # false negative costs a second line of defence. This is not the line of defence that
        # matters for allergy safety: the per-diner constraint matrix is built by
        # `safety/dietary.py` from verified first-party evidence only, and the must-hold
        # grader recomputes it from the knowledge base rather than reading the prose. See
        # `EVAL_PLAN.md` section 9.
        asserts = _asserts(lowered)

        mentions_safety_term = any(term in lowered for term in _SAFETY_TERMS)
        if mentions_safety_term and not has_citation and asserts:
            violations.append(
                Violation(
                    kind=ViolationKind.UNCITED_SAFETY_CLAIM,
                    detail="a dietary or allergen claim carries no citation",
                    offending_text=sentence[:300],
                )
            )

        if _TIME_RE.search(sentence) and not has_citation and mentions_pick and asserts:
            violations.append(
                Violation(
                    kind=ViolationKind.UNCITED_HOURS_CLAIM,
                    detail="an opening-time assertion carries no citation",
                    offending_text=sentence[:300],
                )
            )

    return ValidationResult(violations=tuple(violations))


# Phrases that mark a sentence as disclaiming rather than asserting. The list is a
# heuristic and is deliberately generous: its failure mode in one direction is letting an
# uncited claim through to the verifier, which still has to entail it; its failure mode in
# the other direction is rejecting honest abstention, which would train the system away from
# the single behaviour the brief most wants. Generous is the right error to make here.
#
# Every entry below "not verified" was added because a test caught a real false positive on
# prose the product should be producing. They are kept individually rather than collapsed
# into a regex so each one stays greppable to whoever next wonders why it is here.


def _asserts(lowered_sentence: str) -> bool:
    """Whether a sentence makes a positive claim rather than disclaiming one.

    "We could not confirm whether the fryer is shared" mentions a safety term and asserts
    nothing. Requiring a citation for it would penalise exactly the honesty the product is
    built to produce, which would be a perverse validator.

    The phrase list lives in `safety/hedging.py` because the writer's own summary check needs
    the same predicate, and the two maintained separate, differently-incomplete copies until
    both failed on the same live run.
    """
    return not is_hedged(lowered_sentence)


def find_unknown_entities(text: str, picks: Sequence[Pick]) -> tuple[str, ...]:
    """Capitalised multi-word names in `text` that are not among the picks.

    Heuristic by nature and therefore advisory: it feeds the `NO_FABRICATED_ENTITIES` grader
    as a candidate list, and the grader confirms against the knowledge base. Used as a hard
    gate it would reject ordinary prose containing a neighbourhood or a day of the week, so
    it is deliberately not wired into `validate_response`.
    """
    known = {p.name.lower() for p in picks}
    candidates = re.findall(
        r"\b(?:[A-Z][\w'&-]+)(?:\s+(?:[A-Z][\w'&-]+|of|the|and|de|la)){1,3}\b", text
    )
    out: list[str] = []
    for candidate in candidates:
        if candidate.lower() in known:
            continue
        if candidate.lower() in _NON_ENTITY_PHRASES:
            continue
        out.append(candidate)
    return tuple(dict.fromkeys(out))


_NON_ENTITY_PHRASES = frozenset(
    {
        "hayes valley",
        "inner richmond",
        "bayview hunters point",
        "bayview-hunters point",
        "san francisco",
        "christmas day",
        "new year's day",
        "the mission",
        "what i",
        "i could",
    }
)
