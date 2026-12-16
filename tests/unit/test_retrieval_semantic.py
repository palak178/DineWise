"""Stage 2b: query-profile composition and the vector SQL.

`embed_query` is not exercised here: it loads a 130MB ONNX model, which does not belong in a
unit suite. It is one line over `kb.embed.embed_texts`, which has its own tests, and the
round trip through pgvector is covered in `tests/contract/`.

The composition test that matters is the mirror test: the query profile and the document
profile must use the same vocabulary and the same separator, because if they drift the two
land in different regions of the space for purely cosmetic reasons and recall quietly drops
with nothing failing anywhere.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy.dialects import postgresql

from dinewise.kb.embed import compose_profile
from dinewise.retrieval.semantic import build_semantic_query, compose_semantic_profile
from dinewise.schemas import (
    Confidence,
    CoverageTier,
    Provenanced,
    Restaurant,
    SourceKind,
)

VECTOR = [0.1] * 384


def sql(**kwargs: object) -> str:
    query = build_semantic_query(VECTOR, **kwargs)  # type: ignore[arg-type]
    return str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


class TestComposeSemanticProfile:
    def test_nothing_in_nothing_out(self) -> None:
        assert compose_semantic_profile() == ""

    def test_every_axis_is_included(self) -> None:
        text = compose_semantic_profile(
            cuisines=["thai"],
            style_tags=["lively"],
            neighborhoods=["hayes-valley"],
            occasion="birthday",
            free_text="somewhere with a bar",
        )
        for expected in ("thai", "lively", "hayes valley", "birthday", "somewhere with a bar"):
            assert expected in text

    def test_underscores_and_hyphens_are_expanded(self) -> None:
        text = compose_semantic_profile(
            style_tags=["good_for_groups"], neighborhoods=["inner-richmond"]
        )
        assert "good for groups" in text
        assert "inner richmond" in text

    def test_unlike_the_lexical_half_all_style_tags_are_kept(self) -> None:
        """Vector search has no AND semantics to eliminate everything, and style is precisely
        what this half is for."""
        text = compose_semantic_profile(style_tags=["a", "b", "c", "d", "e"])
        assert text.count("·") == 4

    def test_blank_parts_are_dropped(self) -> None:
        assert compose_semantic_profile(cuisines=["", " "], occasion="") == ""


class TestQueryAndDocumentCompositionsAgree:
    """The mirror test. Drift here is silent: nothing fails, recall just gets worse."""

    @staticmethod
    def _restaurant() -> Restaurant:
        def prov(value: str) -> Provenanced[str]:
            return Provenanced[str](
                value=value,
                source=SourceKind.OSM,
                source_url="https://example.com",
                fetched_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
                confidence=Confidence.HIGH,
            )

        return Restaurant(
            id="osm:node:1",
            name="Thai House",
            lat=37.76,
            lon=-122.42,
            neighborhood="inner-richmond",
            coverage_tier=CoverageTier.DEEP,
            website=prov("https://example.com"),
            phone=prov("+1 415 555 0100"),
            cuisines=("thai",),
            style_tags=("good_for_groups",),
            built_at=dt.datetime(2026, 12, 1, tzinfo=dt.UTC),
        )

    def test_both_sides_use_the_same_separator(self) -> None:
        document = compose_profile(self._restaurant())
        query = compose_semantic_profile(cuisines=["thai"], neighborhoods=["inner-richmond"])
        assert " · " in document
        assert " · " in query

    def test_both_sides_expand_underscores_and_hyphens_the_same_way(self) -> None:
        document = compose_profile(self._restaurant())
        query = compose_semantic_profile(
            style_tags=["good_for_groups"], neighborhoods=["inner-richmond"]
        )
        for token in ("good for groups", "inner richmond"):
            assert token in document, f"document side lost {token!r}"
            assert token in query, f"query side lost {token!r}"


class TestSemanticSql:
    def test_it_uses_cosine_distance_to_match_the_hnsw_index(self) -> None:
        """If the index and the query disagreed about the metric, PostgreSQL would silently
        stop using the index: correct answers, no index, and nothing in the output to say so."""
        assert "<=>" in sql()

    def test_rows_without_an_embedding_are_excluded(self) -> None:
        """A NULL distance sorts unpredictably across PostgreSQL versions, and a row with no
        vector has no opinion about this query. It can still arrive via the lexical half."""
        assert "restaurants.embedding IS NOT NULL" in sql()

    def test_it_orders_by_distance_ascending_then_id(self) -> None:
        compiled = sql()
        order = compiled[compiled.index("ORDER BY") :]
        assert "DESC" not in order, "lower cosine distance is closer"
        assert "restaurants.id" in order

    def test_the_limit_is_applied(self) -> None:
        assert "LIMIT 3" in sql(limit=3)

    def test_restrict_to_scopes_the_query(self) -> None:
        assert "restaurants.id IN ('a', 'b')" in sql(restrict_to=["a", "b"])

    def test_an_empty_restrict_to_is_honoured_rather_than_ignored(self) -> None:
        compiled = sql(restrict_to=[])
        assert "IN (NULL)" in compiled or "1 != 1" in compiled or "false" in compiled.lower()

    def test_it_selects_the_id_and_the_distance(self) -> None:
        compiled = sql()
        assert compiled.index("restaurants.id") < compiled.index("<=>")
