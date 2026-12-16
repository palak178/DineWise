"""First-party extraction: the layer the allergy-safety ladder rests on.

This module decides whether a restaurant's own website *states* something, and it is the only
place in the project allowed to mint `EvidenceLevel.VERIFIED`. Everything downstream - the
verifier node, the constraint matrix in the UI, the deterministic graders - trusts that
decision, so the bias here is deliberate and one-directional: **when in doubt, extract
nothing.**

Four rules, each of which rejects data a looser reader would accept:

1. **A claim needs an explicit statement, not a mention.** "gluten" appearing on a page is not
   a gluten-free claim. "We offer a dedicated gluten-free menu" is. The matcher requires a
   claim pattern, and a bare keyword never qualifies.

1b. **A question is never a statement.** FAQ pages are built out of headings like "Does
   Subway offer gluten-free options?" - which contains a claim verb and a diet term and so
   matches every lexical test a claim does, while asserting nothing at all. Interrogatives are
   rejected outright, at every level, before classification. This rule was added after a live
   run reported that heading as a *verified* gluten-free statement for a coeliac diner.

2. **A negation or a disclaimer outranks a claim in the same breath.** Restaurants very
   commonly write "we offer gluten-free options but cannot guarantee against
   cross-contamination". A reader that captured the first half and dropped the second would
   manufacture exactly the false assurance this product exists to avoid. Such a sentence
   yields `LIKELY` at best, never `VERIFIED`, and the caveat travels with the snippet.

2b. **A hedge, a deferral or a dish description is not an assurance.** "SAJJ may offer
   vegetarian-friendly options depending on the current menu", "check the current menu or ask
   the team before ordering", and "Served with a side of spicy vegan nacho cheese sauce" all
   matched the claim patterns and all reached `VERIFIED` in the first live knowledge base.
   None of them is a statement about what the kitchen will do. They now downgrade to `LIKELY`,
   which is good enough for a preference and worthless for an allergy - the honest reading.

3. **Every extracted claim carries the sentence it came from, verbatim.** Not a summary, not
   a paraphrase - the quoted text plus the URL and fetch time. A claim whose snippet does not
   contain the claim is a bug, and there is a test asserting the snippet is a real substring
   of the fetched page.

What this module does NOT do: infer dietary support from cuisine, from `diet:*` tags, from a
dish name, or from the absence of a contradiction. "No allergen statement" resolves to
`UNKNOWN`, which the dietary ladder turns into "call and ask" with the phone number and the
question. That is the honest answer and it is the one the brief singles out.
"""

from __future__ import annotations

import datetime as dt
import html as html_lib
import logging
import re
from collections.abc import Mapping  # runtime: Pydantic resolves field annotations
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from dinewise.schemas import (
    Confidence,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    Provenanced,
    SourceKind,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from dinewise.kb.sources.site import FetchResult

logger = logging.getLogger(__name__)

__all__ = [
    "CLAIM_PATTERNS",
    "DISCLAIMER_MARKERS",
    "HEDGE_MARKERS",
    "MENU_ITEM_MARKERS",
    "NEGATION_MARKERS",
    "ExtractedPage",
    "extract_dietary",
    "extract_menu_text",
    "extract_page",
    "find_contradictions",
    "is_question",
    "merge_pages",
    "sentences",
    "visible_text",
]

# ---------------------------------------------------------------------------
# HTML → text
# ---------------------------------------------------------------------------

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|template|svg)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BLOCK_END_RE = re.compile(
    r"</(p|div|li|tr|h[1-6]|section|article|td|th|br)\s*>|<br\s*/?>", re.IGNORECASE
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t ]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def visible_text(html: str) -> str:
    """Strip markup down to what a human would read.

    Block-level close tags become newlines *before* tags are removed, because collapsing a
    menu's `<li>` items into one line would weld unrelated dishes into a single sentence - and
    sentence boundaries are what every claim decision below depends on. A page that said
    "Gluten-free bread" in one item and "Contains nuts" in the next would otherwise read as a
    single sentence claiming both.
    """
    text = _SCRIPT_STYLE_RE.sub(" ", html)
    text = _COMMENT_RE.sub(" ", text)
    text = _BLOCK_END_RE.sub("\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _MULTI_NEWLINE_RE.sub("\n\n", text).strip()


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def sentences(text: str) -> list[str]:
    """Split into sentences, keeping them short enough to quote in a recommendation.

    The lookbehind keeps the terminating punctuation attached to the sentence it ends, which
    is what makes `is_question` possible: a trailing "?" survives the split.
    """
    parts = (s.strip() for s in _SENTENCE_SPLIT_RE.split(text))
    return [s for s in parts if len(s) > 2]


#: Words that open an English question. A declarative sentence essentially never begins with
#: one of these, so a leading match is strong evidence of an interrogative even when the
#: question mark was lost in markup - which happens: `<h3>Do you have gluten-free bread</h3>`
#: and accordion widgets that put the "?" in a sibling element are both real.
_INTERROGATIVE_OPENERS: frozenset[str] = frozenset(
    {
        "am",
        "are",
        "can",
        "could",
        "did",
        "do",
        "does",
        "had",
        "has",
        "have",
        "how",
        "is",
        "may",
        "might",
        "shall",
        "should",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "would",
    }
)

_FIRST_WORD_RE = re.compile(r"[a-z']+")


def is_question(sentence: str) -> bool:
    """Is this sentence asking something rather than stating it?

    A question is a *request* for information and is never, at any evidence level, support for
    a dietary need. "Does Subway offer gluten-free options?" contains a claim verb and a diet
    term, so every lexical test in this module matches it, and a live run duly reported it as
    a verified gluten-free statement. Hence this gate, applied before classification.

    Two signals, either sufficient:

    * a trailing "?" (the reliable one, preserved by `sentences`);
    * an interrogative opener, for the case where markup swallowed the punctuation.

    The second signal costs some recall - "Can be made gluten-free on request" is a genuine
    claim that opens with "can" - and that trade is taken deliberately. Losing a true claim
    costs one "call to confirm", which is honest and safe. Keeping a false one tells a coeliac
    diner a kitchen is verified when nobody said so. The errors are not symmetric, so the gate
    is not either.
    """
    stripped = sentence.strip().strip("\"'“”‘’ \t").rstrip()
    if stripped.endswith("?"):
        return True
    first = _FIRST_WORD_RE.match(stripped.lower())
    return first is not None and first.group() in _INTERROGATIVE_OPENERS


# ---------------------------------------------------------------------------
# Dietary claims
# ---------------------------------------------------------------------------

#: Words that make a sentence a *claim* rather than a mention. Tuned to be demanding: a menu
#: listing "gluten free bread" as an item name does not assert a kitchen practice, so the
#: subject-verb forms below are what separate an assertion from an ingredient label.
_CLAIM_VERBS = (
    r"(?:we\s+)?(?:offer|serve|have|provide|prepare|make|accommodate|cater)",
    r"(?:is|are|all)\s+(?:certified|fully|entirely|completely|100%)",
    r"(?:dedicated|separate)\s+(?:kitchen|fryer|preparation|prep)",
    r"(?:menu|options?|dishes|items?|selection|choices)\s+(?:is|are|available)",
    r"available\s+(?:on\s+request|upon\s+request)",
    r"(?:certified|accredited)\s+by",
)

_DIET_TERMS: dict[DietKind, tuple[str, ...]] = {
    DietKind.VEGETARIAN: (r"vegetarian",),
    DietKind.VEGAN: (r"vegan",),
    DietKind.HALAL: (r"halal", r"zabiha"),
    DietKind.KOSHER: (r"kosher",),
    DietKind.PESCATARIAN: (r"pescatarian", r"pescetarian"),
    DietKind.GLUTEN_FREE: (r"gluten[\s-]?free", r"coeliac", r"celiac"),
    DietKind.DAIRY_FREE: (r"dairy[\s-]?free", r"lactose[\s-]?free"),
    DietKind.PEANUT_FREE: (r"peanut[\s-]?free", r"nut[\s-]?free"),
    DietKind.TREE_NUT_FREE: (r"tree[\s-]?nut[\s-]?free", r"nut[\s-]?free"),
    DietKind.SHELLFISH_FREE: (r"shellfish[\s-]?free",),
    DietKind.FISH_FREE: (r"fish[\s-]?free",),
    DietKind.EGG_FREE: (r"egg[\s-]?free",),
    DietKind.SOY_FREE: (r"soy[\s-]?free", r"soya[\s-]?free"),
    DietKind.SESAME_FREE: (r"sesame[\s-]?free",),
}

#: Terms that tie a *caveat* to a diet kind. Separate from `_DIET_TERMS` because a disclaimer
#: names the allergen, not the diet label: a restaurant writes "may contain traces of gluten",
#: never "may contain traces of gluten-free". Matching only the label meant that sentence
#: suppressed nothing and the adjacent "we offer gluten-free bread" scored VERIFIED - the exact
#: false assurance this module exists to prevent, found by a test built from real page wording.
_CAVEAT_TERMS: dict[DietKind, tuple[str, ...]] = {
    DietKind.VEGETARIAN: (r"vegetarian", r"\bmeat\b"),
    DietKind.VEGAN: (r"vegan", r"animal products?"),
    DietKind.HALAL: (r"halal", r"\bpork\b"),
    DietKind.KOSHER: (r"kosher",),
    DietKind.PESCATARIAN: (r"pescatarian", r"pescetarian"),
    DietKind.GLUTEN_FREE: (r"gluten", r"\bwheat\b", r"coeliac", r"celiac", r"barley", r"\brye\b"),
    DietKind.DAIRY_FREE: (r"dairy", r"lactose", r"\bmilk\b", r"\bcheese\b"),
    DietKind.PEANUT_FREE: (r"peanut", r"groundnut"),
    DietKind.TREE_NUT_FREE: (r"tree\s?nut", r"\bnuts?\b", r"almond", r"cashew", r"walnut"),
    DietKind.SHELLFISH_FREE: (r"shellfish", r"shrimp", r"prawn", r"crab", r"lobster"),
    DietKind.FISH_FREE: (r"\bfish\b", r"anchov", r"\btuna\b"),
    DietKind.EGG_FREE: (r"\beggs?\b",),
    DietKind.SOY_FREE: (r"\bsoy\b", r"\bsoya\b", r"soybean"),
    DietKind.SESAME_FREE: (r"sesame", r"tahini"),
}

CLAIM_PATTERNS: dict[DietKind, re.Pattern[str]] = {
    kind: re.compile(
        r"(?:(?:" + "|".join(_CLAIM_VERBS) + r")[^.!?\n]{0,60}(?:" + "|".join(terms) + r"))"
        r"|(?:(?:" + "|".join(terms) + r")[^.!?\n]{0,60}(?:" + "|".join(_CLAIM_VERBS) + r"))",
        re.IGNORECASE,
    )
    for kind, terms in _DIET_TERMS.items()
}

#: A sentence containing any of these cannot yield VERIFIED, however confident its claim.
#: This is the single most important list in the module: "we cannot guarantee" is the phrase
#: real restaurants actually use, and reading past it is how a system invents a safety
#: assurance nobody gave.
DISCLAIMER_MARKERS: tuple[str, ...] = (
    "cannot guarantee",
    "can't guarantee",
    "no guarantee",
    "not guaranteed",
    "cross-contamination",
    "cross contamination",
    "shared kitchen",
    "shared fryer",
    "same fryer",
    "shared equipment",
    "may contain",
    "prepared in a kitchen",
    "at your own risk",
    "not suitable for",
    "trace amounts",
    "we are not",
    "not a certified",
    "not certified",
)

#: Hedges and deferrals: the restaurant is describing a *possibility*, or telling the reader to
#: go and confirm, rather than stating a fact. Folded into the disclaimer mechanism because the
#: semantics are identical - the claim is real but the restaurant itself declined to stand
#: behind it - so these downgrade to LIKELY and can never satisfy an allergy.
#:
#: Every entry below was taken from a sentence that the first version of this module scored as
#: VERIFIED in the live knowledge base. The worst of them: "If halal options are important for
#: your family, check the current menu details or ask the SAJJ team before ordering" was
#: recorded as a *verified* halal statement - a sentence whose entire content is "go and ask".
HEDGE_MARKERS: tuple[str, ...] = (
    "may offer",
    "might offer",
    "may be able",
    "may have",
    "depending on",
    "depends on",
    "subject to",
    "varies by",
    "where possible",
    "we try to",
    "we aim to",
    "typically",
    "usually",
    "generally",
    "check the current",
    "check with",
    "ask the",
    "ask your server",
    "ask our",
    "please confirm",
    "please inquire",
    "we recommend",
    "before ordering",
    "if in doubt",
)

#: Ingredient-list phrasings that mark a sentence as a *menu item description* rather than a
#: statement about what the kitchen can do. Rule 1 says a dish name is not a claim, but the
#: claim verbs are deliberately subject-optional - `(?:we\s+)?serve` - so "Served with a side of
#: spicy vegan nacho cheese sauce" matched and was scored VERIFIED for vegan.
#:
#: These downgrade rather than drop, which is the honest reading: a vegan item on the menu is
#: genuine evidence that vegan food exists here, and no evidence at all about the kitchen's
#: handling. LIKELY means exactly that - good enough for a preference, never for an allergy.
MENU_ITEM_MARKERS: tuple[str, ...] = (
    "served with",
    "topped with",
    "comes with",
    "come with",
    "made with",
    "side of",
    "choice of",
    "your choice",
    "add ",
)

#: Negations that flip the meaning outright. Separate from disclaimers because these mean
#: "no, we do not", whereas a disclaimer means "yes, but with a caveat".
#:
#: Third-person forms ("does not offer") are listed alongside the first-person ones because
#: FAQ answers are written in the third person - "Subway does not offer gluten-free bread" -
#: and a negation the list misses is worse than no list at all: the sentence still matches
#: `CLAIM_PATTERNS` on its verb and diet term, so a missing marker promotes an explicit
#: refusal straight to VERIFIED.
NEGATION_MARKERS: tuple[str, ...] = (
    "do not offer",
    "don't offer",
    "does not offer",
    "doesn't offer",
    "do not serve",
    "don't serve",
    "does not serve",
    "doesn't serve",
    "do not have",
    "don't have",
    "does not have",
    "doesn't have",
    "do not provide",
    "don't provide",
    "does not provide",
    "doesn't provide",
    "do not carry",
    "does not carry",
    "unable to accommodate",
    "cannot accommodate",
    "can't accommodate",
    "cannot be made",
    "no longer offer",
    "no longer serve",
    "we do not provide",
)


#: Checked in order; the first hit decides. Disclaimers, hedges and menu-item phrasings all
#: land on LIKELY, but they are kept as separate lists because they are separate arguments -
#: "shared fryer" is a safety caveat, "may offer" is an epistemic hedge, "served with" is a
#: statement about a dish rather than a kitchen - and a reviewer auditing a downgrade needs to
#: know which one fired.
_DOWNGRADE_MARKERS: tuple[tuple[str, ...], ...] = (
    DISCLAIMER_MARKERS,
    HEDGE_MARKERS,
    MENU_ITEM_MARKERS,
)


def _classify(sentence: str) -> EvidenceLevel | None:
    """VERIFIED, LIKELY, or None (meaning: this sentence is not support, drop it).

    The order is load-bearing. Questions and negations must be tested before the downgrade
    markers, because "Do you offer gluten-free bread?" carries no marker at all and would
    otherwise fall through to VERIFIED - which is precisely how this module shipped a verified
    gluten-free claim built from an FAQ heading.
    """
    if is_question(sentence):
        # Rule 1b. A question states nothing, so it cannot be support at any level - not even
        # LIKELY.
        return None
    lowered = sentence.lower()
    if any(marker in lowered for marker in NEGATION_MARKERS):
        return None
    if any(marker in lowered for group in _DOWNGRADE_MARKERS for marker in group):
        # The claim is real but the restaurant declined to stand behind it - a safety caveat,
        # a hedge, or a dish description rather than a kitchen practice. LIKELY satisfies a
        # preference and can never satisfy an allergy, which is exactly the right outcome for
        # "gluten-free options, but shared fryer".
        return EvidenceLevel.LIKELY
    return EvidenceLevel.VERIFIED


def extract_dietary(
    page_text: str,
    *,
    source_url: str,
    fetched_at: dt.datetime,
    max_snippet: int = 300,
) -> list[DietarySupport]:
    """Find first-party dietary claims. Returns one `DietarySupport` per kind found.

    Where a page makes several statements about the same kind, the strongest level wins but
    *every* supporting sentence is kept as evidence - including a caveat sentence that
    downgraded the level, because a reviewer asking "why is this only likely?" needs to see
    the sentence that caused it.
    """
    found: dict[DietKind, tuple[EvidenceLevel, list[Provenanced[str]]]] = {}

    usable = [s for s in sentences(page_text) if len(s) <= 600]
    # A wall of text with no sentence breaks is almost always a navigation dump or a whole
    # menu glued together. Quoting 600 characters of it would be useless as evidence.

    # Pass 1: which kinds does the page caveat *by name*, anywhere on the page?
    #
    # Two passes rather than one because a caveat very often sits in its own sentence next to
    # the claim: "We offer gluten-free bread. Items may contain trace amounts of gluten." A
    # single-pass reader scoped to the claim sentence scores that VERIFIED, which is precisely
    # the false assurance this module exists to prevent.
    #
    # The downgrade is keyed on the diet kind being *named* in the caveat, not on the caveat
    # existing. That is what keeps the two requirements compatible: a generic "items may
    # contain allergens" footer - which nearly every restaurant site carries - names no kind
    # and so suppresses nothing, while "may contain trace amounts of gluten" suppresses
    # exactly gluten. Without that distinction, VERIFIED would be unreachable for every
    # restaurant with a boilerplate footer.
    #
    # `is_question` is deliberately *not* applied in this pass. A caveat phrased as a question
    # ("Is there a cross-contamination risk with gluten?") still only ever downgrades, and
    # downgrading is the safe direction. The gate exists to stop questions manufacturing
    # assurance, not to stop them withholding it.
    caveated: dict[DietKind, list[str]] = {}
    for sentence in usable:
        lowered = sentence.lower()
        if not any(marker in lowered for marker in DISCLAIMER_MARKERS):
            continue
        for kind, terms in _CAVEAT_TERMS.items():
            if any(re.search(term, lowered, re.IGNORECASE) for term in terms):
                caveated.setdefault(kind, []).append(sentence)

    # Pass 2: the claims themselves.
    for sentence in usable:
        for kind, pattern in CLAIM_PATTERNS.items():
            if not pattern.search(sentence):
                continue
            level = _classify(sentence)
            if level is None:
                # Either an outright negation ("we do not offer gluten-free options") or a
                # question ("do you offer gluten-free options?"). Neither becomes a
                # DietarySupport: support at any level would misrepresent a refusal as a weak
                # yes, or an enquiry as an answer. Negations are recorded separately by
                # `find_contradictions`; questions are recorded nowhere, which is correct.
                continue
            if kind in caveated:
                level = EvidenceLevel.LIKELY
            snippet = sentence[:max_snippet]
            evidence = Provenanced[str](
                value=snippet,
                source=SourceKind.SITE,
                source_url=source_url,
                fetched_at=fetched_at,
                confidence=(
                    Confidence.HIGH if level is EvidenceLevel.VERIFIED else Confidence.MEDIUM
                ),
                snippet=snippet,
            )
            if kind in found:
                existing_level, items = found[kind]
                items.append(evidence)
                # VERIFIED outranks LIKELY; order in the file is strongest-first.
                best = min(existing_level, level, key=_LEVEL_ORDER.index)
                found[kind] = (best, items)
            else:
                found[kind] = (level, [evidence])

    # Attach the caveat sentences that caused a downgrade. A reviewer - or a diner reading
    # "likely" in the constraint matrix - needs to see the restaurant's own words that made it
    # less than verified, not merely the level.
    for kind, (_level, items) in found.items():
        for caveat in caveated.get(kind, []):
            snippet = caveat[:max_snippet]
            if any(e.value == snippet for e in items):
                continue
            items.append(
                Provenanced[str](
                    value=snippet,
                    source=SourceKind.SITE,
                    source_url=source_url,
                    fetched_at=fetched_at,
                    confidence=Confidence.MEDIUM,
                    snippet=snippet,
                )
            )

    return [
        DietarySupport(kind=kind, level=level, evidence=tuple(items))
        for kind, (level, items) in sorted(found.items(), key=lambda kv: kv[0].value)
    ]


_LEVEL_ORDER = [EvidenceLevel.VERIFIED, EvidenceLevel.LIKELY, EvidenceLevel.UNKNOWN]


def find_contradictions(
    page_text: str,
    *,
    source_url: str,
    fetched_at: dt.datetime,
    max_snippet: int = 300,
) -> dict[DietKind, Provenanced[str]]:
    """Statements that a need explicitly *cannot* be met.

    Separate from `extract_dietary` because a refusal is not weak support, and recording it as
    `DietarySupport(level=UNKNOWN)` would blur the two. `safety.dietary.resolve_need` takes
    `contradicted` as an argument and turns it into `FAILS`, which is the only route to that
    status - absence of evidence never reaches it.

    This exists because the first version of the extractor simply dropped negated sentences,
    which made "we do not offer gluten-free options" indistinguishable from a page that never
    mentioned gluten. The first is worth telling a diner; the second is worth a phone call.
    They should not collapse into the same answer.
    """
    found: dict[DietKind, Provenanced[str]] = {}
    for sentence in sentences(page_text):
        if len(sentence) > 600:
            continue
        if is_question(sentence):
            # "Don't have gluten-free bread? Ask us about substitutions." is a prompt, not a
            # refusal. Recording it as a contradiction would resolve the need to FAILS and
            # tell a diner the kitchen had said no when it had said the opposite.
            continue
        lowered = sentence.lower()
        if not any(marker in lowered for marker in NEGATION_MARKERS):
            continue
        for kind, terms in _DIET_TERMS.items():
            if kind in found:
                continue
            if any(re.search(term, lowered, re.IGNORECASE) for term in terms):
                snippet = sentence[:max_snippet]
                found[kind] = Provenanced[str](
                    value=snippet,
                    source=SourceKind.SITE,
                    source_url=source_url,
                    fetched_at=fetched_at,
                    confidence=Confidence.HIGH,
                    snippet=snippet,
                )
    return found


# ---------------------------------------------------------------------------
# Menu text
# ---------------------------------------------------------------------------

_NAV_NOISE_RE = re.compile(
    r"^(home|menu|about|contact|order online|reservations?|gift cards?|careers|privacy|"
    r"terms|follow us|sign up|subscribe|©.*|all rights reserved.*|skip to .*)$",
    re.IGNORECASE,
)


def extract_menu_text(page_text: str, *, max_chars: int = 4000) -> str | None:
    """Collect dish-like lines for the lexical index and the embedding.

    Not a menu *parser*. The brief explicitly does not ask for per-item prices, and inventing
    structure here would mean claiming to know a dish's price or ingredients, which this text
    does not establish. What it produces is searchable prose: enough for "dim sum" or "birria"
    to match, with navigation chrome stripped so the index is not full of "Order Online".
    """
    lines: list[str] = []
    seen: set[str] = set()
    for raw in page_text.split("\n"):
        line = raw.strip(" ·|-\t")
        if len(line) < 3 or len(line) > 200:
            continue
        if _NAV_NOISE_RE.match(line):
            continue
        if line.lower() in seen:
            continue
        # A line with no letters is a price list or a row of separators.
        if not re.search(r"[A-Za-z]{3}", line):
            continue
        seen.add(line.lower())
        lines.append(line)
        if sum(len(x) for x in lines) > max_chars:
            break
    if not lines:
        return None
    joined = " · ".join(lines)[:max_chars]
    return joined or None


# ---------------------------------------------------------------------------
# Hours
# ---------------------------------------------------------------------------

_HOURS_LINE_RE = re.compile(
    r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s*(?:[-–—]\s*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?)?\s*:?\s*"
    r"\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s*[-–—]\s*\d{1,2}(?::\d{2})?\s*(?:am|pm)?",
    re.IGNORECASE,
)


def find_hours_lines(page_text: str, *, limit: int = 14) -> list[str]:
    """Lines that look like published opening hours.

    Returned as raw strings and deliberately **not** parsed into a `HoursRecord` here. Website
    hours come in dozens of layouts ("Tue-Sun 11-9", "Lunch 11:30am-2pm, Dinner 5-10"), and a
    parser confident enough to turn all of them into structured hours would be confident
    enough to get them wrong. Hours drive a hard constraint, so the KB keeps the OSM-derived
    structured hours and treats these as corroboration a human or the researcher node can
    read - a deliberate scope limit, recorded as such.
    """
    hits: list[str] = []
    for line in page_text.split("\n"):
        stripped = line.strip()
        if 5 < len(stripped) < 160 and _HOURS_LINE_RE.search(stripped):
            hits.append(stripped)
            if len(hits) >= limit:
                break
    return hits


# ---------------------------------------------------------------------------
# Page-level entry point
# ---------------------------------------------------------------------------


class ExtractedPage(BaseModel):
    """Everything one fetched page yielded."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    fetched_at: dt.datetime
    dietary: tuple[DietarySupport, ...] = ()
    contradictions: Mapping[DietKind, Provenanced[str]] = Field(default_factory=dict)
    menu_text: str | None = None
    hours_lines: tuple[str, ...] = ()
    text_chars: int = 0

    @property
    def is_empty(self) -> bool:
        return not (self.dietary or self.contradictions or self.menu_text or self.hours_lines)


def extract_page(result: FetchResult) -> ExtractedPage | None:
    """Extract from one `FetchResult`. Returns None if there was nothing to read."""
    if result.html is None or result.status != 200:
        return None
    text = visible_text(result.html)
    if not text:
        return None
    return ExtractedPage(
        url=result.final_url or result.requested_url,
        fetched_at=result.fetched_at,
        dietary=tuple(
            extract_dietary(
                text,
                source_url=result.final_url or result.requested_url,
                fetched_at=result.fetched_at,
            )
        ),
        contradictions=find_contradictions(
            text,
            source_url=result.final_url or result.requested_url,
            fetched_at=result.fetched_at,
        ),
        menu_text=extract_menu_text(text),
        hours_lines=tuple(find_hours_lines(text)),
        text_chars=len(text),
    )


def merge_pages(pages: Iterable[ExtractedPage]) -> ExtractedPage | None:
    """Combine several pages from one restaurant into a single result.

    A restaurant's allergen statement is usually on a different page from its menu, so the
    pages must be merged rather than picked between. For dietary support the strongest level
    across pages wins and all evidence is concatenated - a dedicated allergen page saying
    "certified gluten-free kitchen" should not be weakened because the menu page also carries
    a generic "may contain" footer, but that footer stays visible in the evidence list.
    """
    ordered = sorted(pages, key=lambda p: p.url)
    if not ordered:
        return None

    by_kind: dict[DietKind, tuple[EvidenceLevel, list[Provenanced[str]]]] = {}
    for page in ordered:
        for support in page.dietary:
            if support.kind in by_kind:
                level, items = by_kind[support.kind]
                items.extend(support.evidence)
                by_kind[support.kind] = (
                    min(level, support.level, key=_LEVEL_ORDER.index),
                    items,
                )
            else:
                by_kind[support.kind] = (support.level, list(support.evidence))

    contradictions: dict[DietKind, Provenanced[str]] = {}
    for page in ordered:
        for kind, evidence in page.contradictions.items():
            contradictions.setdefault(kind, evidence)

    menus = [p.menu_text for p in ordered if p.menu_text]
    hours_lines: list[str] = []
    for page in ordered:
        for line in page.hours_lines:
            if line not in hours_lines:
                hours_lines.append(line)

    return ExtractedPage(
        url=ordered[0].url,
        fetched_at=max(p.fetched_at for p in ordered),
        dietary=tuple(
            DietarySupport(kind=kind, level=level, evidence=tuple(items))
            for kind, (level, items) in sorted(by_kind.items(), key=lambda kv: kv[0].value)
        ),
        contradictions=contradictions,
        # Longest rather than concatenated: joining several pages' menu text mostly
        # duplicates navigation and dilutes the embedding.
        menu_text=max(menus, key=len) if menus else None,
        hours_lines=tuple(hours_lines[:14]),
        text_chars=sum(p.text_chars for p in ordered),
    )


def summarise_levels(supports: Sequence[DietarySupport]) -> dict[str, int]:
    """Counts by level, for the build report."""
    counts: dict[str, int] = {}
    for support in supports:
        counts[support.level.value] = counts.get(support.level.value, 0) + 1
    return counts
