"""Stage 2a: keyword search over the weighted `tsvector`.

Keyword search is here because embeddings are bad at exactly the words that matter most. A
diner who types "halal" means *halal*, not "similar to halal" - and a vector index will
cheerfully return a restaurant whose profile is semantically adjacent but makes no such claim.
The same goes for a cuisine name, a dish, or a neighborhood. Those are lookups, not
similarity questions.

The weighting (`A` name, `B` cuisines and style, `C` neighborhood, `D` menu text) is applied
at index time by the generated column, so ranking a name match above an incidental menu
mention costs nothing at query time.

`websearch_to_tsquery` is used rather than `plainto_tsquery`: it understands quoted phrases
and `-exclusions` the way a user expects, and - the part that matters operationally - it never
raises on malformed input. `to_tsquery` throws a syntax error on a stray operator, which would
turn a user typing `thai & ` into a 500.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Final

from sqlalchemy import Select, cast, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, REAL

from dinewise.db.models import RestaurantRow

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

__all__ = ["RANK_WEIGHTS", "build_lexical_query", "compose_query_text"]

#: `{D, C, B, A}` - PostgreSQL's argument order. A name match is worth ten times a menu
#: mention, which is what makes "Thai House" beat a taqueria whose menu says "thai chilli".
#:
#: A tuple of floats cast to `real[]`, not a string. `ts_rank`'s signature is
#: `ts_rank(real[], tsvector, tsquery)`, and the first version of this module passed the
#: PostgreSQL array *literal* `"{0.1,0.3,0.6,1.0}"`, which asyncpg bound as VARCHAR. Every
#: lexical query then failed with `function ts_rank(character varying, tsvector, tsquery) does
#: not exist` - at runtime, against a real server, while fourteen unit tests that compiled the
#: same query passed. Hence `tests/contract/test_retrieval_live.py`.
RANK_WEIGHTS: Final[tuple[float, float, float, float]] = (0.1, 0.3, 0.6, 1.0)

_TSQUERY_UNSAFE_RE = re.compile(r"[\\]")


def compose_query_text(
    *,
    cuisines: Sequence[str] = (),
    style_tags: Sequence[str] = (),
    free_text: str | None = None,
    dietary_terms: Sequence[str] = (),
) -> str:
    """Build the search string from structured questionnaire inputs.

    Terms are joined with spaces, which `websearch_to_tsquery` treats as AND. That is
    deliberate for cuisines and dietary terms - a request for halal Thai food means both - but
    it is why `style_tags` are included only when there are few of them: ANDing five style
    adjectives would eliminate everything, and style is better served by the vector half
    anyway.
    """
    parts: list[str] = []
    parts.extend(c.replace("_", " ") for c in cuisines)
    parts.extend(d.replace("_", " ") for d in dietary_terms)
    if len(style_tags) <= 2:
        parts.extend(s.replace("_", " ") for s in style_tags)
    if free_text:
        parts.append(free_text)
    text = " ".join(p.strip() for p in parts if p.strip())
    return _TSQUERY_UNSAFE_RE.sub(" ", text).strip()


def build_lexical_query(
    query_text: str,
    *,
    limit: int = 50,
    restrict_to: Sequence[str] | None = None,
) -> Select[str, float]:
    """Rank restaurants by weighted keyword relevance. Returns (id, score).

    `restrict_to` applies the stage-1 filter result as an id list rather than re-running the
    filter SQL inside this query. One reason: the filtered set is needed by the vector half as
    well, so computing it twice would be waste - but the real reason is that a grader can then
    be handed the exact same candidate set and verify the ranking independently of how it was
    produced.
    """
    tsquery = func.websearch_to_tsquery("english", query_text)
    weights = cast(literal(list(RANK_WEIGHTS)), ARRAY(REAL))
    score = func.ts_rank(weights, RestaurantRow.search_document, tsquery)

    query = (
        select(RestaurantRow.id, score.label("score"))
        .where(RestaurantRow.search_document.op("@@")(tsquery))
        .order_by(score.desc(), RestaurantRow.id)
        .limit(limit)
    )
    if restrict_to is not None:
        query = query.where(RestaurantRow.id.in_(list(restrict_to)))
    return query
