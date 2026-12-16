"""Helpers for text a diner reads.

The lowest layer in the package: this imports nothing from `dinewise`, so `retrieval`,
`agents` and `safety` can all use it without inverting the dependency arrows in
`docs/conventions/engineering.md` §2.

It exists because of a measured defect, not a tidiness urge. A full eval run put this
sentence in front of a user:

    (thin_coverage) 1 candidate(s) are in a neighborhood the knowledge base covers
    thinly, so the stored set is unlikely to be the whole picture
    [restaurants: osm:node:13822192183]

Three faults in one line. The `(thin_coverage)` prefix and the `[restaurants: ...]`
suffix are scaffolding from the brief we hand the researcher, echoed back by a model that
was asked to report what it could not close and reasonably copied the question. The
`1 candidate(s)` reads as a template someone forgot to finish. And the OSM node id is
eleven digits, which `safety/citations.py` read as a phone number - so six graded cases
failed the brief's own verifiable-contact check for a fabrication that had not happened.

Two of those three are cosmetic. The third is not: an internal id in user-facing prose is
a leak of our own storage layer into the product, and it broke a grader.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

__all__ = ["agree", "humanize_gap_text", "plural", "strip_internal_ids"]

#: A KB id, as `kb/sources/osm.py` mints them: `osm:<type>:<id>`. Written generically
#: (`<source>:<kind>:<ref>`) so a second source does not silently escape the guard, and
#: anchored on two colons because that is what distinguishes an identifier from a
#: time, a ratio or a URL fragment in ordinary prose.
_ID_RE: Final = re.compile(r"\b[a-z][a-z0-9_]*:[a-z][a-z0-9_]*:[0-9A-Za-z_-]+\b")

#: The `[restaurants: a, b]` block `agents/researcher.py` appends to each gap line.
_ID_BLOCK_RE: Final = re.compile(r"\s*\[restaurants:([^\]]*)\]")

#: A leading `(gap_kind)` tag from the same brief. Deliberately narrow - lowercase and
#: underscores only - so a parenthetical a writer meant to keep ("(call ahead)") survives.
_KIND_PREFIX_RE: Final = re.compile(r"^\(\s*[a-z][a-z0-9_]*\s*\)\s*")

_LEFTOVER_PUNCTUATION_RE: Final = re.compile(r"\s+([,;.])")


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """`3 candidates` / `1 candidate`, never `1 candidate(s)`.

    The count is included because every caller wanted it and spelling it out at each call
    site is how `candidate(s)` survived in nine places.
    """
    word = singular if count == 1 else (plural_form or f"{singular}s")
    return f"{count} {word}"


def agree(count: int, singular: str, plural_form: str) -> str:
    """The verb that agrees with `count`: `agree(1, "is", "are") == "is"`.

    Separate from `plural` because the subject and its verb are usually separated by other
    words ("1 of 7 candidates **has** no statement"), so one call cannot produce both.
    """
    return singular if count == 1 else plural_form


def strip_internal_ids(text: str, names: Mapping[str, str] | None = None) -> str:
    """Replace KB ids with restaurant names, and redact any that have no name.

    `names` maps id to display name. An id we can name becomes the name, which is strictly
    better prose. An id we cannot name is *removed* rather than passed through: an
    unresolvable id tells a diner nothing and tells a grader something false.

    Redaction loses information, which is the point - the gap sentence still says what
    could not be confirmed, it just stops naming our row keys.
    """
    lookup = names or {}

    def _replace(match: re.Match[str]) -> str:
        return lookup.get(match.group(0), "")

    return _ID_RE.sub(_replace, text)


def _rewrite_id_block(match: re.Match[str], names: Mapping[str, str]) -> str:
    """Turn `[restaurants: osm:node:1, osm:node:2]` into ` (Leleka, B Star)`, or into nothing.

    The block is scaffolding `agents/researcher.py` writes, but the restaurants it lists are
    real information a diner wants. So it is rewritten rather than deleted whenever the
    entries can be named - and deleted when they cannot, because a bracketed list of row
    keys is noise at best.

    Entries that are already names (which is what the brief emits now) pass through, so a
    model echoing the current brief keeps its content.
    """
    entries = [e.strip() for e in match.group(1).split(",")]
    resolved = [names.get(e, "" if _ID_RE.fullmatch(e) else e) for e in entries]
    kept = [r for r in resolved if r]
    return f" ({', '.join(kept)})" if kept else ""


def humanize_gap_text(text: str, names: Mapping[str, str] | None = None) -> str:
    """Make one gap line - ours or a model's echo of ours - fit to show a diner.

    Resolves the machine scaffolding into prose, redacts any internal id that could not be
    named, and tidies the whitespace and dangling punctuation that removal leaves behind.
    Idempotent, so it is safe on a string that was already clean.
    """
    lookup = names or {}
    cleaned = _KIND_PREFIX_RE.sub("", text.strip())
    cleaned = _ID_BLOCK_RE.sub(lambda m: _rewrite_id_block(m, lookup), cleaned)
    cleaned = strip_internal_ids(cleaned, lookup)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = _LEFTOVER_PUNCTUATION_RE.sub(r"\1", cleaned)
    return cleaned.strip().strip(",;").strip()
