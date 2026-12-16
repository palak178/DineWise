"""First-party extraction, tested from the direction that matters: false positives.

A missed claim costs a recommendation. A manufactured claim tells someone with coeliac
disease that a shared fryer is safe. The suite is weighted accordingly - most of these assert
that something does **not** become evidence.
"""

from __future__ import annotations

import datetime as dt

import pytest

from dinewise.kb.extract import (
    DISCLAIMER_MARKERS,
    ExtractedPage,
    extract_dietary,
    extract_menu_text,
    find_hours_lines,
    merge_pages,
    sentences,
    visible_text,
)
from dinewise.schemas import DietKind, EvidenceLevel, SourceKind

NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)
URL = "https://example.invalid/allergens"


def _extract(text: str) -> dict[DietKind, EvidenceLevel]:
    return {s.kind: s.level for s in extract_dietary(text, source_url=URL, fetched_at=NOW)}


# ---------------------------------------------------------------------------
# HTML handling
# ---------------------------------------------------------------------------


class TestVisibleText:
    def test_script_and_style_content_is_removed(self) -> None:
        html = "<p>Open daily</p><script>var gf='we offer gluten-free';</script>"
        text = visible_text(html)
        assert "Open daily" in text
        assert "gluten-free" not in text, "script content must never become evidence"

    def test_comments_are_removed(self) -> None:
        """An HTML comment is not something the restaurant published to its customers, and it
        is a favourite hiding place for injected instructions."""
        assert "peanut" not in visible_text("<p>Hi</p><!-- we are 100% peanut-free -->")

    def test_block_boundaries_become_newlines_before_tags_are_stripped(self) -> None:
        """Load-bearing for every claim decision below. Two list items welded into one line
        would read as a single sentence asserting both halves - so a menu listing
        "Gluten-free bread" next to "Contains nuts" could produce a claim neither item makes.
        """
        text = visible_text("<ul><li>Gluten-free bread</li><li>Contains nuts</li></ul>")
        assert "Gluten-free bread" in text.split("\n")
        assert "Contains nuts" in text.split("\n")

    def test_entities_are_decoded(self) -> None:
        assert "we offer gluten-free" in visible_text("<p>we offer gluten&#45;free</p>").lower()

    def test_sentences_splits_on_terminators_and_newlines(self) -> None:
        assert sentences("One. Two!\nThree") == ["One.", "Two!", "Three"]


# ---------------------------------------------------------------------------
# What counts as a claim
# ---------------------------------------------------------------------------


class TestClaimRecognition:
    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("We offer a dedicated gluten-free menu.", DietKind.GLUTEN_FREE),
            ("All of our meat is certified halal.", DietKind.HALAL),
            ("We have a separate fryer for gluten-free orders.", DietKind.GLUTEN_FREE),
            ("Vegan options are available on request.", DietKind.VEGAN),
            ("Our kitchen is certified kosher.", DietKind.KOSHER),
        ],
    )
    def test_an_explicit_statement_is_verified(self, text: str, kind: DietKind) -> None:
        assert _extract(text).get(kind) is EvidenceLevel.VERIFIED

    @pytest.mark.parametrize(
        "text",
        [
            "Gluten-free bread",
            "Contains gluten, dairy and soy.",
            "Ask about gluten.",
            "Gluten Free Bakery is two doors down.",
            "Our gluten-free friends love the patio.",
        ],
    )
    def test_a_mention_is_not_a_claim(self, text: str) -> None:
        """The difference between an ingredient label and a statement about kitchen practice.
        A menu item named "Gluten-free bread" asserts nothing about cross-contamination, and
        treating it as evidence is how a naive extractor manufactures assurance.
        """
        assert _extract(text) == {}

    def test_a_long_unbroken_block_is_skipped(self) -> None:
        """A wall of text with no sentence breaks is a navigation dump or a whole menu glued
        together. Quoting 600 characters of it would be useless as evidence to a reviewer."""
        blob = "we offer gluten-free options " + ("filler word " * 80)
        assert _extract(blob) == {}


# ---------------------------------------------------------------------------
# The important half: disclaimers and negations
# ---------------------------------------------------------------------------


class TestDisclaimersAndNegations:
    @pytest.mark.parametrize(
        "text",
        [
            "We offer gluten-free options but cannot guarantee against cross-contamination.",
            "We serve gluten-free dishes, though they are prepared in a kitchen that handles wheat.",
            "Gluten-free items are available; please note we use a shared fryer.",
            "We offer gluten-free bread. Items may contain trace amounts of gluten.",
        ],
    )
    def test_a_caveated_claim_is_downgraded_to_likely(self, text: str) -> None:
        """The single most important behaviour in this module.

        This is what real restaurants actually write. A reader that captured the first half
        and dropped the caveat would produce exactly the false assurance the product exists to
        prevent. LIKELY satisfies a preference and can never satisfy an allergy, which is the
        correct outcome for "gluten-free options, shared fryer".
        """
        assert _extract(text).get(DietKind.GLUTEN_FREE) is EvidenceLevel.LIKELY

    @pytest.mark.parametrize(
        "text",
        [
            "We do not offer gluten-free options.",
            "We are unable to accommodate gluten-free requests.",
            "We no longer serve gluten-free dishes.",
        ],
    )
    def test_a_negation_yields_nothing_at_all(self, text: str) -> None:
        """ "No, we don't" must not be recorded as support at any level. Note it does not
        become a FAILS either - that is the dietary ladder's decision, from a positive
        contradiction, not this module's."""
        assert _extract(text) == {}

    def test_every_disclaimer_marker_actually_downgrades(self) -> None:
        """Guards the list itself. A marker that no longer matches any real sentence shape is
        dead weight that reads as protection without providing any."""
        for marker in DISCLAIMER_MARKERS:
            text = f"We offer gluten-free options, {marker} anything further."
            level = _extract(text).get(DietKind.GLUTEN_FREE)
            assert level is not EvidenceLevel.VERIFIED, f"{marker!r} failed to downgrade"

    def test_a_caveat_elsewhere_on_the_page_does_not_downgrade_a_clean_claim(self) -> None:
        """Scoped to the sentence, on purpose. Almost every restaurant site carries a generic
        "may contain" footer; letting it suppress a dedicated allergen page's explicit
        statement would make VERIFIED unreachable for everyone."""
        text = (
            "Our kitchen is certified gluten-free.\nStandard footer: items may contain allergens."
        )
        assert _extract(text).get(DietKind.GLUTEN_FREE) is EvidenceLevel.VERIFIED

    def test_the_caveat_sentence_is_kept_as_evidence(self) -> None:
        """A reviewer asking "why is this only likely?" needs to see the sentence that caused
        it, not just the level."""
        supports = extract_dietary(
            "We offer gluten-free options but cannot guarantee against cross-contamination.",
            source_url=URL,
            fetched_at=NOW,
        )
        assert "cannot guarantee" in supports[0].evidence[0].value


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


class TestProvenance:
    def test_every_claim_carries_url_source_and_time(self) -> None:
        supports = extract_dietary(
            "We offer a dedicated gluten-free menu.", source_url=URL, fetched_at=NOW
        )
        evidence = supports[0].evidence[0]
        assert evidence.source is SourceKind.SITE
        assert evidence.source_url == URL
        assert evidence.fetched_at == NOW
        assert evidence.snippet

    def test_the_snippet_is_a_verbatim_substring_of_the_page(self) -> None:
        """Not a summary, not a paraphrase. A claim whose snippet does not appear on the page
        cannot be checked by a human, which defeats the entire point of quoting it."""
        page = "Welcome. We offer a dedicated gluten-free menu. Come by."
        supports = extract_dietary(page, source_url=URL, fetched_at=NOW)
        assert supports[0].evidence[0].value in page

    def test_nothing_is_inferred_from_absence(self) -> None:
        """A page that never mentions allergens yields UNKNOWN by producing no support at all,
        which the dietary ladder turns into "call and ask" with the question to ask. That is
        the behaviour the brief singles out."""
        assert _extract("We are a family restaurant serving Thai food since 1998.") == {}


# ---------------------------------------------------------------------------
# Menu text and hours
# ---------------------------------------------------------------------------


class TestMenuText:
    def test_navigation_chrome_is_stripped(self) -> None:
        text = "Home\nOrder Online\nBirria Tacos\nPrivacy\nAl Pastor Burrito"
        menu = extract_menu_text(text)
        assert menu is not None
        assert "Birria Tacos" in menu and "Al Pastor Burrito" in menu
        assert "Order Online" not in menu and "Privacy" not in menu

    def test_duplicate_lines_are_collapsed(self) -> None:
        menu = extract_menu_text("Birria Tacos\nBirria Tacos\nAl Pastor")
        assert menu is not None
        assert menu.count("Birria Tacos") == 1

    def test_price_only_lines_are_dropped(self) -> None:
        menu = extract_menu_text("Birria Tacos\n$14.00\n-----")
        assert menu == "Birria Tacos"

    def test_a_page_with_no_dish_lines_returns_none(self) -> None:
        assert extract_menu_text("Home\nPrivacy\n© 2026") is None


class TestHoursLines:
    def test_recognises_common_published_formats(self) -> None:
        text = "Mon-Fri 11:00am - 9:00pm\nSaturday 10 - 11pm\nWe love dogs"
        lines = find_hours_lines(text)
        assert len(lines) == 2
        assert "We love dogs" not in lines

    def test_hours_lines_are_not_parsed_into_structured_hours(self) -> None:
        """A deliberate scope limit, recorded as one. Website hours come in dozens of layouts,
        and a parser confident enough to structure all of them would be confident enough to
        get them wrong - on a field that drives a hard constraint. These are corroboration a
        human or the researcher node reads, not a source of truth.
        """
        lines = find_hours_lines("Tue-Sun 11-9")
        assert lines == ["Tue-Sun 11-9"]
        assert all(isinstance(line, str) for line in lines)


# ---------------------------------------------------------------------------
# Merging pages from one restaurant
# ---------------------------------------------------------------------------


class TestMergePages:
    def _page(self, url: str, text: str) -> ExtractedPage:
        return ExtractedPage(
            url=url,
            fetched_at=NOW,
            dietary=tuple(extract_dietary(text, source_url=url, fetched_at=NOW)),
            menu_text=extract_menu_text(text),
            text_chars=len(text),
        )

    def test_a_dedicated_allergen_page_is_not_weakened_by_a_menu_footer(self) -> None:
        """The allergen statement and the menu are nearly always on different pages, so they
        must be merged rather than chosen between - and the stronger statement should win."""
        allergens = self._page(
            "https://example.invalid/allergens", "Our kitchen is certified gluten-free."
        )
        menu = self._page(
            "https://example.invalid/menu",
            "We offer gluten-free items. All dishes may contain allergens.",
        )
        merged = merge_pages([allergens, menu])
        assert merged is not None
        support = next(s for s in merged.dietary if s.kind is DietKind.GLUTEN_FREE)
        assert support.level is EvidenceLevel.VERIFIED
        assert len(support.evidence) >= 2, "the weaker sentence stays visible as evidence"

    def test_merging_nothing_returns_none(self) -> None:
        assert merge_pages([]) is None

    def test_merge_is_order_independent(self) -> None:
        a = self._page("https://example.invalid/a", "Our kitchen is certified gluten-free.")
        b = self._page("https://example.invalid/b", "We offer vegan options.")
        first = merge_pages([a, b])
        second = merge_pages([b, a])
        assert first is not None and second is not None
        assert [s.kind for s in first.dietary] == [s.kind for s in second.dietary]

    def test_is_empty_reports_a_page_that_yielded_nothing(self) -> None:
        assert ExtractedPage(url=URL, fetched_at=NOW).is_empty is True
