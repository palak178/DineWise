"""Does what the code writes fit the columns the models declare?

Written after `runs.request_digest` was `VARCHAR(64)` while `hash_text` produces 71 characters
(`"sha256:"` + a 64-character hex digest). Every `POST /api/plan` failed with

    DataError: value too long for type character varying(64)

and the API could not accept a single request against a real database.

**Why 1,811 unit tests and an 18-case contract suite all passed.** Both run against a session
double, and a fake session accepts any string of any length. Only PostgreSQL enforces a width,
and only a real request reaches PostgreSQL. The contract suite asserts what the API *returns*;
nothing there can assert what the storage layer will tolerate.

So this file asserts the two sides against each other directly: it reads the declared widths
off the SQLAlchemy models and compares them against values produced by the real writers. It
needs no database, runs in milliseconds, and would have failed on the commit that introduced
the column.

The general lesson, recorded because it applies well beyond this one column: **a double that
accepts everything proves nothing about the thing it stands in for.** Wherever a test double
is laxer than production, the difference has to be asserted somewhere else.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import String

from dinewise.db.models import Base, RestaurantRow, RunRow, TraceEventRow
from dinewise.schemas import PlanRequest
from dinewise.trace.recorder import digest_value, hash_text


def _width(model: type[Any], column_name: str) -> int:
    """The declared maximum length of a `String` column, in characters."""
    column = model.__table__.columns[column_name]
    assert isinstance(column.type, String), f"{column_name} is not a String column"
    assert column.type.length is not None, f"{column_name} has no declared length"
    return int(column.type.length)


# ---------------------------------------------------------------------------
# The bug this file exists for
# ---------------------------------------------------------------------------


def test_a_request_digest_fits_its_column() -> None:
    """The regression. `request_digest` was 64; the digest is 71 characters.

    Asserted against a real `PlanRequest` digested by the real function rather than against a
    hard-coded 71, so a change to the hash format is caught here rather than in production.
    """
    request = PlanRequest.model_validate(
        {
            "neighborhoods": ["bayview"],
            "party_size": 8,
            "cuisines": [],
            "dietary_needs": [],
            "budget_min": 1,
            "budget_max": 3,
            "styles": ["casual"],
            "when": "2026-12-25T19:30:00-08:00",
            "max_picks": 3,
        }
    )
    digest = digest_value(request.model_dump(mode="json"))
    assert len(digest) <= _width(RunRow, "request_digest"), (
        f"request_digest is {len(digest)} characters but the column holds "
        f"{_width(RunRow, 'request_digest')}; every POST /api/plan would fail"
    )


def test_the_digest_length_does_not_depend_on_the_request() -> None:
    """A hash is fixed width, so one passing case is enough — provided that stays true.

    If `hash_text` ever grew a variable-length component, the test above would become a test
    about one particular request and would pass while a longer one failed.
    """
    short = digest_value({})
    long = digest_value({"x": "y" * 10_000})
    assert len(short) == len(long)
    assert len(hash_text("")) == len(hash_text("a" * 100_000))


def test_the_digest_carries_its_algorithm() -> None:
    """The prefix is the reason the column needed to be wider than a bare hex digest.

    Keeping it is a deliberate choice — a digest in a committed trace should still be legible
    in a year — so the cost (seven characters of column width) is recorded as intentional.
    """
    digest = hash_text("anything")
    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64


# ---------------------------------------------------------------------------
# The same check, for every other narrow column a writer feeds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "column", "sample"),
    [
        (RunRow, "run_id", "run_0123456789abcdef"),
        (RunRow, "trace_id", "trace_0123456789abcdef"),
        (RunRow, "status", "degraded"),
        (TraceEventRow, "trace_id", "trace_0123456789abcdef"),
        (TraceEventRow, "kind", "degradation"),
        (TraceEventRow, "node", "researcher"),
    ],
)
def test_known_writers_fit_their_columns(model: type[Any], column: str, sample: str) -> None:
    assert len(sample) <= _width(model, column)


def test_every_status_and_event_kind_fits() -> None:
    """The enum values, not a sample of them.

    `status` is 16 characters wide and `kind` is 24. Both are fed from closed enums, so the
    complete set can be checked rather than one member of it — and a new, longer member is
    caught at the moment it is added rather than the first time it is written.
    """
    from dinewise.schemas import RunStatus
    from dinewise.schemas.trace import EventKind

    for status in RunStatus:
        assert len(status.value) <= _width(RunRow, "status"), f"{status.value!r} is too long"
    for kind in EventKind:
        assert len(kind.value) <= _width(TraceEventRow, "kind"), f"{kind.value!r} is too long"


def test_node_names_fit_their_column() -> None:
    from dinewise.agents.state import NodeName

    for node in NodeName:
        assert len(node.value) <= _width(TraceEventRow, "node")


def test_neighborhood_slugs_fit_their_column() -> None:
    """Read from the configuration rather than hard-coded, so adding one is covered."""
    from dinewise.neighborhoods import load_neighborhood_config

    width = _width(RestaurantRow, "neighborhood")
    slugs = load_neighborhood_config().slugs
    assert slugs, "the neighborhood config is empty; this test would be vacuous"
    for slug in slugs:
        assert len(slug) <= width, f"neighborhood {slug!r} does not fit {width} characters"


# ---------------------------------------------------------------------------
# The structural guard
# ---------------------------------------------------------------------------


def test_no_string_column_is_narrower_than_a_digest_if_it_is_named_like_one() -> None:
    """Any column whose name says it holds a hash must be able to hold one.

    The specific bug was one column; the shape of it is "a column named for a digest, sized
    for something else". This catches the next one by name rather than waiting for a request
    to fail in production.
    """
    digest_length = len(hash_text(""))
    offenders: list[str] = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if not isinstance(column.type, String):
                continue
            if not any(token in column.name for token in ("digest", "hash")):
                continue
            if column.type.length is not None and column.type.length < digest_length:
                offenders.append(f"{table.name}.{column.name} is {column.type.length}")
    assert not offenders, (
        f"these columns are named for a digest but cannot hold one ({digest_length} chars): "
        + ", ".join(offenders)
    )


def test_the_models_and_the_migrations_agree_on_this_column() -> None:
    """The model says 80; a migration has to have said so too.

    A widened model with no migration behind it is the same outage in a different place: the
    code would be correct and the deployed database would not. Checked by reading the migration
    rather than by running it, because running it needs a server and this suite must not.
    """
    import pathlib

    text = pathlib.Path("migrations/versions/0004_request_digest_width.py").read_text(
        encoding="utf-8"
    )
    width = _width(RunRow, "request_digest")
    assert f"sa.String({width})" in text, (
        f"the model declares String({width}) but migration 0004 does not mention it"
    )
    assert "request_digest" in text


# ---------------------------------------------------------------------------
# Not-null columns: the same root cause, the other constraint
# ---------------------------------------------------------------------------


def _unsatisfied_not_nulls(row: Any) -> list[str]:
    """Columns the schema requires that this instance leaves for the database to reject.

    A column with a Python-side `default` or a `server_default` is fine — something will fill
    it. Anything else must be set by the writer, and a session double will happily accept the
    row either way.
    """
    missing: list[str] = []
    for column in type(row).__table__.columns:
        if column.nullable or column.primary_key:
            continue
        if column.default is not None or column.server_default is not None:
            continue
        if getattr(row, column.name, None) is None:
            missing.append(column.name)
    return missing


@pytest.mark.anyio
async def test_create_run_populates_every_column_the_schema_requires() -> None:
    """The second outage, and the general form of it.

    `started_at` is `NOT NULL`; `create_run` did not set it, so every `POST /api/plan` raised
    `NotNullViolationError` — and it only surfaced after the `request_digest` width was fixed,
    because the first failure masked the second. Two outages of the same kind behind one
    endpoint is the signature of a test double that enforces nothing, not of two unlucky slips.

    This asserts the row the writer builds against the constraints the schema declares, so the
    next missing column fails here rather than on the next real request.
    """
    from dinewise.api import runs as runs_module

    class _CollectingSession:
        """Accepts like the production session and remembers, so the row can be inspected."""

        def __init__(self) -> None:
            self.added: list[Any] = []
            self.commits = 0

        def add(self, row: Any) -> None:
            self.added.append(row)

        async def commit(self) -> None:
            self.commits += 1

    session = _CollectingSession()
    request = PlanRequest.model_validate(
        {
            "neighborhoods": ["mission"],
            "party_size": 2,
            "cuisines": [],
            "dietary_needs": [],
            "budget_min": 1,
            "budget_max": 2,
            "styles": ["casual"],
            "when": "2027-01-30T19:00:00-08:00",
            "max_picks": 3,
        }
    )
    row = await runs_module.create_run(request, session=session)  # type: ignore[arg-type]

    assert session.commits == 1, "the row must be committed before the task is scheduled"
    assert _unsatisfied_not_nulls(row) == [], (
        "create_run leaves a NOT NULL column unset; the insert will fail against PostgreSQL"
    )


def test_started_at_is_not_nullable_and_is_indexed() -> None:
    """Why the fix was to set the value rather than to relax the column.

    `started_at` is how runs are listed and how a stuck queue is noticed. Making it nullable
    would have made the index skip exactly the rows worth looking at, and would have turned a
    loud failure into a quiet one.
    """
    column = RunRow.__table__.columns["started_at"]
    assert not column.nullable
    indexed = {tuple(c.name for c in index.columns) for index in RunRow.__table__.indexes}
    assert ("started_at",) in indexed


def test_jsonb_columns_are_not_width_limited() -> None:
    """Why the other digests were never at risk: they travel inside `payload`.

    Recorded so the next reader does not go hunting for five more migrations. `prompt_hash`
    and `result_digest` are fields of the trace event payload, which is JSONB, and JSONB has
    no declared width.
    """
    payload = TraceEventRow.__table__.columns["payload"]
    assert not isinstance(payload.type, String)
    # And the writers really do put them there rather than in a column of their own.
    assert "prompt_hash" not in TraceEventRow.__table__.columns
    assert "result_digest" not in TraceEventRow.__table__.columns
    assert json.dumps({"prompt_hash": hash_text("x")})
