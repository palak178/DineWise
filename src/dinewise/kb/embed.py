"""Embeddings, generated locally.

`bge-small-en-v1.5` via FastEmbed: 384 dimensions, CPU, no API key, no per-run cost, no
network call inside the eval loop. A hosted embedding API would add a second vendor, a
recurring cost and a dependency that can rate-limit a grader run, in exchange for quality we
have not shown we need. If the retrieval evaluation comes in under target, swapping to a
hosted model is a config change - and that experiment is a line item, not an assumption.

The composed profile text is stored alongside the vector (`embedding_source`). Two reasons:
an embedding can be regenerated without re-deriving the composition, and when retrieval
returns something strange the first question is always "what did we actually embed?" - which
is unanswerable if only the 384 floats survive.
"""

from __future__ import annotations

import logging
import pathlib
from typing import TYPE_CHECKING, Any

from dinewise.config import EMBEDDING_CACHE_DIR, EMBEDDING_DIM, EMBEDDING_MODEL

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from dinewise.schemas import Restaurant

logger = logging.getLogger(__name__)

__all__ = ["compose_profile", "embed_restaurants", "embed_texts"]

_model: Any | None = None


def _get_model() -> Any:
    """Load the model once per process, from a pinned cache directory.

    Lazy on purpose: importing FastEmbed pulls in onnxruntime and, on a cold machine,
    downloads ~130MB of weights. Neither belongs on the import path of the API server or the
    unit test suite, which never embed anything.

    `cache_dir` is passed explicitly rather than left to FastEmbed's default - see
    `EMBEDDING_CACHE_DIR` for why a temp-dir default made the second KB rebuild fail.
    """
    global _model
    if _model is None:
        from fastembed import TextEmbedding

        cache_dir = pathlib.Path(EMBEDDING_CACHE_DIR).expanduser()
        cache_dir.mkdir(parents=True, exist_ok=True)
        logger.info("loading embedding model %s from %s", EMBEDDING_MODEL, cache_dir)
        _model = TextEmbedding(model_name=EMBEDDING_MODEL, cache_dir=str(cache_dir))
    return _model


def compose_profile(restaurant: Restaurant) -> str:
    """The text that gets embedded.

    Deliberately not the whole row. Three things are excluded for cause:

    - **Contact details and address.** Nobody searches semantically for a phone number, and
      including them dilutes the vector with tokens that carry no meaning about the food or
      the room.
    - **Hours.** They change weekly; the embedding would go stale for a reason that has
      nothing to do with what the restaurant is, and re-embedding on an hours refresh would
      be pure waste.
    - **Anything unverified as if verified.** Dietary support enters as plain words only
      where the evidence ladder already placed it; the vector carries no confidence, so a
      `likely` claim embedded identically to a `verified` one would launder the distinction
      the whole safety design rests on.

    What is included is what a diner's free-text description would plausibly match: the name,
    the cuisines, the style tags, the neighborhood, and menu text where a first-party page
    provided it.
    """
    parts: list[str] = [restaurant.name]
    if restaurant.cuisines:
        parts.append(" ".join(restaurant.cuisines))
    if restaurant.style_tags:
        # Underscores would survive tokenisation as noise: "good_for_groups" is one odd
        # token, "good for groups" is three useful ones.
        parts.append(" ".join(t.replace("_", " ") for t in restaurant.style_tags))
    parts.append(restaurant.neighborhood.replace("-", " "))
    if restaurant.menu_text is not None:
        # Capped: a long menu would dominate the vector and make every restaurant that
        # serves rice look alike.
        parts.append(restaurant.menu_text.value[:1500])
    return " · ".join(p for p in parts if p.strip())


def embed_texts(texts: Sequence[str]) -> list[list[float]]:
    """Embed a batch. Returns one 384-float vector per input, in order."""
    if not texts:
        return []
    vectors = [list(map(float, v)) for v in _get_model().embed(list(texts))]
    for i, vector in enumerate(vectors):
        if len(vector) != EMBEDDING_DIM:
            # A dimension mismatch would be accepted by Python and rejected by pgvector at
            # insert time, with an error that names neither the row nor the model.
            raise ValueError(
                f"{EMBEDDING_MODEL} returned {len(vector)} dimensions for item {i}, "
                f"expected {EMBEDDING_DIM}"
            )
    return vectors


def embed_restaurants(
    restaurants: Iterable[Restaurant],
) -> list[tuple[Restaurant, str, list[float]]]:
    """Compose and embed in one batch. Returns (restaurant, profile_text, vector)."""
    rows = list(restaurants)
    profiles = [compose_profile(r) for r in rows]
    vectors = embed_texts(profiles)
    logger.info("embedded %d restaurant profiles", len(rows))
    return list(zip(rows, profiles, vectors, strict=True))
