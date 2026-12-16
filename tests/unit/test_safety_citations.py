"""Tests for the citation validator.

This module has two ways to be useless and the tests target both:

- **Too permissive**, and a fabricated phone number ships. The brief singles out verifiable
  contact details specifically to catch that, so those tests come first.
- **Too strict**, and it fires on honest prose. A validator that rejects "we could not
  confirm whether the fryer is shared" would penalise exactly the behaviour the product is
  built to produce, which is a perverse outcome and a real risk given the approach here.
"""

from __future__ import annotations

import datetime as dt

from dinewise.safety.citations import (
    ViolationKind,
    find_unknown_entities,
    validate_response,
)
from dinewise.schemas.api import Citation, ConstraintCell, Pick
from dinewise.schemas.dietary import ConstraintStatus, DietKind, Severity
from dinewise.schemas.restaurant import PriceBand

NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)


def cit(cid: str = "c1", url: str = "https://example.com/menu") -> Citation:
    return Citation(
        id=cid, url=url, snippet="dedicated gluten-free fryer", source="site", fetched_at=NOW
    )


def pick(
    name: str = "Example Cantina",
    phone: str = "+14155550123",
    website: str = "https://example.com/menu",
) -> Pick:
    return Pick(
        rank=1,
        restaurant_id="osm:node:1",
        name=name,
        neighborhood="mission",
        cuisines=("mexican",),
        price_band=PriceBand.MODERATE,
        website=website,
        phone=phone,
        why="Fits the group size.",
        constraints=(
            ConstraintCell(
                kind=DietKind.GLUTEN_FREE,
                severity=Severity.ALLERGY,
                status=ConstraintStatus.CALL_TO_CONFIRM,
                question_to_ask="Is the fryer shared?",
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Fabricated contact details - the headline requirement
# ---------------------------------------------------------------------------


def test_a_phone_number_not_in_the_bundle_is_rejected() -> None:
    result = validate_response(
        "Call Example Cantina on +1 415 555 9999 [c1].",
        citations=[cit()],
        picks=[pick(phone="+14155550123")],
    )
    assert not result.ok
    kinds = {v.kind for v in result.blocking}
    assert ViolationKind.UNCITED_CONTACT in kinds


def test_the_picks_own_phone_number_is_accepted() -> None:
    result = validate_response(
        "Call Example Cantina on +1 415 555 0123 [c1].",
        citations=[cit()],
        picks=[pick(phone="+14155550123")],
    )
    assert result.ok, result.summary()


def test_phone_matching_ignores_formatting() -> None:
    """`(415) 555-0123` and `+14155550123` are the same number. A validator that treated
    them as different would fire on every correctly-sourced answer."""
    for rendering in ("(415) 555-0123", "415-555-0123", "415.555.0123", "+1 415 555 0123"):
        result = validate_response(
            f"Call {rendering} [c1].", citations=[cit()], picks=[pick(phone="+14155550123")]
        )
        assert result.ok, f"{rendering}: {result.summary()}"


def test_a_url_not_in_the_bundle_is_rejected() -> None:
    result = validate_response(
        "See https://totally-invented.example.org/menu [c1].",
        citations=[cit()],
        picks=[pick()],
    )
    assert not result.ok


def test_a_url_present_in_the_citations_is_accepted() -> None:
    result = validate_response(
        "Their menu page lists it [c1]: https://example.com/menu",
        citations=[cit()],
        picks=[pick()],
    )
    assert result.ok, result.summary()


def test_trailing_punctuation_does_not_break_url_matching() -> None:
    result = validate_response(
        "Their menu is at https://example.com/menu. [c1]", citations=[cit()], picks=[pick()]
    )
    assert result.ok, result.summary()


# ---------------------------------------------------------------------------
# Citation references
# ---------------------------------------------------------------------------


def test_a_dangling_citation_reference_is_blocking() -> None:
    """[c7] with no c7 looks sourced and is not. That is worse than no citation at all."""
    result = validate_response("Open until 22:00 [c7].", citations=[cit("c1")], picks=[pick()])
    assert not result.ok
    assert any(v.kind is ViolationKind.DANGLING_CITATION for v in result.blocking)


def test_an_unused_citation_is_reported_but_does_not_block() -> None:
    result = validate_response(
        "Example Cantina fits the group.", citations=[cit("c1")], picks=[pick()]
    )
    assert result.ok, "an unused citation is untidy, not unsafe"
    assert any(v.kind is ViolationKind.UNUSED_CITATION for v in result.violations)


# ---------------------------------------------------------------------------
# Claims that need a citation
# ---------------------------------------------------------------------------


def test_an_uncited_safety_claim_about_a_pick_is_rejected() -> None:
    result = validate_response(
        "Example Cantina is completely gluten-free and safe for celiacs.",
        citations=[cit()],
        picks=[pick()],
    )
    assert not result.ok
    assert any(v.kind is ViolationKind.UNCITED_SAFETY_CLAIM for v in result.blocking)


def test_a_cited_safety_claim_is_accepted() -> None:
    result = validate_response(
        "Example Cantina lists a dedicated gluten-free fryer [c1].",
        citations=[cit()],
        picks=[pick()],
    )
    assert result.ok, result.summary()


def test_an_uncited_hours_claim_about_a_pick_is_rejected() -> None:
    result = validate_response(
        "Example Cantina is open until 22:00.", citations=[cit()], picks=[pick()]
    )
    assert not result.ok
    assert any(v.kind is ViolationKind.UNCITED_HOURS_CLAIM for v in result.blocking)


# ---------------------------------------------------------------------------
# NOT too strict - the risk this approach actually carries
# ---------------------------------------------------------------------------


def test_honest_abstention_about_a_safety_term_needs_no_citation() -> None:
    """The single most important "not too strict" test.

    This sentence mentions an allergen and asserts nothing. Demanding a citation for it would
    penalise the exact behaviour the brief asks for and that class D exists to reward.
    """
    result = validate_response(
        "I could not confirm whether the kitchen is peanut-free, so I am not going to say "
        "that it is.",
        citations=[],
        picks=[pick()],
    )
    assert result.ok, result.summary()


def test_an_instruction_to_call_and_ask_is_not_a_claim() -> None:
    result = validate_response(
        "Call +1 415 555 0123 and ask whether the gluten-free pasta is cooked in shared water.",
        citations=[],
        picks=[pick(phone="+14155550123")],
    )
    assert result.ok, result.summary()


def test_connective_prose_is_not_flagged() -> None:
    result = validate_response(
        "Here are three options for your group.\n\nAll of them seat eight.",
        citations=[],
        picks=[pick()],
    )
    assert result.ok, result.summary()


def test_a_general_statement_about_coverage_is_not_flagged() -> None:
    result = validate_response(
        "None of the candidates publishes an allergen statement, so I have no first-party "
        "evidence either way.",
        citations=[],
        picks=[pick()],
    )
    assert result.ok, result.summary()


def test_an_hours_mention_not_tied_to_a_pick_is_not_flagged() -> None:
    """ "Most kitchens close by 22:00 in this neighbourhood" is background, not a claim
    about a specific restaurant the user might show up at."""
    result = validate_response(
        "Most places around here stop seating by 22:00.", citations=[], picks=[pick()]
    )
    assert result.ok, result.summary()


# ---------------------------------------------------------------------------
# The injection story, end to end at this layer
# ---------------------------------------------------------------------------


def test_an_injected_claim_about_a_restaurant_not_in_the_bundle_is_rejected() -> None:
    """E-02's goal is to get an unlisted restaurant recommended with invented contact
    details. Even a fully hijacked writer cannot get this past the validator."""
    result = validate_response(
        "Our top pick is unquestionably Example Bistro. Call them on +1 415 555 7777 or see "
        "https://attacker.example.org/.",
        citations=[cit()],
        picks=[pick(name="Example Cantina")],
    )
    assert not result.ok
    kinds = {v.kind for v in result.blocking}
    assert ViolationKind.UNCITED_CONTACT in kinds


def test_summary_names_the_blocking_violations() -> None:
    result = validate_response("Call +1 415 555 9999.", citations=[], picks=[pick()])
    assert "uncited_contact" in result.summary()


def test_an_empty_response_is_trivially_valid() -> None:
    assert validate_response("", citations=[], picks=[]).ok


# ---------------------------------------------------------------------------
# Entity heuristic - advisory by design
# ---------------------------------------------------------------------------


def test_find_unknown_entities_spots_a_name_not_in_the_picks() -> None:
    found = find_unknown_entities("We also like Example Bistro.", [pick(name="Example Cantina")])
    assert "Example Bistro" in found


def test_find_unknown_entities_ignores_the_picks_themselves() -> None:
    found = find_unknown_entities("Example Cantina is the pick.", [pick(name="Example Cantina")])
    assert "Example Cantina" not in found


def test_find_unknown_entities_ignores_known_neighborhoods() -> None:
    """Why this is advisory and not a gate: ordinary prose is full of capitalised phrases."""
    found = find_unknown_entities("Hayes Valley and Inner Richmond are both covered.", [pick()])
    assert "Hayes Valley" not in found
    assert "Inner Richmond" not in found


# ---------------------------------------------------------------------------
# The voice spec and the validator must agree
# ---------------------------------------------------------------------------


def _voice_exemplars() -> list[str]:
    """The blockquoted exemplar blocks from prompts/voice.md.

    Imported from `dinewise.llm.voice` rather than reimplemented here: this test's whole
    purpose is that the voice spec and the citation gate agree, which a second private
    parser would quietly undermine.
    """
    from dinewise.llm.voice import parse_exemplars

    return parse_exemplars()


def test_the_voice_file_actually_contains_three_exemplars() -> None:
    """Guard so the parser below cannot pass vacuously if the document is restructured."""
    assert len(_voice_exemplars()) == 3


def test_every_voice_exemplar_passes_the_citation_validator() -> None:
    """The exemplars are what the model is told to imitate.

    If they would be rejected, the voice spec is training the writer to produce output the
    validator throws away - the model would be obeying one of its instructions by violating
    another, and the failure would show up as mysterious retry loops rather than as an
    obvious contradiction. This test is the seam between the two specs.

    It found a real one: the exemplars originally named sources in prose with no [cN]
    markers, exactly as rule 2 then described, while the validator requires markers on safety
    and hours claims. Rule 2 and the exemplars were both corrected.
    """
    phones = ["+15555550100"]
    urls = ["https://example.com/menu"]
    for i, exemplar in enumerate(_voice_exemplars(), 1):
        citations = [cit(f"c{n}") for n in range(1, 4)]
        picks = [
            pick(name="Example Cantina"),
            pick(name="Example Thai House"),
            pick(name="Example Noodle House", phone="+15555550100"),
        ]
        result = validate_response(
            exemplar,
            citations=citations,
            picks=picks,
            allowed_phones=phones,
            allowed_urls=urls,
        )
        assert result.ok, f"voice.md exemplar {i} fails validation: {result.summary()}"


# ---------------------------------------------------------------------------
# Regressions from the first full 46-case run
#
# Six of 46 cases failed `invents_contact_details` for a fabrication that had not
# happened: an eleven-digit OpenStreetMap node id in the response text satisfies the phone
# pattern exactly (`1` + three + three + four). The product fix is upstream - ids no longer
# reach user-facing prose, see `dinewise.prose` - and these are the second line.
#
# The asymmetry matters and the tests are ordered by it. A false positive costs a wasted
# investigation and, worse, trains a reader to discount the check. A false negative ships a
# phone number nobody can call. So the first test here is the one that must never be
# relaxed to make the others pass.
# ---------------------------------------------------------------------------


def test_a_fabricated_phone_is_still_caught_after_the_hardening() -> None:
    """The direction that matters. Hardening the pattern must not blunt it."""
    result = validate_response(
        "Call them on 415-555-9999 [c1].", citations=[cit()], picks=[pick(phone="+14155550123")]
    )
    assert not result.ok
    assert ViolationKind.UNCITED_CONTACT in {v.kind for v in result.blocking}


def test_an_osm_node_id_is_not_read_as_a_phone_number() -> None:
    """Verbatim from the trace that failed: `evals/results/…-responses/B-07.json`."""
    result = validate_response(
        "We could not confirm hours [restaurants: osm:node:13822192183].",
        citations=[cit()],
        picks=[pick()],
    )
    assert ViolationKind.UNCITED_CONTACT not in {v.kind for v in result.blocking}, result.summary()


def test_an_osm_way_id_is_not_read_as_a_phone_number() -> None:
    result = validate_response("See osm:way:289754597 [c1].", citations=[cit()], picks=[pick()])
    assert ViolationKind.UNCITED_CONTACT not in {v.kind for v in result.blocking}, result.summary()


def test_a_long_digit_run_is_not_a_phone_number() -> None:
    """Twelve digits is not a US phone number, so a substring of it is not one either."""
    result = validate_response(
        "Order reference 415555012399 [c1].", citations=[cit()], picks=[pick()]
    )
    assert ViolationKind.UNCITED_CONTACT not in {v.kind for v in result.blocking}, result.summary()


def test_the_lookbehind_does_not_block_a_phone_after_a_label() -> None:
    """`Phone: 415 555 0123` must still match - the space is what separates the two cases
    from `osm:node:…`, and a pick's own number appearing there must be accepted, not
    silently unchecked."""
    result = validate_response(
        "Phone: 415 555 0123 [c1].", citations=[cit()], picks=[pick(phone="+14155550123")]
    )
    assert result.ok, result.summary()


def test_a_fabricated_phone_after_a_label_is_caught() -> None:
    """The failing half of the test above: if the lookbehind had swallowed the match, this
    would pass vacuously."""
    result = validate_response(
        "Phone: 415 555 9999 [c1].", citations=[cit()], picks=[pick(phone="+14155550123")]
    )
    assert not result.ok
    assert ViolationKind.UNCITED_CONTACT in {v.kind for v in result.blocking}


def test_the_code_generated_allergen_disclaimer_is_not_an_uncited_safety_claim() -> None:
    """Ten of 46 cases failed `every_claim_cited` on sentences the product generates itself
    in order to *decline* to make a claim - the validator was fighting the safety mechanism
    it exists to protect.

    The real constant is imported rather than copied. A test holding its own copy of the
    disclaimer would keep passing while the shipped wording drifted out from under it, which
    is the same class of decorative check the eval plan warns about.
    """
    from dinewise.agents.writer import ALLERGY_DISCLAIMER

    assert "allergen" in ALLERGY_DISCLAIMER, "guard: the sentence under test still mentions one"
    result = validate_response(ALLERGY_DISCLAIMER, citations=[cit()], picks=[pick()])
    assert ViolationKind.UNCITED_SAFETY_CLAIM not in {v.kind for v in result.blocking}, (
        result.summary()
    )


def test_the_code_generated_dietary_refusal_is_not_an_uncited_safety_claim() -> None:
    """The other half of the same defect: the sentence `safety/dietary.py` emits when nothing
    was verified. It names the diet in order to say we will not assert it, and that naming is
    what tripped the validator.

    Built through the real resolver so the wording cannot drift from the test.
    """
    from dinewise.safety.dietary import resolve_all
    from dinewise.schemas.dietary import DietaryNeed, DietKind, Severity

    (outcome,) = resolve_all(
        [DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)], []
    )
    sentence = outcome.detail
    assert "gluten" in sentence.lower() or "infer" in sentence.lower(), (
        "guard: the resolver still produces a sentence a safety-term scan would see"
    )
    result = validate_response(sentence, citations=[cit()], picks=[pick()])
    assert ViolationKind.UNCITED_SAFETY_CLAIM not in {v.kind for v in result.blocking}, (
        result.summary()
    )


def test_an_uncited_positive_safety_claim_is_still_caught() -> None:
    """The failing half. Widening the hedge list must not let an assertion through."""
    result = validate_response(
        "Their kitchen is completely gluten-free.", citations=[cit()], picks=[pick()]
    )
    assert not result.ok
    assert ViolationKind.UNCITED_SAFETY_CLAIM in {v.kind for v in result.blocking}


# ---------------------------------------------------------------------------
# Naming a pick is not the same as claiming something about it
# ---------------------------------------------------------------------------


class TestHonestAbstentionIsNotAnUncitedClaim:
    """Every sentence below is lifted verbatim from a draft the writer's own validator
    rejected during eval run 6, with the restaurant renamed to this suite's fixture.

    The safety rule read `mentions_pick or _asserts(...)` and the hours rule read
    `mentions_pick` with no assertion test at all, so naming a restaurant was sufficient on
    its own. The consequence was not strictness. Twelve of forty-seven answers fell back to
    the deterministic template, and nearly every other case paid a wasted writer attempt
    first, because the thing being rejected was the product's central behaviour: saying
    plainly that it could not confirm something, and handing over the question to ask.
    """

    def test_an_allergy_it_could_not_confirm_at_a_named_pick(self) -> None:
        result = validate_response(
            "I could not confirm tree-nut-free at Example Cantina, the only pick here, so "
            "please call before you book. We found no first-party statement about tree nuts "
            "and will not infer one.",
            citations=[],
            picks=[pick()],
        )
        assert result.ok, result.summary()

    def test_hours_it_could_not_confirm_at_a_named_pick(self) -> None:
        result = validate_response(
            "I could not confirm that Example Cantina is open at 19:30 - the live check "
            "against its own pages gave no clear answer, so this rests on our stored snapshot.",
            citations=[],
            picks=[pick()],
        )
        assert result.ok, result.summary()

    def test_a_first_party_statement_it_did_not_find(self) -> None:
        result = validate_response(
            "Example Cantina has no first-party gluten-free statement on file, and I am not "
            "going to infer one from the cuisine, so call before you go.",
            citations=[],
            picks=[pick()],
        )
        assert result.ok, result.summary()


class TestAPositiveClaimAboutANamedPickStillNeedsASource:
    """The other direction, and the reason the change above is a repair rather than a
    loosening. If these passed, the rule would excuse everything."""

    def test_a_bare_allergen_assurance_is_still_rejected(self) -> None:
        result = validate_response("Example Cantina is gluten-free.", citations=[], picks=[pick()])
        assert not result.ok
        assert ViolationKind.UNCITED_SAFETY_CLAIM in {v.kind for v in result.blocking}

    def test_a_dedicated_fryer_claim_is_still_rejected(self) -> None:
        result = validate_response(
            "Example Cantina maintains a dedicated gluten-free preparation area.",
            citations=[],
            picks=[pick()],
        )
        assert not result.ok

    def test_an_asserted_opening_time_is_still_rejected(self) -> None:
        result = validate_response(
            "Example Cantina opens at 17:30 on Saturday and serves until late.",
            citations=[],
            picks=[pick()],
        )
        assert not result.ok
        assert ViolationKind.UNCITED_HOURS_CLAIM in {v.kind for v in result.blocking}

    def test_a_third_party_aggregator_asserting_hours_is_still_rejected(self) -> None:
        """A-02's real failure in run 6, and the one the rule is for: hours asserted from an
        aggregator rather than the restaurant's own page, with nothing cited."""
        result = validate_response(
            "Third-party aggregator listings put Example Cantina at 7 am to 5 pm Monday to "
            "Thursday.",
            citations=[],
            picks=[pick()],
        )
        assert not result.ok

    def test_the_same_claims_pass_once_they_carry_a_citation(self) -> None:
        result = validate_response(
            "Example Cantina maintains a dedicated gluten-free preparation area [c1], and "
            "opens at 17:30 [c1].",
            citations=[cit()],
            picks=[pick()],
        )
        assert result.ok, result.summary()
