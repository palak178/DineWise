"""Stage 2a: query composition and the keyword SQL.

The composition half is where most of the behaviour lives and it needs no database, so it is
tested properly here. The SQL half is compiled, not executed - `tests/contract/` runs it
against a real server, because `ts_rank` weights and `websearch_to_tsquery` semantics are
PostgreSQL behaviour, and a compile check would confirm only that we spelled them right.
"""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import postgresql

from dinewise.retrieval.lexical import (
    RANK_WEIGHTS,
    build_lexical_query,
    compose_query_text,
)


def compile_query(text: str, **kwargs: object) -> tuple[str, dict[str, object]]:
    """Compiled SQL text and its bound parameters.

    Without `literal_binds`, deliberately: the `'english'` argument to
    `websearch_to_tsquery` is a `REGCONFIG`, for which SQLAlchemy has no literal renderer, so
    inlining raises `CompileError`. Asserting on text plus parameters is the better test
    regardless - it checks the values the server will actually receive rather than a
    rendering of them.
    """
    compiled = build_lexical_query(text, **kwargs).compile(  # type: ignore[arg-type]
        dialect=postgresql.dialect()
    )
    return str(compiled), dict(compiled.params)


def sql(text: str, **kwargs: object) -> str:
    return compile_query(text, **kwargs)[0]


class TestComposeQueryText:
    def test_nothing_in_nothing_out(self) -> None:
        assert compose_query_text() == ""

    def test_cuisines_and_dietary_terms_are_both_included(self) -> None:
        text = compose_query_text(cuisines=["thai"], dietary_terms=["halal"])
        assert "thai" in text
        assert "halal" in text

    def test_underscores_become_spaces(self) -> None:
        """`gluten_free` is one odd token to a tokeniser; `gluten free` is two useful ones."""
        assert compose_query_text(dietary_terms=["gluten_free"]) == "gluten free"

    def test_two_style_tags_are_included_but_five_are_not(self) -> None:
        """Terms are ANDed by `websearch_to_tsquery`, so five style adjectives would eliminate
        every restaurant. Style is the vector half's job anyway."""
        assert "lively" in compose_query_text(style_tags=["lively", "casual"])
        many = compose_query_text(
            cuisines=["thai"], style_tags=["lively", "casual", "romantic", "quiet", "loud"]
        )
        assert many == "thai"

    def test_free_text_is_appended_verbatim(self) -> None:
        assert "birthday dinner" in compose_query_text(free_text="birthday dinner")

    def test_backslashes_are_stripped_rather_than_passed_through(self) -> None:
        """Belt and braces: `websearch_to_tsquery` does not raise on malformed input, but a
        backslash is the one character that has bitten tsquery escaping historically."""
        assert "\\" not in compose_query_text(free_text="a \\ b")

    def test_blank_and_whitespace_only_parts_are_dropped(self) -> None:
        assert compose_query_text(cuisines=["", "  "], free_text="   ") == ""

    def test_the_result_is_stripped(self) -> None:
        assert compose_query_text(cuisines=["thai"], free_text=" quiet ") == "thai quiet"


class TestLexicalSql:
    def test_it_uses_websearch_to_tsquery_not_to_tsquery(self) -> None:
        """`to_tsquery` raises a syntax error on a stray operator, which would turn a user
        typing `thai & ` into a 500. `websearch_to_tsquery` never raises."""
        compiled = sql("thai")
        assert "websearch_to_tsquery" in compiled
        assert "to_tsquery('english', 'thai')" not in compiled.replace("websearch_", "")

    def test_the_weights_rank_a_name_above_a_menu_mention(self) -> None:
        """`{D, C, B, A}` in PostgreSQL's argument order. This is what makes "Thai House" beat
        a taqueria whose menu happens to say "thai chilli"."""
        assert list(RANK_WEIGHTS) == sorted(RANK_WEIGHTS), "D through A must be ascending"
        assert RANK_WEIGHTS[-1] == 1.0
        assert RANK_WEIGHTS[-1] / RANK_WEIGHTS[0] == pytest.approx(10.0)

    def test_the_weights_are_numbers_cast_to_a_real_array_not_a_string(self) -> None:
        """`ts_rank(real[], tsvector, tsquery)` is the only overload that exists. Passing the
        array literal `'{0.1,...}'` makes asyncpg bind VARCHAR, and every lexical query fails
        at runtime with `function ts_rank(character varying, ...) does not exist` - which is
        what happened, while this file's other thirteen tests passed."""
        assert all(isinstance(w, float) for w in RANK_WEIGHTS)
        text, _ = compile_query("thai")
        assert "CAST(" in text
        assert "REAL[]" in text.upper()

    def test_it_selects_the_id_and_the_score_in_that_order(self) -> None:
        compiled = sql("thai")
        assert compiled.index("restaurants.id") < compiled.index("ts_rank")

    def test_it_filters_on_the_match_as_well_as_ordering_by_it(self) -> None:
        """Without `@@` the query returns every restaurant ranked zero, which looks like a
        working search and is not one."""
        assert "@@" in sql("thai")

    def test_ordering_is_by_score_then_id_for_determinism(self) -> None:
        compiled = sql("thai")
        order = compiled[compiled.index("ORDER BY") :]
        assert "DESC" in order
        assert "restaurants.id" in order

    def test_the_query_text_reaches_the_server_unaltered(self) -> None:
        _, params = compile_query("halal thai")
        assert "halal thai" in params.values()

    def test_the_limit_is_applied(self) -> None:
        text, params = compile_query("thai", limit=7)
        assert "LIMIT" in text
        assert 7 in params.values()

    def test_restrict_to_scopes_the_query_to_the_filtered_set(self) -> None:
        text, params = compile_query("thai", restrict_to=["a", "b"])
        assert "restaurants.id IN" in text
        assert ["a", "b"] in params.values()

    def test_an_empty_restrict_to_is_honoured_rather_than_ignored(self) -> None:
        """An empty filter result means nothing qualified. Treating `[]` as "no restriction"
        would return the whole corpus for a query that should return nothing - the most
        dangerous kind of bug available here, because it looks like success."""
        text, params = compile_query("thai", restrict_to=[])
        assert "restaurants.id IN" in text
        assert [] in params.values()

    def test_no_restriction_is_applied_when_restrict_to_is_none(self) -> None:
        assert "restaurants.id IN" not in sql("thai")
