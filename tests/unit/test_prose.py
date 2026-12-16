"""Tests for the user-facing text helpers.

These exist because of a measured failure, so the tests are written against that failure
rather than against the functions' signatures. The string at the centre of them is verbatim
from `evals/results/reference-20261216T144227Z-responses/B-07.json`, where it reached a
diner-facing `could_not_verify.why` and then failed the citation grader.
"""

from __future__ import annotations

import pytest

from dinewise.prose import agree, humanize_gap_text, plural, strip_internal_ids

#: Verbatim from the eval run that found this. Do not tidy it - its exact shape is the
#: regression.
LEAKED = (
    "(thin_coverage) 1 candidate(s) are in a neighborhood the knowledge base covers "
    "thinly, so the stored set is unlikely to be the whole picture "
    "[restaurants: osm:node:13822192183]"
)


class TestPlural:
    def test_one_is_singular(self) -> None:
        assert plural(1, "candidate") == "1 candidate"

    def test_many_is_plural(self) -> None:
        assert plural(5, "candidate") == "5 candidates"

    def test_zero_is_plural(self) -> None:
        """`0 candidates`, not `0 candidate`. English puts zero with the plural."""
        assert plural(0, "candidate") == "0 candidates"

    def test_an_irregular_plural_can_be_given(self) -> None:
        assert plural(2, "match", "matches") == "2 matches"

    def test_it_never_emits_the_parenthesised_form(self) -> None:
        """The whole point. A grep for `(s)` in rendered output should find nothing."""
        for n in range(0, 4):
            assert "(s)" not in plural(n, "candidate")


class TestAgree:
    @pytest.mark.parametrize(("count", "expected"), [(0, "are"), (1, "is"), (2, "are")])
    def test_the_verb_follows_the_count(self, count: int, expected: str) -> None:
        assert agree(count, "is", "are") == expected


class TestStrippingInternalIds:
    def test_a_known_id_becomes_its_name(self) -> None:
        out = strip_internal_ids(
            "osm:node:13822192183 has no hours", {"osm:node:13822192183": "Leleka"}
        )
        assert out == "Leleka has no hours"

    def test_an_unknown_id_is_removed_not_passed_through(self) -> None:
        """Redaction over pass-through: an id a diner cannot act on is worse than silence,
        and this specific id read as a phone number to the citation grader."""
        out = strip_internal_ids("osm:node:13822192183 has no hours")
        assert "osm" not in out
        assert "13822192183" not in out

    def test_a_way_id_is_caught_too(self) -> None:
        assert "289754597" not in strip_internal_ids("see osm:way:289754597")

    def test_a_clock_time_is_not_mistaken_for_an_id(self) -> None:
        """Two colons is the signal, and `17:30:00` has two. The guard is that the segments
        must be lowercase identifiers, not digits."""
        assert strip_internal_ids("they close at 17:30:00") == "they close at 17:30:00"

    def test_a_url_survives(self) -> None:
        text = "see https://example.com/menu"
        assert strip_internal_ids(text) == text

    def test_ordinary_prose_is_untouched(self) -> None:
        text = "We could not confirm whether the fryer is shared."
        assert strip_internal_ids(text) == text


class TestHumanizingAGapLine:
    def test_the_leaked_line_loses_every_fault(self) -> None:
        out = humanize_gap_text(LEAKED)
        assert "osm:node" not in out
        assert "13822192183" not in out
        assert "(thin_coverage)" not in out
        assert "[restaurants:" not in out

    def test_the_leaked_line_keeps_its_meaning(self) -> None:
        """Scrubbing must not reduce the sentence to nothing. The diner still has to learn
        what could not be confirmed."""
        out = humanize_gap_text(LEAKED)
        assert "neighborhood the knowledge base covers thinly" in out

    def test_names_replace_ids_when_the_mapping_has_them(self) -> None:
        out = humanize_gap_text(LEAKED, {"osm:node:13822192183": "Leleka"})
        assert out.endswith("(Leleka)")

    def test_a_block_that_already_holds_names_is_kept(self) -> None:
        """What `_gap_brief` emits now. A model echoing the current brief keeps its content
        instead of having it stripped as if it were scaffolding."""
        out = humanize_gap_text("(hours_unknown) no hours [restaurants: Leleka, B Star]")
        assert out == "no hours (Leleka, B Star)"

    def test_a_block_mixing_a_named_id_and_an_unknown_one_keeps_only_the_name(self) -> None:
        out = humanize_gap_text(
            "no hours [restaurants: osm:node:1, osm:node:2]", {"osm:node:1": "Leleka"}
        )
        assert out == "no hours (Leleka)"

    def test_it_is_idempotent(self) -> None:
        once = humanize_gap_text(LEAKED)
        assert humanize_gap_text(once) == once

    def test_a_line_that_was_only_scaffolding_becomes_empty(self) -> None:
        """The caller drops empties. An empty `could_not_verify` entry tells a diner that
        something is wrong without saying what, which is worse than no entry."""
        assert humanize_gap_text("(hours_unknown) [restaurants: osm:node:1]") == ""

    def test_a_parenthetical_the_writer_meant_is_kept(self) -> None:
        """`_KIND_PREFIX_RE` is deliberately narrow. `(Call ahead)` has a capital and a
        space, so it is not a gap-kind tag."""
        out = humanize_gap_text("(Call ahead) they may close early")
        assert out.startswith("(Call ahead)")

    def test_removal_does_not_leave_dangling_punctuation(self) -> None:
        out = humanize_gap_text("hours unknown for osm:node:1 , call ahead")
        assert ", ," not in out
        assert "  " not in out

    def test_clean_text_passes_through_unchanged(self) -> None:
        text = "No opening hours on file for 2 candidates."
        assert humanize_gap_text(text) == text
