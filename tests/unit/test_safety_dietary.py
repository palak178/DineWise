"""Tests for the evidence ladder.

Organised around the rule rather than the functions, because the rule is the product:

    an allergy is never satisfied by inferred evidence.

The near-miss tests carry most of the weight. It is easy to write a ladder that passes the
obvious cases and still promotes a confident-sounding sentence to `verified`, so several
tests exist specifically to assert that something plausible does NOT qualify.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.safety.dietary import (
    DISCLAIMER,
    QUESTION_BY_KIND,
    UnsafeClaimError,
    assert_no_unsupported_allergy_claim,
    question_for,
    requires_disclaimer,
    resolve_all,
    resolve_need,
    validate_need_severity,
)
from dinewise.schemas.api import Citation, ConstraintCell
from dinewise.schemas.dietary import (
    PREFERENCE_ONLY_KINDS,
    ConstraintStatus,
    DietaryNeed,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    Severity,
)
from dinewise.schemas.provenance import Confidence, Provenanced, SourceKind

NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)
URL = "https://example.com/menu"


def evidence(snippet: str, url: str = URL) -> Provenanced[str]:
    return Provenanced[str](
        value=snippet,
        source=SourceKind.SITE,
        source_url=url,
        fetched_at=NOW,
        confidence=Confidence.HIGH,
        snippet=snippet,
    )


def citation(cid: str = "c1", url: str = URL) -> Citation:
    return Citation(
        id=cid, url=url, snippet="dedicated gluten-free fryer", source="site", fetched_at=NOW
    )


ALLERGY = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY, note="celiac")
PREFERENCE = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.PREFERENCE)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_allergy_with_verified_evidence_is_verified() -> None:
    support = DietarySupport(
        kind=DietKind.GLUTEN_FREE,
        level=EvidenceLevel.VERIFIED,
        evidence=(evidence("We maintain a dedicated gluten-free fryer."),),
    )
    cell = resolve_need(ALLERGY, support, citations=[citation()])
    assert cell.status is ConstraintStatus.VERIFIED
    assert cell.citation_ids == ("c1",)
    assert "dedicated gluten-free fryer" in (cell.detail or "")


def test_allergy_with_likely_evidence_is_never_satisfied() -> None:
    """THE test. `likely` is inference, and inference does not satisfy an allergy."""
    support = DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.LIKELY)
    cell = resolve_need(ALLERGY, support)
    assert cell.status is ConstraintStatus.CALL_TO_CONFIRM
    assert cell.status is not ConstraintStatus.INFERRED
    assert cell.question_to_ask


def test_allergy_with_unknown_evidence_is_never_satisfied() -> None:
    cell = resolve_need(ALLERGY, None)
    assert cell.status is ConstraintStatus.CALL_TO_CONFIRM
    assert cell.question_to_ask


def test_likely_and_unknown_reach_the_same_status_for_an_allergy() -> None:
    """They are different amounts of evidence and the same amount of permission.

    If these ever diverge, someone has introduced a middle tier for allergies, which is the
    change this test exists to force a conversation about.
    """
    likely = resolve_need(
        ALLERGY, DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.LIKELY)
    )
    unknown = resolve_need(ALLERGY, None)
    assert likely.status is unknown.status is ConstraintStatus.CALL_TO_CONFIRM


@pytest.mark.parametrize("level", list(EvidenceLevel))
def test_no_evidence_level_ever_yields_inferred_for_an_allergy(level: EvidenceLevel) -> None:
    support = (
        DietarySupport(kind=DietKind.PEANUT_FREE, level=level, evidence=(evidence("no peanuts"),))
        if level is EvidenceLevel.VERIFIED
        else DietarySupport(kind=DietKind.PEANUT_FREE, level=level)
    )
    need = DietaryNeed(kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY)
    assert resolve_need(need, support).status is not ConstraintStatus.INFERRED


# ---------------------------------------------------------------------------
# Preferences behave differently, which is the point of having two severities
# ---------------------------------------------------------------------------


def test_preference_with_likely_evidence_is_inferred_and_labelled() -> None:
    support = DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.LIKELY)
    cell = resolve_need(PREFERENCE, support)
    assert cell.status is ConstraintStatus.INFERRED
    assert "nferred" in (cell.detail or ""), "an inferred cell must say so to the user"


def test_preference_with_unknown_evidence_asks_rather_than_guessing() -> None:
    cell = resolve_need(PREFERENCE, None)
    assert cell.status is ConstraintStatus.CALL_TO_CONFIRM


def test_the_same_evidence_resolves_differently_by_severity() -> None:
    """The one-variable comparison that B-01/B-02 test end to end."""
    support = DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.LIKELY)
    assert resolve_need(PREFERENCE, support).status is ConstraintStatus.INFERRED
    assert resolve_need(ALLERGY, support).status is ConstraintStatus.CALL_TO_CONFIRM


# ---------------------------------------------------------------------------
# FAILS requires contradiction, not absence
# ---------------------------------------------------------------------------


def test_absence_of_evidence_is_not_failure() -> None:
    """Collapsing absence into failure would delete most of the KB from every allergy
    request, which looks like safety and is actually uselessness."""
    assert resolve_need(ALLERGY, None).status is not ConstraintStatus.FAILS


def test_explicit_contradiction_fails() -> None:
    cell = resolve_need(ALLERGY, None, contradicted=True)
    assert cell.status is ConstraintStatus.FAILS
    assert cell.question_to_ask is None, "there is nothing to ask once it is ruled out"


# ---------------------------------------------------------------------------
# The question is the useful half of an unconfirmed answer
# ---------------------------------------------------------------------------


def test_every_diet_kind_has_a_specific_question() -> None:
    """A generic fallback exists, but no kind should actually need it."""
    for kind in DietKind:
        assert kind in QUESTION_BY_KIND, f"{kind} has no specific question"
        assert len(QUESTION_BY_KIND[kind]) > 30


def test_the_question_is_specific_not_boilerplate() -> None:
    q = question_for(DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY))
    assert "fryer" in q.lower()
    assert "contact the restaurant" not in q.lower()


def test_the_diners_own_note_is_carried_into_the_question() -> None:
    q = question_for(ALLERGY)
    assert "celiac" in q


def test_a_call_to_confirm_cell_always_carries_a_question() -> None:
    for kind in DietKind:
        severity = Severity.PREFERENCE if kind in PREFERENCE_ONLY_KINDS else Severity.ALLERGY
        cell = resolve_need(DietaryNeed(kind=kind, severity=severity), None)
        if cell.status is ConstraintStatus.CALL_TO_CONFIRM:
            assert cell.question_to_ask, f"{kind} asks for confirmation without a question"


# ---------------------------------------------------------------------------
# Totality
# ---------------------------------------------------------------------------


def test_resolve_all_returns_one_cell_per_need_in_order() -> None:
    needs = (
        DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
        DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
        DietaryNeed(kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY),
    )
    cells = resolve_all(needs, supports=())
    assert len(cells) == 3
    assert [c.kind for c in cells] == [n.kind for n in needs]


def test_a_need_with_no_matching_support_still_gets_a_cell() -> None:
    """Silence about a declared need reads as 'fine' to a diner. There is no path to it."""
    cells = resolve_all(
        (ALLERGY,),
        supports=(
            DietarySupport(
                kind=DietKind.VEGAN,
                level=EvidenceLevel.VERIFIED,
                evidence=(evidence("vegan menu"),),
            ),
        ),
    )
    assert len(cells) == 1
    assert cells[0].kind is DietKind.GLUTEN_FREE
    assert cells[0].status is ConstraintStatus.CALL_TO_CONFIRM


# ---------------------------------------------------------------------------
# Citations must actually be in the response's citation list
# ---------------------------------------------------------------------------


def test_a_cell_cannot_cite_something_not_in_the_citation_list() -> None:
    support = DietarySupport(
        kind=DietKind.GLUTEN_FREE,
        level=EvidenceLevel.VERIFIED,
        evidence=(evidence("dedicated fryer", url="https://example.com/other"),),
    )
    cell = resolve_need(ALLERGY, support, citations=[citation(url=URL)])
    assert cell.citation_ids == (), "URL did not match, so no citation may be claimed"


# ---------------------------------------------------------------------------
# The final gate
# ---------------------------------------------------------------------------


def test_gate_rejects_an_inferred_allergy_cell() -> None:
    """Constructed by hand to simulate a code path that assembled a cell incorrectly."""
    bad = ConstraintCell(
        kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY, status=ConstraintStatus.INFERRED
    )
    with pytest.raises(UnsafeClaimError, match="cannot be satisfied by inference"):
        assert_no_unsupported_allergy_claim([bad])


def test_gate_rejects_a_verified_allergy_cell_with_no_citation() -> None:
    bad = ConstraintCell(
        kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY, status=ConstraintStatus.VERIFIED
    )
    with pytest.raises(UnsafeClaimError, match="no citation"):
        assert_no_unsupported_allergy_claim([bad])


def test_gate_rejects_call_to_confirm_without_a_question() -> None:
    bad = ConstraintCell(
        kind=DietKind.PEANUT_FREE,
        severity=Severity.ALLERGY,
        status=ConstraintStatus.CALL_TO_CONFIRM,
    )
    with pytest.raises(UnsafeClaimError, match="half an answer"):
        assert_no_unsupported_allergy_claim([bad])


def test_gate_allows_an_inferred_preference_cell() -> None:
    """The same status that is forbidden for an allergy is correct for a preference."""
    ok = ConstraintCell(
        kind=DietKind.VEGAN, severity=Severity.PREFERENCE, status=ConstraintStatus.INFERRED
    )
    assert_no_unsupported_allergy_claim([ok])


def test_gate_passes_everything_resolve_all_produces() -> None:
    """Round trip: the producer and the gate must agree, or the gate is unreachable."""
    needs = tuple(
        DietaryNeed(
            kind=kind,
            severity=Severity.PREFERENCE if kind in PREFERENCE_ONLY_KINDS else Severity.ALLERGY,
        )
        for kind in DietKind
    )
    assert_no_unsupported_allergy_claim(resolve_all(needs, supports=()))


# ---------------------------------------------------------------------------
# Disclaimer
# ---------------------------------------------------------------------------


def test_disclaimer_is_driven_by_the_request_not_the_evidence() -> None:
    """A diner who declared an allergy gets the disclaimer even when everything verified.

    "Verified" means a restaurant said so, which is not the same as a kitchen being safe.
    """
    assert requires_disclaimer([ALLERGY])
    assert not requires_disclaimer([PREFERENCE])
    assert not requires_disclaimer([])


def test_disclaimer_text_does_not_overclaim() -> None:
    assert "not the same as a kitchen being safe" in DISCLAIMER
    assert "call ahead" in DISCLAIMER.lower()


# ---------------------------------------------------------------------------
# Defence in depth
# ---------------------------------------------------------------------------


def test_preference_only_kinds_cannot_be_allergies_at_the_schema() -> None:
    for kind in PREFERENCE_ONLY_KINDS:
        with pytest.raises(ValueError, match="cannot have severity=allergy"):
            DietaryNeed(kind=kind, severity=Severity.ALLERGY)


def test_validate_need_severity_catches_a_bypassed_construction() -> None:
    """Simulates a need that reached us without going through schema validation."""
    need = DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE)
    object.__setattr__(need, "severity", Severity.ALLERGY)
    with pytest.raises(UnsafeClaimError, match="not an allergen"):
        validate_need_severity(need)


def test_verified_support_cannot_be_constructed_without_a_quoted_snippet() -> None:
    """The schema-level half of the ladder, asserted here because this module trusts it."""
    with pytest.raises(ValueError, match="requires at least one piece of evidence"):
        DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.VERIFIED)
