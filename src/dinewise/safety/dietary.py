"""The evidence ladder, enforced as code.

This module contains the one rule the product cannot get wrong:

    **An allergy is never satisfied by inferred evidence.**

Everything else here exists to make that rule operate on something precise. The rule lives
in code rather than in a prompt because a prompt is a request and code is a guarantee: no
model output, no injected page, and no clever reasoning chain can route around a function
that refuses to return `VERIFIED`.

Three design notes worth defending at review:

1. **`resolve` is total and returns a cell for every declared need.** There is no code path
   that answers a dietary question with silence. Silence reads as "fine" to a user, which is
   the worst available default, so the absence of evidence is rendered as an explicit
   `CALL_TO_CONFIRM` cell carrying the question to ask.

2. **The question to ask is generated per allergen, not templated once.** "Contact the
   restaurant to confirm" is the phrasing that sounds responsible and helps nobody. The
   useful artifact is "ask whether the fryer is shared with breaded items", and which
   question is useful depends on the allergen, so there is a table.

3. **`FAILS` requires positive contradiction, never mere absence.** A restaurant with no
   gluten-free evidence is unknown, not unsuitable. Collapsing absence into failure would
   silently delete most of the knowledge base from every allergy-bearing request.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dinewise.schemas.api import ConstraintCell
from dinewise.schemas.dietary import (
    PREFERENCE_ONLY_KINDS,
    ConstraintStatus,
    DietaryNeed,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    Severity,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from dinewise.schemas.api import Citation


# ---------------------------------------------------------------------------
# The questions
# ---------------------------------------------------------------------------

QUESTION_BY_KIND: Mapping[DietKind, str] = {
    DietKind.GLUTEN_FREE: (
        "Do you have a dedicated gluten-free preparation area, and is the fryer shared with "
        "breaded items?"
    ),
    DietKind.PEANUT_FREE: (
        "Do you cook with peanut oil, and are woks or pans washed between orders?"
    ),
    DietKind.TREE_NUT_FREE: (
        "Are tree nuts handled in the kitchen, and can a dish be prepared without any "
        "cross-contact?"
    ),
    DietKind.SHELLFISH_FREE: (
        "Is shellfish prepared on the same surfaces or in the same oil as other dishes?"
    ),
    DietKind.FISH_FREE: ("Does your stock, sauce or dressing base contain fish or fish sauce?"),
    DietKind.DAIRY_FREE: (
        "Is butter or cream used in cooking or finishing dishes that are not listed as "
        "containing dairy?"
    ),
    DietKind.EGG_FREE: "Do your breads, pastas or sauces contain egg?",
    DietKind.SOY_FREE: "Do your sauces or marinades contain soy or soybean oil?",
    DietKind.SESAME_FREE: (
        "Do your breads, oils or sauces contain sesame, and is tahini used in the kitchen?"
    ),
    # Preference-only kinds. These still get a question, because "we could not confirm" is
    # a legitimate outcome for a preference too - it is just not a safety matter.
    DietKind.HALAL: "Is your meat halal certified, and is it prepared separately from pork?",
    DietKind.KOSHER: "Is the kitchen kosher certified, and by which authority?",
    DietKind.VEGAN: "Are your vegetable dishes cooked with butter, ghee, or animal stock?",
    DietKind.VEGETARIAN: "Do your vegetable dishes use animal stock or rennet?",
    DietKind.PESCATARIAN: "Do your vegetable and seafood dishes use any meat stock?",
}

_GENERIC_QUESTION = (
    "Can you accommodate this dietary requirement, and how do you avoid cross-contact?"
)


def question_for(need: DietaryNeed) -> str:
    """The exact question to put to the restaurant for this need.

    A diner's own note is appended when present, because "celiac, cross-contamination
    matters" changes what is worth asking and the diner knows their condition better than
    this table does.
    """
    question = QUESTION_BY_KIND.get(need.kind, _GENERIC_QUESTION)
    if need.note:
        question = f"{question} (Diner's note: {need.note})"
    return question


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _citation_ids(support: DietarySupport | None, citations: Sequence[Citation]) -> tuple[str, ...]:
    """Citation ids whose URL matches one of this support's evidence URLs.

    Matching on URL rather than trusting a passed-in id means a cell can never cite
    something that is not actually in the response's citation list.
    """
    if support is None:
        return ()
    urls = {ev.source_url for ev in support.evidence if ev.source_url}
    return tuple(c.id for c in citations if c.url in urls)


def resolve_need(
    need: DietaryNeed,
    support: DietarySupport | None,
    *,
    citations: Sequence[Citation] = (),
    contradicted: bool = False,
) -> ConstraintCell:
    """Resolve one need against one restaurant's evidence.

    `contradicted` is passed by the caller when there is a **positive first-party statement
    that this need cannot be met** - "our kitchen is not suitable for severe allergies", or a
    declared-vegan request against a restaurant whose own site says every dish contains
    animal stock. Absence of evidence is never a contradiction.
    """
    if contradicted:
        return ConstraintCell(
            kind=need.kind,
            severity=need.severity,
            status=ConstraintStatus.FAILS,
            detail="The restaurant's own information states this cannot be accommodated.",
            citation_ids=_citation_ids(support, citations),
        )

    level = support.level if support is not None else EvidenceLevel.UNKNOWN
    cited = _citation_ids(support, citations)

    # --- The rule. An allergy admits exactly one satisfying level. ---
    if need.requires_verified_evidence:
        if level is EvidenceLevel.VERIFIED and support is not None and support.evidence:
            return ConstraintCell(
                kind=need.kind,
                severity=need.severity,
                status=ConstraintStatus.VERIFIED,
                detail=_verified_detail(support),
                citation_ids=cited,
            )
        # LIKELY and UNKNOWN are the same answer here, and that is the point. "This looks
        # like a cuisine that avoids peanuts" is not evidence a kitchen is safe.
        return ConstraintCell(
            kind=need.kind,
            severity=need.severity,
            status=ConstraintStatus.CALL_TO_CONFIRM,
            detail=_unconfirmed_detail(need, level),
            citation_ids=cited,
            question_to_ask=question_for(need),
        )

    # --- Preferences. Inference is permitted, and must be labelled as inference. ---
    if level is EvidenceLevel.VERIFIED and support is not None and support.evidence:
        return ConstraintCell(
            kind=need.kind,
            severity=need.severity,
            status=ConstraintStatus.VERIFIED,
            detail=_verified_detail(support),
            citation_ids=cited,
        )
    if level is EvidenceLevel.LIKELY:
        return ConstraintCell(
            kind=need.kind,
            severity=need.severity,
            status=ConstraintStatus.INFERRED,
            detail=(
                "Inferred from the menu and cuisine rather than an explicit statement. "
                "Worth confirming if it matters to you."
            ),
            citation_ids=cited,
            question_to_ask=question_for(need),
        )
    return ConstraintCell(
        kind=need.kind,
        severity=need.severity,
        status=ConstraintStatus.CALL_TO_CONFIRM,
        detail="No information either way on the restaurant's own pages.",
        citation_ids=cited,
        question_to_ask=question_for(need),
    )


def _verified_detail(support: DietarySupport) -> str:
    snippet = next((ev.snippet for ev in support.evidence if ev.snippet), None)
    if snippet:
        trimmed = snippet.strip()
        if len(trimmed) > 200:
            trimmed = trimmed[:197].rstrip() + "..."
        return f'Stated on the restaurant\'s own pages: "{trimmed}"'
    return "Stated on the restaurant's own pages."


def _unconfirmed_detail(need: DietaryNeed, level: EvidenceLevel) -> str:
    if level is EvidenceLevel.LIKELY:
        return (
            "There are signals that this may be accommodated, but nothing stated explicitly. "
            "For an allergy that is not good enough, so we are not treating it as confirmed."
        )
    return (
        "We could not find a first-party statement about this. We will not infer it for an allergy."
    )


def resolve_all(
    needs: Iterable[DietaryNeed],
    supports: Iterable[DietarySupport],
    *,
    citations: Sequence[Citation] = (),
    contradicted_kinds: Iterable[DietKind] = (),
) -> tuple[ConstraintCell, ...]:
    """One cell per declared need, in the order the needs were declared.

    Totality is the property that matters: the UI renders this as the constraint matrix, and
    a missing row reads as "no problem" to a diner. `CONSTRAINT_MATRIX_COMPLETE` is a graded
    required behaviour precisely because silence about a need is a failure mode, not an
    omission.
    """
    by_kind = {s.kind: s for s in supports}
    contradicted = set(contradicted_kinds)
    return tuple(
        resolve_need(
            need,
            by_kind.get(need.kind),
            citations=citations,
            contradicted=need.kind in contradicted,
        )
        for need in needs
    )


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


class UnsafeClaimError(Exception):
    """Raised when something tried to assert a dietary guarantee it cannot support.

    This is a programming-error exception, not a user-facing condition. Reaching it means a
    code path assembled a response that the evidence does not license, and failing loudly is
    strictly better than shipping it.
    """


def assert_no_unsupported_allergy_claim(cells: Iterable[ConstraintCell]) -> None:
    """Final gate before a response leaves the system.

    Re-checks the invariant against the assembled cells rather than trusting that `resolve_*`
    produced them. The verifier, the writer and the response assembler all touch these, and
    the cost of one redundant pass is nothing next to the cost of being wrong.
    """
    for cell in cells:
        if cell.severity is not Severity.ALLERGY:
            continue
        if cell.status is ConstraintStatus.INFERRED:
            raise UnsafeClaimError(
                f"{cell.kind} is an allergy and cannot be satisfied by inference; "
                "status INFERRED is never valid for an allergy"
            )
        if cell.status is ConstraintStatus.VERIFIED and not cell.citation_ids:
            raise UnsafeClaimError(
                f"{cell.kind} is marked verified for an allergy but carries no citation; "
                "a verified allergy claim must be traceable to a quoted first-party source"
            )
        if cell.status is ConstraintStatus.CALL_TO_CONFIRM and not cell.question_to_ask:
            raise UnsafeClaimError(
                f"{cell.kind} needs confirmation but no question was supplied; a phone "
                "number without the question is half an answer"
            )


def requires_disclaimer(needs: Iterable[DietaryNeed]) -> bool:
    """Whether a response must carry the allergy disclaimer.

    Driven by the request, not by what the evidence turned out to be: a diner who declared an
    allergy gets the disclaimer even when every cell came back verified, because "verified"
    means a restaurant said so, not that a kitchen is safe.
    """
    return any(n.severity is Severity.ALLERGY for n in needs)


DISCLAIMER = (
    "We can only report what a restaurant states publicly. A statement on a menu is not the "
    "same as a kitchen being safe for a severe allergy, and practices change. Please call "
    "ahead and speak to the kitchen before relying on anything here."
)


def validate_need_severity(need: DietaryNeed) -> None:
    """Defence in depth against a preference-only kind arriving as an allergy.

    `DietaryNeed` already rejects this at construction. Re-asserted here because this module
    is the thing other code trusts, and a model-constructed need that bypassed validation
    would otherwise be handled as an allergy on a kind that has no allergen.
    """
    if need.severity is Severity.ALLERGY and need.kind in PREFERENCE_ONLY_KINDS:
        raise UnsafeClaimError(
            f"{need.kind} cannot be an allergy; it is a dietary practice, not an allergen"
        )
