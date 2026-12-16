"""A published refusal must reach the diner as a refusal.

The chain this suite covers was broken in the middle for most of the project's life:
`find_contradictions` found refusals, `merge_pages` carried them, `resolve_need` knew how to
render one - and `apply_enrichment` dropped them, so `ConstraintStatus.FAILS` was reachable in
the safety layer and unreachable in the product. Every test here asserts one link of that
chain, because the bug was invisible at both ends and only existed in between.

The distinction being protected is small to write and large to experience: "they have said no
in writing" saves a diner a phone call, and "nobody has said" is worth making one. Collapsing
them into "call to confirm" is not a safety failure - it is never unsafe to phone - but it is a
product that knows something and does not say it.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.kb.enrich import _merge_contradictions, apply_enrichment
from dinewise.kb.extract import ExtractedPage
from dinewise.safety.dietary import resolve_all, resolve_need
from dinewise.schemas import (
    Confidence,
    ConstraintStatus,
    DietaryNeed,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    Provenanced,
    Restaurant,
    Severity,
    SourceKind,
)

FETCHED_AT = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.UTC)
URL = "https://example.invalid/allergens"


def _evidence(text: str) -> Provenanced[str]:
    return Provenanced[str](
        value=text,
        source=SourceKind.SITE,
        source_url=URL,
        fetched_at=FETCHED_AT,
        confidence=Confidence.HIGH,
        snippet=text,
    )


def _restaurant() -> Restaurant:
    """A minimal real `Restaurant`. Website and phone are always present because the schema
    refuses a row without them, and a fixture that could reach the KB must not model one that
    cannot exist."""
    return Restaurant(
        id="osm:node:1",
        name="Test Kitchen",
        lat=37.76,
        lon=-122.42,
        neighborhood="mission",
        website=_evidence("https://example.invalid"),
        phone=_evidence("+14155550100"),
        built_at=FETCHED_AT,
    )


def _page(**kw: object) -> ExtractedPage:
    base: dict[str, object] = {"url": URL, "fetched_at": FETCHED_AT}
    base.update(kw)
    return ExtractedPage.model_validate(base)


class TestTheModel:
    def test_support_is_positive_by_default(self) -> None:
        """Every row written before this field existed meant "yes", so the default has to mean
        yes or the migration would silently invert the whole knowledge base."""
        support = DietarySupport(kind=DietKind.VEGAN, level=EvidenceLevel.LIKELY)
        assert support.supported is True

    def test_a_refusal_is_a_verified_statement_not_a_fourth_level(self) -> None:
        """The ladder's order is load-bearing - `merge_pages` takes `min(level, ...)`. A
        `contradicted` member would have to sort somewhere in that order and there is no
        correct place for it, so the negative value lives on its own axis."""
        refusal = DietarySupport(
            kind=DietKind.GLUTEN_FREE,
            level=EvidenceLevel.VERIFIED,
            supported=False,
            evidence=(_evidence("We do not offer gluten-free bread."),),
        )
        assert refusal.level is EvidenceLevel.VERIFIED
        assert refusal.supported is False
        assert {level.value for level in EvidenceLevel} == {"verified", "likely", "unknown"}

    def test_a_refusal_still_needs_a_quote(self) -> None:
        """It is stored as `verified`, so the existing "verified requires evidence" validator
        applies to it unchanged - which is the main practical argument for modelling a refusal
        this way rather than as a new level."""
        with pytest.raises(ValueError, match="requires at least one"):
            DietarySupport(kind=DietKind.GLUTEN_FREE, level=EvidenceLevel.VERIFIED, supported=False)


class TestEnrichmentCarriesTheRefusal:
    def test_a_contradiction_becomes_an_unsupported_statement(self) -> None:
        """The link that was missing. `apply_enrichment` wrote only `extracted.dietary`."""
        page = _page(
            contradictions={DietKind.GLUTEN_FREE: _evidence("We do not offer gluten-free bread.")}
        )
        supports = _merge_contradictions(page)
        assert len(supports) == 1
        assert supports[0].kind is DietKind.GLUTEN_FREE
        assert supports[0].supported is False

    def test_a_positive_statement_wins_over_a_refusal_on_the_same_axis(self) -> None:
        """A page carrying both is usually a menu with a gluten-free section plus a
        cross-contamination disclaimer. The section is the more specific claim; the disclaimer
        is already handled by the extractor's hedge rules, which downgrade rather than negate."""
        page = _page(
            dietary=(
                DietarySupport(
                    kind=DietKind.GLUTEN_FREE,
                    level=EvidenceLevel.VERIFIED,
                    evidence=(_evidence("We keep a dedicated gluten-free fryer."),),
                ),
            ),
            contradictions={DietKind.GLUTEN_FREE: _evidence("We do not offer gluten-free bread.")},
        )
        supports = _merge_contradictions(page)
        assert len(supports) == 1
        assert supports[0].supported is True

    def test_refusals_on_other_axes_survive_alongside_support(self) -> None:
        page = _page(
            dietary=(
                DietarySupport(
                    kind=DietKind.VEGAN,
                    level=EvidenceLevel.VERIFIED,
                    evidence=(_evidence("Our whole menu is vegan."),),
                ),
            ),
            contradictions={DietKind.HALAL: _evidence("We do not serve halal meat.")},
        )
        by_kind = {s.kind: s for s in _merge_contradictions(page)}
        assert by_kind[DietKind.VEGAN].supported is True
        assert by_kind[DietKind.HALAL].supported is False

    def test_a_page_with_no_contradictions_is_passed_through_untouched(self) -> None:
        dietary = (
            DietarySupport(
                kind=DietKind.VEGAN,
                level=EvidenceLevel.VERIFIED,
                evidence=(_evidence("Our whole menu is vegan."),),
            ),
        )
        page = _page(dietary=dietary)
        # Equality, not identity: Pydantic rebuilds the tuple when it validates the page, so
        # `is` would be asserting an implementation detail of the model rather than the
        # property that matters - that nothing was added, removed or altered.
        assert _merge_contradictions(page) == page.dietary

    def test_apply_enrichment_writes_the_refusal_onto_the_restaurant(self) -> None:
        """End of the link: the refusal has to reach `Restaurant.dietary`, which is what the
        build writes to the database. This is the exact assertion that was missing."""
        page = _page(
            contradictions={DietKind.GLUTEN_FREE: _evidence("We do not offer gluten-free bread.")}
        )
        enriched = apply_enrichment(_restaurant(), page)
        assert [s.supported for s in enriched.dietary] == [False]


class TestTheDinerIsTold:
    def test_a_refusal_resolves_to_fails_not_call_to_confirm(self) -> None:
        """The whole point. `call_to_confirm` sends someone to the phone to be told what the
        website already said."""
        need = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
        cell = resolve_need(need, None, contradicted=True)
        assert cell.status is ConstraintStatus.FAILS

    def test_absence_of_evidence_is_still_not_a_contradiction(self) -> None:
        """The inverse error, and the more dangerous one: telling a diner a restaurant has
        refused when it has simply never published anything would send them elsewhere on a
        fact nobody stated."""
        need = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
        cell = resolve_need(need, None, contradicted=False)
        assert cell.status is ConstraintStatus.CALL_TO_CONFIRM
        assert cell.question_to_ask

    def test_resolve_all_routes_only_the_contradicted_axis_to_fails(self) -> None:
        needs = (
            DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
        )
        cells = {
            cell.kind: cell
            for cell in resolve_all(needs, (), contradicted_kinds=(DietKind.GLUTEN_FREE,))
        }
        assert cells[DietKind.GLUTEN_FREE].status is ConstraintStatus.FAILS
        assert cells[DietKind.HALAL].status is ConstraintStatus.CALL_TO_CONFIRM

    def test_a_refusal_is_a_refusal_for_a_preference_too(self) -> None:
        """A vegan diner told "we do not serve vegan food" has the same information need as a
        coeliac one. The severity changes what evidence may *satisfy* a need, never whether a
        published refusal counts."""
        need = DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE)
        assert resolve_need(need, None, contradicted=True).status is ConstraintStatus.FAILS
