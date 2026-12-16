"""The shared "is this sentence disclaiming?" predicate.

Tested from both directions, which is the only way a generous matcher stays honest. It is
deliberately biased towards reading a sentence as a disclaimer - a false positive there costs
nothing, while a false negative rejects honest abstention, the single behaviour the brief most
wants. But a matcher generous enough to call a confident claim a disclaimer would make both
checks it guards decorative, and that is what the second class below exists to prevent.
"""

from __future__ import annotations

import pytest

from dinewise.safety.hedging import HEDGE_PHRASES, is_hedged


class TestHonestAbstentionIsRecognised:
    """Every string here is prose the product is *supposed* to produce.

    The first four are verbatim from drafts the pre-shared narrow lists rejected on the live
    canonical run - two from the writer's own validator and one from the citation validator,
    which demanded a source for a sentence whose content is that there is no source.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "Gluten-free status is unverified for all four. The numbers are below.",
            "We could not confirm gluten-free at any of these — please call before you book.",
            "No one here has published a gluten-free statement, so phone them and ask first.",
            "We were unable to verify gluten-free; confirm directly with the restaurant.",
            "Nothing on file about gluten-free at these three; ask before you go.",
            "We don't know whether any of these are safe for coeliac disease.",
            "None of them says anything about halal preparation.",
            "Their site does not say whether the fryer is shared.",
            "This is indicative rather than confirmed.",
            "No information either way on the restaurant's own pages.",
            "Worth confirming with them before booking.",
            "We did not find a holiday-hours notice.",
            "Call +14155550123 and ask about cross-contamination.",
        ],
    )
    def test_it_reads_as_a_disclaimer(self, text: str) -> None:
        assert is_hedged(text), f"honest abstention was read as an assertion: {text!r}"

    def test_case_does_not_matter(self) -> None:
        assert is_hedged("WE COULD NOT CONFIRM THIS.")


class TestConfidentClaimsAreNotExcused:
    """The other direction, and the reason the list cannot simply be widened forever.

    If these matched, `_asserts` in the citation validator would stop requiring a source for a
    safety claim, and the writer's summary check would pass any summary at all. The generous
    bias has to stop somewhere, and this is where.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "Four cheerful places for a party of eight in Bayview.",
            "All three state they are gluten-free and take parties of eight.",
            "Their allergen page states the kitchen is 100% gluten-free.",
            "A great send-off dinner awaits.",
            "They open at 17:00 on Christmas Day.",
            "The meat is halal certified.",
            "This one has a dedicated gluten-free fryer.",
        ],
    )
    def test_it_reads_as_an_assertion(self, text: str) -> None:
        assert not is_hedged(text), f"a confident claim was excused as a disclaimer: {text!r}"


def test_no_phrase_matches_inside_an_unrelated_word() -> None:
    """A phrase matching mid-word would excuse arbitrary sentences from needing a source.

    This found two real ones. Matching was plain substring containment, so "ask" matched inside
    "fl*ask* of house vermouth" and "uncertain" inside "Uncertainly" - meaning a confident safety
    claim about a restaurant with the wrong word on its menu needed no citation. The first fix
    was a trailing space ("ask "), which stops "flasks" and not "flask of"; the real fix is word
    boundaries.

    Asserted through the predicate rather than against the phrase list, so the property is what
    is pinned and not the spelling of any one entry.
    """
    innocuous = (
        "Their flask of house vermouth is locally made and the calamari is excellent. "
        "Vegan diners are catered for by a chef who trained in Uncertainly, Vermont."
    )
    assert not is_hedged(innocuous)


@pytest.mark.parametrize(
    ("word", "phrase"),
    [("flask", "ask"), ("Uncertainly", "uncertain"), ("calls", "call"), ("phoned", "phone")],
)
def test_each_known_mid_word_trap_stays_closed(word: str, phrase: str) -> None:
    """Named individually so a regression points at the exact word that broke it. The word is
    placed in a sentence that is otherwise a confident claim, which is the case that matters."""
    assert phrase in HEDGE_PHRASES, f"{phrase!r} left the list; this trap no longer applies"
    assert not is_hedged(f"The {word} is gluten-free and the kitchen is certified.")


def test_the_list_has_no_duplicates() -> None:
    """Two copies of a phrase means someone added it twice without finding the first, which is
    how the two narrow lists this module replaced drifted apart in the first place."""
    assert len(set(HEDGE_PHRASES)) == len(HEDGE_PHRASES)


def test_empty_text_asserts_nothing_and_disclaims_nothing() -> None:
    assert not is_hedged("")
