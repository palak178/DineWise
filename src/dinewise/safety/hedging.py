"""One answer to "is this sentence disclaiming rather than asserting?"

Two modules needed this predicate and each grew its own list of phrases, narrowly and
independently: `safety/citations.py` used it to decide whether a safety term needs a citation,
and `agents/writer.py` used it to decide whether a summary states an unverified allergy. Both
lists were too short, and both failed on the same live run - the citation validator demanded a
source for *"Gluten-free status is unverified for all four"*, which cites nothing because
there is nothing to cite, and the writer's validator rejected two drafts that did exactly what
it asked. One concept implemented twice is one concept tested twice and fixed once.

The bias is deliberate and one-directional, and it is the opposite of the bias in
`kb/extract.py`. There, a false positive invents an assurance, so the rule is "when in doubt,
extract nothing". Here, a false positive *rejects honest abstention* - the single behaviour the
brief most wants - so the rule is "when in doubt, treat it as a disclaimer". Being generous is
the right error to make at this end.

What stops it becoming decorative is that both callers test the other direction too: a
confident summary must not match, or the check it guards would pass everything.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["HEDGE_PHRASES", "is_hedged"]

#: Phrases that mark a sentence as declining to assert. Grouped by what each group means so
#: that the next addition goes in the right place, and kept as individual strings rather than
#: collapsed into a regex so each one stays greppable by whoever wonders why it is here.
HEDGE_PHRASES: Final[tuple[str, ...]] = (
    # "we could not establish this"
    "could not",
    "couldn't",
    "cannot",
    "can't",
    "unable to",
    "not able to",
    "we were unable",
    "not confirmed",
    "unconfirmed",
    "not verified",
    "unverified",
    "no confirmation",
    "could not be",
    # "nobody has stated it"
    "no information",
    "no first-party",
    "no evidence",
    "no statement",
    "no published",
    "nothing published",
    "nothing stated",
    "not stated",
    "nothing on file",
    "not on file",
    "no allergen",
    "does not publish",
    "do not publish",
    "does not say",
    "do not say",
    "doesn't say",
    "don't say",
    "has not published",
    "have not published",
    "haven't published",
    "did not find",
    "didn't find",
    # "we do not know"
    "we don't know",
    "we do not know",
    "cannot be sure",
    "can't be sure",
    "not certain",
    "uncertain",
    "either way",
    "none of",
    "indicative rather than",
    # "here is what we will not do" - the product's own policy, not a claim about a kitchen.
    #
    # Added after a full eval run failed ten cases on `uncited_safety_claim`, every one of
    # them quoting a sentence **the code itself inserts**: the standing allergen disclaimer in
    # `agents/writer.py` and the per-need refusal in `safety/dietary.py`. The validator was
    # flagging the product's own safety boilerplate as an uncited safety claim - a check
    # fighting the mechanism it exists to protect.
    #
    # These are safe to treat as disclaimers because each one is a *negation of claiming*.
    # There is no way to smuggle a positive safety assertion through "we will not infer"; the
    # dangerous direction would be exempting first-person sentences generally, and that is
    # deliberately not done - "we confirmed the kitchen is gluten-free" is first-person, is a
    # claim, and still needs its citation.
    "we will not infer",
    "we do not infer",
    "will not infer",
    "we can only repeat",
    "can only repeat what",
    "we have not seen",
    # "go and ask them" - the action the product actually wants
    "ask",
    "call",
    "phone",
    "check with",
    "confirm with",
    "confirm directly",
    "worth confirming",
    "before you book",
    "before booking",
    "ring ahead",
)


#: Matched on word boundaries, not as bare substrings.
#:
#: Substring matching looked fine and was not. "ask" matches inside "fl*ask* of house vermouth"
#: and "uncertain" inside "Uncertainly, Vermont" - so a sentence making a confident safety claim
#: about a restaurant with the wrong word in its menu would have been excused from needing a
#: source. The first version papered over this with a trailing space ("ask "), which stops
#: "flasks" and not "flask of"; the test that found it is in `tests/unit/test_safety_hedging.py`
#: and asserts the property rather than the spelling, so a future addition cannot reintroduce it.
_HEDGE_RE: Final = re.compile(
    r"\b(?:" + "|".join(re.escape(phrase) for phrase in HEDGE_PHRASES) + r")\b",
    re.IGNORECASE,
)


def is_hedged(text: str) -> bool:
    """Does this text decline to assert, or tell the reader to go and confirm?

    A word-boundary regex and nothing cleverer. A parser or a model here would be a second
    thing that can be wrong, in a code path whose entire job is to be a deterministic check on
    a model's output.
    """
    return _HEDGE_RE.search(text) is not None
