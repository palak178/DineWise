"""Stage 2b: vector search over the HNSW index.

The vector half exists for the requests keyword search cannot answer. "Somewhere lively for a
birthday" shares no words with "a festive neighbourhood institution", and no amount of stemming
connects them. Conversely a vector index will happily return something *adjacent* to halal when
the diner means halal, which is why this never runs alone - see `fuse.py`.

Cosine distance, matching the HNSW index's `vector_cosine_ops`. If the index and the query
disagreed about the metric, PostgreSQL would silently stop using the index and fall back to a
sequential scan: correct answers, quietly no index, and nothing in the output to say so.

Honest position: whether this half earns its place is a measurable question, not an assumption.
`make eval-retrieval` reports recall with and without it, and if fusion does not beat lexical
alone on our data, that result gets reported rather than buried.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy import Select, select

from dinewise.db.models import RestaurantRow
from dinewise.kb.embed import embed_texts

if TYPE_CHECKING:
    from collections.abc import Sequence

logger = logging.getLogger(__name__)

__all__ = ["build_semantic_query", "compose_semantic_profile", "embed_query"]


def compose_semantic_profile(
    *,
    cuisines: Sequence[str] = (),
    style_tags: Sequence[str] = (),
    neighborhoods: Sequence[str] = (),
    occasion: str | None = None,
    free_text: str | None = None,
) -> str:
    """Build the query text, mirroring how `kb.embed.compose_profile` builds the row text.

    The two compositions have to use the same vocabulary and the same separator, or query and
    document land in different regions of the space for purely formatting reasons. Underscores
    are expanded here for the same reason they are there: "good_for_groups" is one odd token,
    "good for groups" is three useful ones.
    """
    parts: list[str] = []
    parts.extend(c.replace("_", " ") for c in cuisines)
    parts.extend(s.replace("_", " ") for s in style_tags)
    parts.extend(n.replace("-", " ") for n in neighborhoods)
    if occasion:
        parts.append(occasion)
    if free_text:
        parts.append(free_text)
    return " · ".join(p.strip() for p in parts if p.strip())


def embed_query(text: str) -> list[float]:
    """Embed one query string. Same model as the rows, necessarily."""
    vectors = embed_texts([text])
    return vectors[0]


def build_semantic_query(
    vector: Sequence[float],
    *,
    limit: int = 50,
    restrict_to: Sequence[str] | None = None,
) -> Select[str, float]:
    """Rank by cosine distance. Returns (id, distance) - lower is closer.

    Distance rather than a similarity score, because that is what pgvector's operator returns
    and converting it here would invite someone to compare it against the lexical score. The
    two are not comparable - that is the whole reason fusion is rank-based.
    """
    distance = RestaurantRow.embedding.cosine_distance(list(vector))
    query = (
        select(RestaurantRow.id, distance.label("distance"))
        # Rows without an embedding are excluded rather than sorted last: a NULL distance
        # would sort unpredictably across PostgreSQL versions, and a row with no vector has
        # no opinion about this query. It can still arrive through the lexical half.
        .where(RestaurantRow.embedding.is_not(None))
        .order_by(distance, RestaurantRow.id)
        .limit(limit)
    )
    if restrict_to is not None:
        query = query.where(RestaurantRow.id.in_(list(restrict_to)))
    return query
