"""The migration against a real PostgreSQL server.

Marked `needs_db` and skipped by default, because it needs a server the default test run
does not have. It is also the only place in the suite where the DDL is *executed* rather
than compiled, which turned out to matter: 36 unit tests compiled this schema happily while
`alembic upgrade head` could not run at all, because PostgreSQL checks the volatility of a
generated column's expression at execution time and the dialect does not check it ever.

Run with `make db-up && pytest -m needs_db`, or let CI's `migrations` job do it.
"""

from __future__ import annotations

import datetime as dt
from typing import ClassVar

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from dinewise.config import get_settings

pytestmark = [pytest.mark.needs_db, pytest.mark.asyncio]


@pytest.fixture
async def engine():  # type: ignore[no-untyped-def]
    settings = get_settings()
    eng = create_async_engine(settings.database_url, **settings.engine_kwargs())
    try:
        yield eng
    finally:
        await eng.dispose()


async def _scalar(engine, sql: str, **params: object):  # type: ignore[no-untyped-def]
    async with engine.connect() as conn:
        return await conn.scalar(sa.text(sql), params)


class TestSchemaExistsOnARealServer:
    async def test_every_expected_table_was_created(self, engine) -> None:  # type: ignore[no-untyped-def]
        count = await _scalar(
            engine,
            "SELECT count(*) FROM pg_tables WHERE schemaname='public' "
            "AND tablename IN ('restaurants','restaurant_dietary','runs','trace_events',"
            "'kb_snapshots')",
        )
        assert count == 5

    async def test_pgvector_and_pg_trgm_are_installed(self, engine) -> None:  # type: ignore[no-untyped-def]
        exts = await _scalar(
            engine,
            "SELECT count(*) FROM pg_extension WHERE extname IN ('vector','pg_trgm')",
        )
        assert exts == 2, "the migration must be self-sufficient; Neon never runs initdb"

    async def test_the_immutable_wrapper_exists_and_is_immutable(self, engine) -> None:  # type: ignore[no-untyped-def]
        """If this is ever recreated as STABLE, the generated column stops being creatable
        and a fresh deployment fails at migration time rather than at runtime."""
        # Cast in SQL rather than comparing in Python: `provolatile` is PostgreSQL's `"char"`
        # type, which asyncpg hands back as `b'i'`, and `b'i' == 'i'` is quietly False.
        vol = await _scalar(
            engine,
            "SELECT provolatile::text FROM pg_proc WHERE proname='dinewise_array_to_string'",
        )
        assert vol == "i", f"dinewise_array_to_string must be IMMUTABLE, got {vol!r}"

    async def test_hnsw_index_uses_cosine_distance(self, engine) -> None:  # type: ignore[no-untyped-def]
        """Cosine, not L2: the embeddings are normalised, and an L2 index would silently
        rank by a different metric than the query asks for."""
        definition = await _scalar(
            engine,
            "SELECT indexdef FROM pg_indexes WHERE indexname='ix_restaurants_embedding_hnsw'",
        )
        assert definition is not None
        assert "vector_cosine_ops" in definition
        assert "hnsw" in definition.lower()


class TestGeneratedColumnActuallyComputes:
    """The bug this file exists for was invisible to the compiler. These assertions watch
    PostgreSQL do the work, inside a transaction that is always rolled back - no synthesized
    restaurant row may ever survive a test run."""

    _ROW: ClassVar[dict[str, object]] = {
        "id": "test:rollback:fts",
        "name": "Placeholder Noodle Bar",
        "cuisines": ["thai", "vietnamese"],
        "style_tags": ["cosy", "good_for_groups"],
        "neighborhood": "inner-richmond",
        "menu_text": "rice noodles and broth",
        "website": "https://example.invalid",
        "phone": "+15555550100",
        "coverage_tier": "deep",
        "lat": 37.78,
        "lon": -122.46,
    }

    _INSERT = sa.text(
        "INSERT INTO restaurants (id, name, cuisines, style_tags, neighborhood, menu_text,"
        " website, phone, coverage_tier, lat, lon, built_at)"
        " VALUES (:id, :name, :cuisines, :style_tags, :neighborhood, :menu_text,"
        " :website, :phone, :coverage_tier, :lat, :lon, now())"
    )

    @pytest.mark.parametrize(
        ("term", "where_it_comes_from"),
        [
            ("placeholder", "name, weight A"),
            ("vietnamese", "cuisines array, weight B"),
            ("cosy", "style_tags array, weight B"),
            ("richmond", "neighborhood, weight C"),
            ("broth", "menu_text, weight D"),
        ],
    )
    async def test_every_weighted_field_reaches_the_index(  # type: ignore[no-untyped-def]
        self, engine, term: str, where_it_comes_from: str
    ) -> None:
        async with engine.begin() as conn:
            await conn.execute(self._INSERT, self._ROW)
            hit = await conn.scalar(
                sa.text(
                    "SELECT search_document @@ to_tsquery('english', :term)"
                    " FROM restaurants WHERE id = :id"
                ),
                {"term": term, "id": self._ROW["id"]},
            )
            await conn.rollback()
        assert hit is True, f"{term} ({where_it_comes_from}) did not reach search_document"

    async def test_a_name_match_outranks_a_menu_mention(self, engine) -> None:  # type: ignore[no-untyped-def]
        """What the setweight labels are actually for. Without them a restaurant whose menu
        happens to mention 'thai' would compete with one named Thai House."""
        async with engine.begin() as conn:
            await conn.execute(self._INSERT, self._ROW)
            name_rank, menu_rank = (
                await conn.execute(
                    sa.text(
                        "SELECT ts_rank('{0.1,0.2,0.4,1.0}', search_document,"
                        "               to_tsquery('english','placeholder')),"
                        "       ts_rank('{0.1,0.2,0.4,1.0}', search_document,"
                        "               to_tsquery('english','broth'))"
                        " FROM restaurants WHERE id = :id"
                    ),
                    {"id": self._ROW["id"]},
                )
            ).one()
            await conn.rollback()
        assert name_rank > menu_rank

    async def test_the_rollback_really_left_nothing(self, engine) -> None:  # type: ignore[no-untyped-def]
        """Guards the guard. If the transactions above leaked, synthesized rows would be
        sitting in a database the KB build also writes to."""
        leftover = await _scalar(
            engine, "SELECT count(*) FROM restaurants WHERE id LIKE 'test:rollback:%'"
        )
        assert leftover == 0


class TestSafetyConstraintsAreEnforcedByTheServer:
    """These are asserted as compiled DDL in the unit tests. Here the server rejects the
    write, which is the claim that actually matters."""

    async def test_a_blank_website_is_rejected(self, engine) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    TestGeneratedColumnActuallyComputes._INSERT,
                    {**TestGeneratedColumnActuallyComputes._ROW, "website": "   "},
                )

    async def test_an_out_of_range_price_band_is_rejected(self, engine) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO restaurants (id, name, cuisines, style_tags,"
                        " neighborhood, menu_text, website, phone, coverage_tier, lat, lon,"
                        " price_band, built_at)"
                        " VALUES (:id, :name, :cuisines, :style_tags, :neighborhood,"
                        " :menu_text, :website, :phone, :coverage_tier, :lat, :lon, 9, now())"
                    ),
                    TestGeneratedColumnActuallyComputes._ROW,
                )

    async def test_an_invalid_coverage_tier_is_rejected(self, engine) -> None:  # type: ignore[no-untyped-def]
        """coverage_tier drives the escalation rule; a typo'd value would silently disable
        gap detection for that row rather than failing."""
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    TestGeneratedColumnActuallyComputes._INSERT,
                    {**TestGeneratedColumnActuallyComputes._ROW, "coverage_tier": "medium"},
                )


class TestWhatOnlyRealDataExposed:
    """Three bugs that every unit test and the whole compiled-DDL suite passed over.

    Each one is here because it was found by running the real pipeline against a real server,
    and each would have reached the submission: two as crashes, one - the worst - as a
    confident false statistic.
    """

    async def test_osm_id_holds_a_real_modern_node_id(self, engine) -> None:  # type: ignore[no-untyped-def]
        """`sa.Integer` was wrong from the start. OSM node ids passed 2^31 years ago, and the
        first real ingest hit 4852810421. No test caught it because the committed 50-element
        sample from the coverage spike happened to contain only ids below the limit - it was
        small enough to be lucky.
        """
        row = {**TestGeneratedColumnActuallyComputes._ROW, "id": "test:rollback:bigint"}
        async with engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "INSERT INTO restaurants (id, name, cuisines, style_tags, neighborhood,"
                    " menu_text, website, phone, coverage_tier, lat, lon, osm_type, osm_id,"
                    " built_at)"
                    " VALUES (:id, :name, :cuisines, :style_tags, :neighborhood, :menu_text,"
                    " :website, :phone, :coverage_tier, :lat, :lon, 'node', 4852810421, now())"
                ),
                row,
            )
            stored = await conn.scalar(
                sa.text("SELECT osm_id FROM restaurants WHERE id = :id"), {"id": row["id"]}
            )
            await conn.rollback()
        assert stored == 4852810421

    async def test_absent_hours_are_sql_null_not_the_jsonb_scalar_null(self, engine) -> None:  # type: ignore[no-untyped-def]
        """The most dangerous of the three, because it did not crash.

        Without `none_as_null=True`, SQLAlchemy stores Python `None` in a JSONB column as the
        JSON value `null`, which is *not* SQL NULL. `hours IS NULL` is then FALSE for a row
        with no hours, and the first real build duly reported a **100% hours fill rate** while
        10 of 121 rows had no usable hours at all. That number was on its way into the
        submission as a data-coverage claim.
        """
        from dinewise.db.models import RestaurantRow

        row = {
            **TestGeneratedColumnActuallyComputes._ROW,
            "id": "test:rollback:jsonbnull",
            "built_at": dt.datetime.now(dt.UTC),
            "hours": None,
        }
        async with engine.begin() as conn:
            await conn.execute(sa.insert(RestaurantRow).values(row))
            is_sql_null, is_jsonb_null = (
                await conn.execute(
                    sa.text(
                        "SELECT hours IS NULL, hours = 'null'::jsonb"
                        " FROM restaurants WHERE id = :id"
                    ),
                    {"id": row["id"]},
                )
            ).one()
            await conn.rollback()

        assert is_sql_null is True, "absent hours must be SQL NULL"
        assert is_jsonb_null is not True, "and must not be the JSONB scalar null"

    async def test_an_embedding_round_trips_without_the_asyncpg_codec(self, engine) -> None:  # type: ignore[no-untyped-def]
        """`pgvector.asyncpg.register_vector` is deliberately NOT registered: its codec wants
        a Python list while `pgvector.sqlalchemy.Vector` binds the text form, and with both
        active every insert failed with "expected list or ndarray". This asserts the write and
        the read both work without it, so nobody adds it back to fix a problem it causes.
        """
        from dinewise.config import EMBEDDING_DIM
        from dinewise.db.models import RestaurantRow

        vector = [round(0.001 * i, 6) for i in range(EMBEDDING_DIM)]
        row = {
            **TestGeneratedColumnActuallyComputes._ROW,
            "id": "test:rollback:vector",
            "built_at": dt.datetime.now(dt.UTC),
            "embedding": vector,
        }
        async with engine.begin() as conn:
            await conn.execute(sa.insert(RestaurantRow).values(row))
            stored = await conn.scalar(
                sa.select(RestaurantRow.embedding).where(RestaurantRow.id == row["id"])
            )
            # Cosine distance to itself must be ~0, which also proves the value is stored as
            # a vector rather than as text that merely looks like one.
            #
            # Via pgvector's own `cosine_distance`, not hand-written SQL: a raw `:v` bind is
            # sent as VARCHAR and PostgreSQL answers "operator does not exist: vector <=>
            # character varying". That is the same text-versus-vector confusion this test is
            # about, so getting it wrong here would have been fitting but unhelpful.
            distance = await conn.scalar(
                sa.select(RestaurantRow.embedding.cosine_distance(vector)).where(
                    RestaurantRow.id == row["id"]
                )
            )
            await conn.rollback()

        assert stored is not None
        assert len(stored) == EMBEDDING_DIM
        assert distance == pytest.approx(0.0, abs=1e-6)
