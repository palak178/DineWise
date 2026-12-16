"""Hybrid retrieval against a real PostgreSQL with the real knowledge base.

Marked `needs_db`. This is where the retrieval layer is actually tested, and the unit suites
say so themselves: `ts_rank` weighting, `websearch_to_tsquery` parsing, array overlap, HNSW
cosine ordering and `vector` round-tripping are all PostgreSQL behaviour, and a compiled
query proves only that it was spelled correctly. The precedent in this repo is unambiguous -
thirty-six unit tests compiled the schema's DDL happily while `alembic upgrade head` could not
run at all.

These tests read the KB rather than writing fixtures into it, because the thing worth checking
is that retrieval works on *this* data: 121 restaurants, 13 verified and 5 likely dietary
statements, menu text for 69% of rows, price band for none of them. A synthetic fixture would
be uniformly populated and would quietly stop exercising the null-handling that the real
distribution makes unavoidable.

Counts here are descriptive, not assertions - they moved once already when the extractor was
tightened, and a test that hard-codes them breaks on every honest KB rebuild. Where a test
needs a row of a particular shape it queries for that shape; see
`test_a_verified_dietary_statement_is_read_from_the_database` for what happens when it does
not.

Run with `make db-up && pytest -m needs_db`.
"""

from __future__ import annotations

import datetime as dt

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dinewise.config import get_settings
from dinewise.db.models import RestaurantRow
from dinewise.retrieval.filters import FilterSpec, build_filter_query, count_query
from dinewise.retrieval.fuse import fuse_ranks, rerank
from dinewise.retrieval.lexical import build_lexical_query, compose_query_text
from dinewise.retrieval.search import GapKind, SearchSpec, search
from dinewise.retrieval.semantic import (
    build_semantic_query,
    compose_semantic_profile,
    embed_query,
)
from dinewise.schemas import PREFERENCE_ONLY_KINDS, DietaryNeed, DietKind, Severity

pytestmark = [pytest.mark.needs_db, pytest.mark.asyncio]

CHRISTMAS_EVENING = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)
ORDINARY_EVENING = dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC)


@pytest.fixture
async def session():  # type: ignore[no-untyped-def]
    settings = get_settings()
    engine = create_async_engine(settings.database_url, **settings.engine_kwargs())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            yield s
    finally:
        await engine.dispose()


@pytest.fixture
async def kb_is_populated(session) -> None:  # type: ignore[no-untyped-def]
    """Skip rather than fail when the KB has not been built.

    A failure here would read as "retrieval is broken" when the real cause is an empty
    database, and sending someone to debug the wrong layer is worse than skipping.
    """
    count = (
        await session.execute(sa.select(sa.func.count()).select_from(RestaurantRow))
    ).scalar_one()
    if count < 50:
        pytest.skip(f"knowledge base has only {count} rows; run `make kb` first")


class TestFiltersAgainstRealRows:
    async def test_a_neighborhood_filter_returns_only_that_neighborhood(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = (
            (await session.execute(build_filter_query(FilterSpec(neighborhoods=["mission"]))))
            .scalars()
            .all()
        )
        assert rows
        assert {r.neighborhood for r in rows} == {"mission"}

    async def test_an_unconfigured_neighborhood_returns_nothing_rather_than_everything(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = (
            (await session.execute(build_filter_query(FilterSpec(neighborhoods=["atlantis"]))))
            .scalars()
            .all()
        )
        assert list(rows) == []

    async def test_cuisine_overlap_matches_any_requested_cuisine(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = (
            (await session.execute(build_filter_query(FilterSpec(cuisines=["mexican", "chinese"]))))
            .scalars()
            .all()
        )
        assert rows
        for row in rows:
            assert {"mexican", "chinese"} & set(row.cuisines)

    async def test_a_price_filter_keeps_rows_whose_price_is_unknown(
        self, session, kb_is_populated
    ) -> None:
        """The asymmetry that keeps the candidate set non-empty on real data: OSM states a
        price band for none of these 121 rows, so a filter that excluded nulls would return
        zero and the product would report that San Francisco has no cheap restaurants."""
        unpriced = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(RestaurantRow)
                .where(RestaurantRow.price_band.is_(None))
            )
        ).scalar_one()
        rows = (
            (await session.execute(build_filter_query(FilterSpec(max_price_band=2))))
            .scalars()
            .all()
        )
        assert unpriced > 0, "this test is only meaningful while price_band is mostly null"
        assert len(rows) >= unpriced

    async def test_a_large_party_keeps_rows_that_say_nothing_about_capacity(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = (await session.execute(build_filter_query(FilterSpec(party_size=8)))).scalars().all()
        assert rows, "no row states a party-size maximum, so all of them must survive"

    async def test_declaring_an_allergy_removes_no_rows(self, session, kb_is_populated) -> None:
        """The decision this layer is built around, verified on real data rather than on the
        compiled SQL: a coeliac diner must still see the restaurants nobody has asked yet, so
        that the product can hand over a phone number instead of silently shortening the list.
        """
        spec = FilterSpec(neighborhoods=["mission"])
        need = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
        without = (await session.execute(count_query(spec))).scalar_one()
        with_allergy = (await session.execute(count_query(spec, (need,)))).scalar_one()
        assert with_allergy == without > 0


class TestLexicalRankingOnRealText:
    async def test_a_cuisine_word_returns_restaurants_tagged_with_it(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = (await session.execute(build_lexical_query("mexican", limit=10))).all()
        assert rows
        ids = [rid for rid, _ in rows]
        fetched = (
            (await session.execute(sa.select(RestaurantRow).where(RestaurantRow.id.in_(ids))))
            .scalars()
            .all()
        )
        assert any("mexican" in r.cuisines for r in fetched)

    async def test_scores_are_positive_and_descending(self, session, kb_is_populated) -> None:  # type: ignore[no-untyped-def]
        rows = (await session.execute(build_lexical_query("taqueria", limit=10))).all()
        scores = [score for _, score in rows]
        assert all(s > 0 for s in scores), "a zero score means @@ matched nothing"
        assert scores == sorted(scores, reverse=True)

    async def test_a_name_match_outranks_an_incidental_menu_mention(
        self, session, kb_is_populated
    ) -> None:
        """What the `{0.1,0.3,0.6,1.0}` weights buy. Verified against whatever the corpus
        actually contains rather than a planted row: the restaurant whose *name* contains the
        term must come first."""
        term = "pizza"
        rows = (await session.execute(build_lexical_query(term, limit=20))).all()
        if not rows:
            pytest.skip(f"no restaurant matches {term!r} in this snapshot")
        ids = [rid for rid, _ in rows]
        fetched = {
            r.id: r
            for r in (
                await session.execute(sa.select(RestaurantRow).where(RestaurantRow.id.in_(ids)))
            )
            .scalars()
            .all()
        }
        named = [rid for rid in ids if term in fetched[rid].name.lower()]
        if not named:
            pytest.skip(f"no restaurant has {term!r} in its name in this snapshot")
        first_named = ids.index(named[0])
        unnamed_before = [rid for rid in ids[:first_named] if term not in fetched[rid].name.lower()]
        assert not unnamed_before, (
            f"{unnamed_before} outranked a name match for {term!r}; the ts_rank weights are "
            "not being applied"
        )

    async def test_a_malformed_query_returns_empty_rather_than_raising(
        self, session, kb_is_populated
    ) -> None:
        """Why `websearch_to_tsquery` and not `to_tsquery`: a user typing `thai & ` must not
        become a 500."""
        rows = (await session.execute(build_lexical_query("thai & ", limit=5))).all()
        assert isinstance(rows, list)

    async def test_a_query_matching_nothing_returns_nothing(self, session, kb_is_populated) -> None:  # type: ignore[no-untyped-def]
        rows = (await session.execute(build_lexical_query("zzzxqq unlikelyterm", limit=5))).all()
        assert list(rows) == []

    async def test_restrict_to_is_honoured_against_real_ids(self, session, kb_is_populated) -> None:  # type: ignore[no-untyped-def]
        all_ids = list(
            (await session.execute(sa.select(RestaurantRow.id).limit(5))).scalars().all()
        )
        rows = (
            await session.execute(
                build_lexical_query("restaurant", limit=50, restrict_to=all_ids[:2])
            )
        ).all()
        assert {rid for rid, _ in rows} <= set(all_ids[:2])


class TestSemanticRankingOnRealVectors:
    async def test_a_descriptive_query_returns_results_ordered_by_distance(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        vector = embed_query(compose_semantic_profile(free_text="somewhere lively for a group"))
        rows = (await session.execute(build_semantic_query(vector, limit=10))).all()
        assert len(rows) == 10
        distances = [d for _, d in rows]
        assert distances == sorted(distances)
        assert all(0.0 <= d <= 2.0 for d in distances), "cosine distance is bounded [0, 2]"

    async def test_the_index_is_used_rather_than_a_sequential_scan(
        self, session, kb_is_populated
    ) -> None:
        """If the query's metric disagreed with the index's `vector_cosine_ops`, PostgreSQL
        would silently fall back to a sequential scan: right answers, no index, and nothing in
        the output to say so. The only way to catch that is to ask the planner.

        Two honest caveats, both handled below. At 121 rows the planner may legitimately
        prefer a sequential scan because the table is tiny, so `enable_seqscan` is turned off
        for the statement to ask "*can* this index serve this ordering" rather than "would you
        choose it today". And the EXPLAIN is written as raw SQL mirroring
        `build_semantic_query` rather than compiled from it, because rendering a parameterised
        SQLAlchemy statement into EXPLAIN text is driver-dependent - which means this test
        must be kept in step with that function by hand. The operator and the ORDER BY are the
        parts that matter, and both are asserted.
        """
        vector = embed_query("thai food")
        await session.execute(sa.text("SET LOCAL enable_seqscan = off"))
        rows = (
            await session.execute(
                sa.text(
                    "EXPLAIN SELECT id FROM restaurants WHERE embedding IS NOT NULL "
                    "ORDER BY embedding <=> CAST(:v AS vector) LIMIT 5"
                ),
                {"v": str(list(vector))},
            )
        ).all()
        plan = "\n".join(str(r[0]) for r in rows)
        assert "ix_restaurants_embedding_hnsw" in plan, (
            "the HNSW index cannot serve `<=>` ordering, so cosine ranking is a sequential "
            f"scan with nothing in the output to say so. Plan was:\n{plan}"
        )

    async def test_every_row_has_an_embedding_so_none_are_silently_dropped(
        self, session, kb_is_populated
    ) -> None:
        """`build_semantic_query` excludes NULL embeddings. That is correct, and it is only
        harmless while the fill rate is 1.0 - if it ever drops, the vector half starts
        silently ignoring rows and nothing says so."""
        missing = (
            await session.execute(
                sa.select(sa.func.count())
                .select_from(RestaurantRow)
                .where(RestaurantRow.embedding.is_(None))
            )
        ).scalar_one()
        assert missing == 0


class TestFusionOnRealRankings:
    async def test_the_two_halves_do_not_return_identical_orderings(
        self, session, kb_is_populated
    ) -> None:
        """If they agreed, fusion would be pure overhead and the honest move would be to drop
        one. This is the measurement that justifies the hybrid design existing at all."""
        text = "mexican tacos"
        lexical = [
            rid for rid, _ in (await session.execute(build_lexical_query(text, limit=20))).all()
        ]
        semantic = [
            rid
            for rid, _ in (
                await session.execute(build_semantic_query(embed_query(text), limit=20))
            ).all()
        ]
        if not lexical:
            pytest.skip("no lexical matches for the probe query in this snapshot")
        assert lexical != semantic[: len(lexical)], (
            "keyword and vector search returned the same order; fusion adds nothing here"
        )

    async def test_fusion_promotes_a_candidate_both_halves_agree_on(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        text = "mexican tacos"
        lexical = [
            rid for rid, _ in (await session.execute(build_lexical_query(text, limit=20))).all()
        ]
        semantic = [
            rid
            for rid, _ in (
                await session.execute(build_semantic_query(embed_query(text), limit=20))
            ).all()
        ]
        agreed = set(lexical) & set(semantic)
        if not agreed:
            pytest.skip("the two halves share no candidate for the probe query")
        fused = fuse_ranks(lexical, semantic)
        assert fused[0].restaurant_id in agreed
        assert fused[0].found_by == "both"

    async def test_rerank_runs_against_real_rows_without_losing_candidates(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        rows = {
            r.id: r
            for r in (
                await session.execute(build_filter_query(FilterSpec(neighborhoods=["mission"])))
            )
            .scalars()
            .all()
        }
        fused = fuse_ranks([], [], filtered_ids=list(rows))
        out = rerank(fused, rows, now=dt.datetime.now(dt.UTC))
        assert {c.restaurant_id for c in out} == set(rows)

    async def test_a_verified_dietary_statement_is_read_from_the_database(
        self, session, kb_is_populated
    ) -> None:
        """Proves the rerank's dietary branch reads the relationship correctly against real
        evidence rather than a constructed row - and it fails if `DietaryRow` ever stops being
        populated by the build, which it was for several commits.

        The kind is filtered to one that can actually *be* an allergy. The first version took
        whatever row the database returned first and forced `severity=ALLERGY` onto it, which
        passed only because that row happened to be `gluten_free`. Tightening the extractor
        changed the row ordering, the first row became `vegan`, and `DietaryNeed` correctly
        refused to call a dietary practice an allergen. The schema was right; the test was
        asserting against an accident of ordering.
        """
        # Derived from the schema's own constant, not a second hand-maintained list: a kind
        # added to `PREFERENCE_ONLY_KINDS` later must not be able to reintroduce this failure.
        allergen_kinds = [k.value for k in DietKind if k not in PREFERENCE_ONLY_KINDS]
        row = (
            (
                await session.execute(
                    sa.select(RestaurantRow)
                    .join(RestaurantRow.dietary)
                    .where(sa.text("restaurant_dietary.level = 'verified'"))
                    .where(
                        sa.text("restaurant_dietary.kind = any(:kinds)").bindparams(
                            kinds=allergen_kinds
                        )
                    )
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            pytest.skip("no verified allergen statement in this snapshot")
        kind = next(
            d.kind for d in row.dietary if d.level == "verified" and d.kind in allergen_kinds
        )
        need = DietaryNeed(kind=DietKind(kind), severity=Severity.ALLERGY)
        out = rerank(fuse_ranks([row.id], []), {row.id: row}, needs=[need])
        assert out[0].rank_adjustment > 0
        assert any("first-party" in r for r in out[0].reasons)


class TestSearchEndToEnd:
    async def test_a_well_covered_request_returns_candidates(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        result = await search(
            session,
            SearchSpec(neighborhoods=["mission"], cuisines=["mexican"], limit=10),
        )
        assert result.candidates
        assert result.filtered_count >= len(result.candidates)
        assert result.filters_applied

    async def test_an_impossible_request_reports_no_candidates_not_an_empty_success(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        result = await search(session, SearchSpec(neighborhoods=["atlantis"]))
        assert result.candidates == ()
        assert GapKind.NO_CANDIDATES in result.gap_report.kinds
        assert result.gap_report.should_escalate

    async def test_a_cuisine_absent_from_the_kb_is_reported_as_such(
        self, session, kb_is_populated
    ) -> None:
        """Class C in the eval plan: the agent must notice the knowledge base cannot answer
        and say which cuisine it could not find, not merely that something was missing."""
        result = await search(session, SearchSpec(cuisines=["turkish"], limit=5))
        kinds = result.gap_report.kinds
        assert GapKind.CUISINE_NOT_IN_KB in kinds or GapKind.NO_CANDIDATES in kinds
        assert "turkish" in result.gap_report.because()

    async def test_a_thin_neighborhood_escalates(self, session, kb_is_populated) -> None:
        """The brief's canonical case needs a neighborhood the KB covers thinly. Bayview is
        tiered `thin` by the build, and this asserts the tier actually drives the decision
        rather than merely being stored."""
        result = await search(session, SearchSpec(neighborhoods=["bayview"], limit=10))
        assert result.gap_report.should_escalate
        assert GapKind.THIN_COVERAGE in result.gap_report.kinds

    async def test_a_public_holiday_escalates_even_in_a_well_covered_neighborhood(
        self, session, kb_is_populated
    ) -> None:
        """Weekly hours do not govern 25 December. 108 of 121 rows have parsed weekly hours,
        so without this rule the agent would answer confidently from them."""
        result = await search(
            session,
            SearchSpec(neighborhoods=["mission"], when=CHRISTMAS_EVENING, limit=10),
        )
        assert GapKind.PUBLIC_HOLIDAY in result.gap_report.kinds
        assert "public holiday" in result.gap_report.because()

    async def test_an_allergy_escalates_when_nobody_has_published_a_statement(
        self, session, kb_is_populated
    ) -> None:
        """13 of 121 restaurants publish a dietary statement, so for almost any request this
        gap fires - which is the honest state of the data and exactly why the escalation path
        and the 'I cannot confirm' answer both have to exist."""
        need = DietaryNeed(kind=DietKind.PEANUT_FREE, severity=Severity.ALLERGY)
        result = await search(
            session, SearchSpec(neighborhoods=["mission"], needs=(need,), limit=10)
        )
        assert GapKind.ALLERGY_UNVERIFIED in result.gap_report.kinds
        assert "peanut_free" in result.gap_report.because()

    async def test_a_preference_does_not_escalate_on_its_own(
        self, session, kb_is_populated
    ) -> None:
        """The other half of the eval criterion: class A must not over-escalate. A vegan
        diner in a well-covered neighborhood with no datetime asked is answerable from the
        knowledge base."""
        need = DietaryNeed(kind=DietKind.VEGETARIAN, severity=Severity.PREFERENCE)
        result = await search(
            session,
            SearchSpec(neighborhoods=["mission"], cuisines=["mexican"], needs=(need,), limit=10),
        )
        assert GapKind.ALLERGY_UNVERIFIED not in result.gap_report.kinds

    async def test_the_trace_fields_are_populated_for_a_real_query(
        self, session, kb_is_populated
    ) -> None:
        """Everything the trace pane shows has to be present, or the UI renders a retrieval
        step with no explanation of how the candidates were chosen."""
        result = await search(
            session,
            SearchSpec(
                neighborhoods=["mission"],
                cuisines=["mexican"],
                style_tags=["casual"],
                free_text="tacos",
                occasion="birthday",
                limit=5,
            ),
        )
        assert result.lexical_query
        assert result.semantic_profile
        assert result.filters_applied
        assert result.gap_report.because()

    async def test_identical_requests_return_identical_candidate_order(
        self, session, kb_is_populated
    ) -> None:
        """An eval corpus depends on this. Nondeterminism here would show up as flaky grader
        results that look like model variance."""
        spec = SearchSpec(neighborhoods=["mission"], cuisines=["mexican"], limit=10)
        first = await search(session, spec, now=ORDINARY_EVENING)
        second = await search(session, spec, now=ORDINARY_EVENING)
        assert first.ids == second.ids

    async def test_the_lexical_text_and_semantic_profile_differ(
        self, session, kb_is_populated
    ) -> None:
        """They are composed by two different functions for two different indexes; if they
        were identical, one of the two compositions would be dead code."""
        result = await search(
            session,
            SearchSpec(
                neighborhoods=["mission"], cuisines=["mexican"], occasion="birthday", limit=5
            ),
        )
        assert result.lexical_query != result.semantic_profile
        assert "birthday" in result.semantic_profile
        assert "birthday" not in result.lexical_query

    async def test_a_candidate_set_is_never_larger_than_the_filtered_set(
        self, session, kb_is_populated
    ) -> None:
        """Restated as a live assertion: the rerank and fusion cannot admit a candidate the
        hard filters rejected. This is the invariant the whole safety argument rests on."""
        spec = SearchSpec(neighborhoods=["mission"], limit=100)
        result = await search(session, spec)
        filtered = (
            (await session.execute(build_filter_query(FilterSpec(neighborhoods=["mission"]))))
            .scalars()
            .all()
        )
        assert set(result.ids) <= {r.id for r in filtered}


class TestWhatOnlyRealDataExposes:
    async def test_the_query_composers_agree_with_what_was_indexed(
        self, session, kb_is_populated
    ) -> None:
        """A restaurant's own cuisine, fed back in as a query, must find it. If the query
        composer and the index composer drift apart - different separator, different
        underscore handling - recall degrades silently and nothing fails."""
        row = (
            (
                await session.execute(
                    sa.select(RestaurantRow)
                    .where(sa.func.cardinality(RestaurantRow.cuisines) > 0)
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        assert row is not None
        text = compose_query_text(cuisines=list(row.cuisines))
        found = [
            rid for rid, _ in (await session.execute(build_lexical_query(text, limit=100))).all()
        ]
        assert row.id in found, (
            f"{row.name} is tagged {row.cuisines} but querying its own cuisines did not "
            "return it; the query composer and the indexed document have drifted apart"
        )


class TestTheGapScopeIsWiredIntoSearchItself:
    """The unit tests pin `_recommendable`; these pin that `search` actually calls it.

    Two mutants survived the unit suite - one removing the scoping from `search` entirely,
    one applying it to allergies as well - because `_hours_gaps` and `_dietary_gaps` are
    tested as pure functions and nothing exercised the wiring between them. A fix nobody
    calls is not a fix.
    """

    async def test_widening_the_window_can_only_add_gaps(self, session, kb_is_populated) -> None:  # type: ignore[no-untyped-def]
        """The same request at two window sizes against the same rows.

        A pool-wide window must find at least as many hours gaps as a narrow one. If the
        scoping were not wired in, both calls would return identical reports and this would
        be the test that says so.
        """
        narrow = await search(
            session,
            SearchSpec(neighborhoods=["mission"], when=ORDINARY_EVENING, limit=20, recommendable=2),
            now=ORDINARY_EVENING,
        )
        wide = await search(
            session,
            SearchSpec(
                neighborhoods=["mission"], when=ORDINARY_EVENING, limit=20, recommendable=20
            ),
            now=ORDINARY_EVENING,
        )
        hours_kinds = {
            GapKind.HOURS_UNKNOWN,
            GapKind.HOURS_STALE,
            GapKind.HOURS_NOT_AUTHORITATIVE,
            GapKind.PUBLIC_HOLIDAY,
        }
        narrow_ids = {
            rid for g in narrow.gap_report.gaps if g.kind in hours_kinds for rid in g.restaurant_ids
        }
        wide_ids = {
            rid for g in wide.gap_report.gaps if g.kind in hours_kinds for rid in g.restaurant_ids
        }
        assert narrow_ids <= wide_ids
        assert len(narrow.candidates) == len(wide.candidates), (
            "the window must not change what is retrieved, only what is flagged"
        )

    async def test_every_flagged_restaurant_is_inside_the_window(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        """The property that makes the fallback rule mean what it says: a gap never names a
        restaurant the diner would not have been shown."""
        spec = SearchSpec(
            neighborhoods=["mission", "bayview"], when=ORDINARY_EVENING, limit=20, recommendable=4
        )
        result = await search(session, spec, now=ORDINARY_EVENING)
        window = {c.restaurant_id for c in result.candidates[: spec.recommendable]}
        for gap in result.gap_report.gaps:
            if gap.kind is GapKind.HOURS_UNKNOWN or gap.kind is GapKind.HOURS_NOT_AUTHORITATIVE:
                assert set(gap.restaurant_ids) <= window, (
                    f"{gap.kind.value} named a restaurant outside the recommendable window"
                )

    async def test_an_allergy_gap_still_reaches_past_the_window(
        self, session, kb_is_populated
    ) -> None:  # type: ignore[no-untyped-def]
        """The deliberate asymmetry, asserted against real rows rather than argued for in a
        docstring. If allergies were scoped like hours this would fail."""
        need = DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY)
        spec = SearchSpec(neighborhoods=["mission"], needs=[need], limit=20, recommendable=2)
        result = await search(session, spec, now=ORDINARY_EVENING)
        allergy = [g for g in result.gap_report.gaps if g.kind is GapKind.ALLERGY_UNVERIFIED]
        if not allergy:
            pytest.skip("no gluten-free allergy gap in the Mission at this snapshot")
        named = {rid for g in allergy for rid in g.restaurant_ids}
        assert len(named) > spec.recommendable, (
            "the allergy check should examine the whole pool, not the recommendable prefix"
        )
