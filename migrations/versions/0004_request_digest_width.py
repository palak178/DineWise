"""Widen runs.request_digest: the column could not hold the digest the code writes.

Revision ID: 0004_request_digest_width
Revises: 0003_dietary_supported
Create Date: 2026-12-16

`trace.recorder.hash_text` returns `"sha256:" + sha256().hexdigest()`, prefixing the algorithm
so a digest in a committed trace is legible years later. That is **71** characters. The column
was `VARCHAR(64)` — the length of the hex digest alone, without the prefix.

So every `POST /api/plan` failed:

    sqlalchemy.exc.DataError: value too long for type character varying(64)
    [SQL: INSERT INTO runs (run_id, trace_id, status, request, request_digest, ...)]

The insert happens before the background task is scheduled, deliberately — a run row must
exist before anything can poll for it — so the failure took down the whole endpoint rather
than one field. **The API could not accept a single request against a real database.**

### Why this survived 1,811 unit tests and an 18-case contract suite

Both run against a session double. A fake session accepts any string of any length, so the
only thing that could have caught this is PostgreSQL, and the only thing that reaches
PostgreSQL is a real request. The contract tests assert the *shape* of the API; they cannot
assert what the storage layer will tolerate.

`tests/unit/test_db_column_widths.py` now closes the general case without needing a database:
it asserts that what the writers produce fits the widths the models declare. That test would
have failed on the first commit of this column.

### Why 80 rather than 71

A tight 71 would need another migration the day the algorithm name changes, and the index on
this column does not care. 80 is slack, not uncertainty.

### Downgrade

Narrowing back to 64 would truncate or reject every row written since this revision, so the
downgrade is written but will fail loudly on a populated table rather than silently losing
data. That is the correct behaviour: there is no safe narrowing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_request_digest_width"
down_revision = "0003_dietary_supported"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "runs",
        "request_digest",
        existing_type=sa.String(64),
        type_=sa.String(80),
        existing_nullable=False,
        existing_comment="Hash of the request, so an eval re-run can be matched to a prior run.",
    )


def downgrade() -> None:
    # Destructive by nature: every digest written since the upgrade is 71 characters and will
    # not fit. PostgreSQL raises rather than truncating, which is what we want.
    op.alter_column(
        "runs",
        "request_digest",
        existing_type=sa.String(80),
        type_=sa.String(64),
        existing_nullable=False,
        existing_comment="Hash of the request, so an eval re-run can be matched to a prior run.",
    )
