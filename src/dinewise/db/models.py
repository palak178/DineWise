"""SQLAlchemy persistence models.

Deliberately **separate from** the Pydantic models in `dinewise.schemas`. Pydantic owns the
domain and the wire contract; SQLAlchemy owns storage. Mapping between them lives in
`dinewise.db.mappers`. Collapsing the two is tempting and costs you the ability to change
either independently — and here the storage shape genuinely differs from the domain shape,
because querying needs flat columns while provenance needs nesting.

Three design decisions worth defending:

1. **Hybrid columns + JSONB.** Anything we filter, sort or join on is a real typed column
   (`neighborhood`, `price_band`, `lat/lon`). Full provenance lives in a JSONB `provenance`
   blob, round-tripped through Pydantic on the way in and out. Flattening provenance into
   ~40 scalar columns would be unreadable; putting everything in JSONB would make the hard
   constraints unindexable.

2. **Dietary support is its own table, not JSONB.** Dietary matching is a *hard constraint*
   with an evidence level attached, so it must be an indexed SQL join rather than a JSON
   scan. `(kind, level)` is indexed because the query we run constantly is "which
   restaurants have VERIFIED support for GLUTEN_FREE".

3. **`search_document` is a generated column.** Postgres maintains the tsvector itself, so
   the FTS index can never drift out of sync with the row — a class of bug that application
   -maintained search columns reliably produce. Field weighting (name > cuisine > menu) is
   baked in via `setweight`, so `ts_rank_cd` ranks sensibly without query-time gymnastics.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, ClassVar

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from dinewise.config import EMBEDDING_DIM

# Weighted FTS document. Immutable expressions only — PostgreSQL requires that for a STORED
# generated column, which is why the two-argument `to_tsvector('english', ...)` form is used
# rather than the one-argument form that depends on a session GUC.
#
# `dinewise_array_to_string` is ours, created in migration 0001. The built-in
# `array_to_string` is STABLE, not IMMUTABLE, so PostgreSQL rejects the whole generated
# column with "generation expression is not immutable". Narrowing the signature to `text[]`
# makes IMMUTABLE true rather than merely asserted; the reasoning is in the migration.
#
# Worth noting how this got missed: the comment above was already here and the
# `to_tsvector` half was correct, so the rule was understood and then not applied to the
# second function in the same line. 31 tests compiled this DDL against the PostgreSQL
# dialect and all passed, because volatility is checked by the server at DDL execution
# time, not by the compiler. Nothing short of a real server was ever going to catch it.
_SEARCH_DOCUMENT_SQL = """
    setweight(to_tsvector('english', coalesce(name, '')), 'A') ||
    setweight(to_tsvector('english',
        coalesce(dinewise_array_to_string(cuisines, ' '), '')), 'B') ||
    setweight(to_tsvector('english',
        coalesce(dinewise_array_to_string(style_tags, ' '), '')), 'B') ||
    setweight(to_tsvector('english', coalesce(neighborhood, '')), 'C') ||
    setweight(to_tsvector('english', coalesce(menu_text, '')), 'D')
"""


class Base(DeclarativeBase):
    # Mapped[dict[str, Any]] -> JSONB, and every datetime -> timestamptz. The latter is the
    # important one: a naive timestamp column would silently drop timezone information that
    # the opening-hours logic depends on.
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        dict[str, Any]: JSONB,
        dt.datetime: DateTime(timezone=True),
    }


class RestaurantRow(Base):
    """One restaurant in the knowledge base."""

    __tablename__ = "restaurants"

    # ---- Identity -------------------------------------------------------------
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    address: Mapped[str | None] = mapped_column(String(400))
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    neighborhood: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    coverage_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="deep")

    # ---- Mandatory verifiable contact ------------------------------------------
    # Plain NOT NULL columns mirroring the Pydantic requirement. The database refuses a row
    # without them, so the brief's "include website and contact number at a minimum" holds
    # even if ingest code is wrong.
    website: Mapped[str] = mapped_column(String(500), nullable=False)
    phone: Mapped[str] = mapped_column(String(50), nullable=False)

    # ---- Filterable attributes ----------------------------------------------------
    price_band: Mapped[int | None] = mapped_column(Integer, index=True)
    rating: Mapped[float | None] = mapped_column(Float)
    accepts_large_parties: Mapped[bool | None] = mapped_column()
    max_party_size: Mapped[int | None] = mapped_column(Integer)
    reservation_url: Mapped[str | None] = mapped_column(String(500))

    cuisines: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    style_tags: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)

    # ---- Hours ----------------------------------------------------------------------
    # JSONB rather than a child table: hours are always read as a whole record and never
    # joined on. The "is it open at T" predicate is evaluated in Python (`dinewise.kb.hours`)
    # so the deterministic graders can recompute it independently of any SQL.
    # `none_as_null=True` is load-bearing, not tidiness. Without it SQLAlchemy stores Python
    # `None` as the JSONB scalar `null` rather than SQL NULL, so `hours IS NULL` is FALSE for
    # a row with no hours. The first real build reported a 100% hours fill rate with 10 of 121
    # rows carrying no usable hours at all - a false statistic that was on its way into the
    # submission as a coverage claim. `tests/contract/` asserts the distinction on a real
    # server, because no amount of compiled DDL can show it.
    hours: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    hours_fetched_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, comment="Drives the 7-day hours TTL."
    )

    # ---- Menu -------------------------------------------------------------------------
    menu_text: Mapped[str | None] = mapped_column(Text)

    # ---- Provenance ----------------------------------------------------------------
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        comment="Field name -> serialised Provenanced[...] (source, url, fetched_at, "
        "confidence, snippet). Round-tripped through Pydantic; never read ad hoc.",
    )

    # ---- Retrieval ---------------------------------------------------------------------
    search_document: Mapped[str] = mapped_column(
        TSVECTOR, Computed(_SEARCH_DOCUMENT_SQL, persisted=True)
    )
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM),
        comment=f"bge-small-en-v1.5, {EMBEDDING_DIM}d, generated locally by FastEmbed.",
    )
    embedding_source: Mapped[str | None] = mapped_column(
        Text,
        comment="The composed profile text that was embedded, kept so an embedding "
        "can be regenerated or explained without re-deriving the composition.",
    )

    # ---- Build metadata -------------------------------------------------------------
    osm_type: Mapped[str | None] = mapped_column(String(16))
    osm_id: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="BigInteger, not Integer: real OSM node ids passed 2^31 years ago "
        "(4852810421 appears in this very dataset).",
    )
    built_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    dietary: Mapped[list[DietaryRow]] = relationship(
        back_populates="restaurant", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        CheckConstraint("lat BETWEEN -90 AND 90", name="ck_restaurants_lat"),
        CheckConstraint("lon BETWEEN -180 AND 180", name="ck_restaurants_lon"),
        CheckConstraint("price_band IS NULL OR price_band BETWEEN 1 AND 4", name="ck_price_band"),
        CheckConstraint("length(btrim(website)) > 0", name="ck_website_nonblank"),
        CheckConstraint("length(btrim(phone)) > 0", name="ck_phone_nonblank"),
        CheckConstraint("coverage_tier IN ('deep', 'thin')", name="ck_restaurants_coverage_tier"),
        # GIN over the generated tsvector: the keyword half of hybrid retrieval.
        Index("ix_restaurants_search", "search_document", postgresql_using="gin"),
        # GIN over arrays: cuisine/style membership without a join table.
        Index("ix_restaurants_cuisines", "cuisines", postgresql_using="gin"),
        Index("ix_restaurants_style_tags", "style_tags", postgresql_using="gin"),
        # HNSW over embeddings, cosine distance. Chosen over IVFFlat because HNSW needs no
        # training step and gives better recall at low latency for datasets this size; the
        # build cost is irrelevant at ~150 rows.
        Index(
            "ix_restaurants_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        # The stage-1 hard filter nearly always constrains neighborhood and price together.
        Index("ix_restaurants_neighborhood_price", "neighborhood", "price_band"),
    )

    def __repr__(self) -> str:
        return f"<RestaurantRow {self.id} {self.name!r} {self.neighborhood}>"


class DietaryRow(Base):
    """A restaurant's evidenced support for one dietary axis.

    Its own table because this participates in hard-constraint filtering: "has VERIFIED
    support for GLUTEN_FREE" must be an indexed join, not a JSONB scan.
    """

    __tablename__ = "restaurant_dietary"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    restaurant_id: Mapped[str] = mapped_column(
        ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    supported: Mapped[bool] = mapped_column(
        nullable=False,
        default=True,
        server_default=sa_text("true"),
        comment="False marks a first-party refusal - 'we do not offer gluten-free bread' - "
        "which resolves the need to FAILS rather than to CALL_TO_CONFIRM. Separate from "
        "`level` because a refusal is a verified statement with a negative value, not a "
        "fourth rung of the evidence ladder. `server_default` so the column can be added to "
        "a populated table without rewriting every existing row's meaning.",
    )
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        comment="Serialised Provenanced[str] records. A `verified` row must have at least "
        "one entry carrying both a snippet and a URL; enforced in Pydantic and by "
        "ck_dietary_verified_has_evidence below.",
    )

    restaurant: Mapped[RestaurantRow] = relationship(back_populates="dietary")

    __table_args__ = (
        UniqueConstraint("restaurant_id", "kind", name="uq_dietary_restaurant_kind"),
        CheckConstraint("level IN ('verified', 'likely', 'unknown')", name="ck_dietary_level"),
        # The safety invariant, restated at the storage layer. Pydantic already refuses to
        # construct a verified support without evidence; this makes it impossible to write
        # one via raw SQL, a migration, or a seed file either.
        CheckConstraint(
            "level <> 'verified' OR jsonb_array_length(evidence) > 0",
            name="ck_dietary_verified_has_evidence",
        ),
        Index("ix_dietary_kind_level", "kind", "level"),
    )

    def __repr__(self) -> str:
        return f"<DietaryRow {self.restaurant_id} {self.kind}={self.level}>"


class RunRow(Base):
    """One planning run.

    This table is what replaced the in-memory run registry when the store moved to
    PostgreSQL, and it is a genuine improvement rather than a port: Railway can run more than
    one replica, and an in-process dict means `GET /api/plan/{run_id}` returns 404 whenever
    the poll lands on a different replica than the POST. A row makes the API stateless.

    It also means a run and its trace outlive the process, so error analysis can be done on
    runs that have long since finished.
    """

    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    request_digest: Mapped[str] = mapped_column(
        # 71 characters: `hash_text` prefixes the algorithm, so this is "sha256:" + 64 hex
        # digits. It was 64, which is the length of the hex digest alone - so every single
        # POST /api/plan failed with `value too long for type character varying(64)` and the
        # API could not accept a run at all. The contract suite never saw it because it runs
        # against a session double, which enforces no column width. 80 leaves room for a
        # longer algorithm name without a second migration.
        String(80),
        nullable=False,
        index=True,
        comment="Hash of the request, so an eval re-run can be matched to a prior run.",
    )
    # Same `none_as_null` reasoning as `restaurants.hours`: "this run produced no response"
    # and "this run produced the JSON value null" must stay distinguishable, or a failed run
    # looks like a successful one that answered nothing.
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    error: Mapped[str | None] = mapped_column(Text)
    kb_snapshot_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    events: Mapped[list[TraceEventRow]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="TraceEventRow.seq"
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'complete', 'failed', 'degraded')",
            name="ck_runs_status",
        ),
        Index("ix_runs_started_at", "started_at"),
    )

    def __repr__(self) -> str:
        return f"<RunRow {self.run_id} {self.status}>"


class TraceEventRow(Base):
    """One trace event.

    Stored as rows rather than as a JSONL file so the polling endpoint can serve
    `WHERE seq > :since ORDER BY seq` directly, and so traces survive a redeploy. The payload
    is the serialised `dinewise.schemas.trace` discriminated union — **our** schema, not a
    framework's, because the graders depend on its shape.

    `(trace_id, seq)` is unique: the UI polls on `seq` and a duplicate would make the trace
    pane either skip or repeat a step.
    """

    __tablename__ = "trace_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.run_id", ondelete="CASCADE"), nullable=False
    )
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    node: Mapped[str | None] = mapped_column(String(32))
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    run: Mapped[RunRow] = relationship(back_populates="events")

    __table_args__ = (
        UniqueConstraint("trace_id", "seq", name="uq_trace_events_trace_seq"),
        Index("ix_trace_events_run_seq", "run_id", "seq"),
    )

    def __repr__(self) -> str:
        return f"<TraceEventRow {self.trace_id}#{self.seq} {self.kind}>"


class KBSnapshotRow(Base):
    """Metadata for one knowledge-base build.

    Exists so `/api/kb/stats` and `/api/health` can report what is actually loaded rather
    than what a README claims, and so eval runs can record which snapshot they were measured
    against — a result without its data version is not reproducible.
    """

    __tablename__ = "kb_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snapshot_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    restaurant_count: Mapped[int] = mapped_column(Integer, nullable=False)
    by_neighborhood: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    coverage_tier: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    field_fill_rates: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    dietary_verified_counts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    source_notes: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(default=True, index=True)

    __table_args__ = (Index("ix_kb_snapshots_at", "snapshot_at"),)

    def __repr__(self) -> str:
        return f"<KBSnapshotRow {self.snapshot_at.isoformat()} n={self.restaurant_count}>"
