"""osm_id must be a bigint, not an int.

Revision ID: 0002_osm_id_bigint
Revises: 0001_initial
Create Date: 2026-12-16

OSM node ids passed 2^31 years ago. The first real ingest put 4852810421 into this column
and PostgreSQL refused it:

    invalid input for query argument $47: 4852810421 (value out of int32 range)

`sa.Integer` was wrong from the start and no test could have caught it: the committed
50-element sample from the coverage spike happened to contain only ids below 2^31, so every
unit test and the whole DDL suite passed against a column that could not hold the data the
pipeline was built to load. The sample was small enough to be lucky.

A separate revision rather than an edit to 0001, because 0001 has already been applied to
both the local database and Neon. Rewriting applied history would mean those two servers
disagree with the migration that claims to describe them, and the next person to run
`downgrade base && upgrade head` would get a different schema from the one in production.

`USING osm_id::bigint` is written out even though PostgreSQL widens int→bigint implicitly:
the cast makes the direction of the change explicit to a reviewer, and the downgrade
genuinely needs its own cast, which would silently truncate anything above 2^31. The
downgrade is therefore written to fail loudly instead.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0002_osm_id_bigint"
down_revision: str | None = "0001_initial"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.alter_column(
        "restaurants",
        "osm_id",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=True,
        postgresql_using="osm_id::bigint",
        comment=(
            "BigInteger, not Integer: real OSM node ids passed 2^31 years ago "
            "(4852810421 appears in this very dataset)."
        ),
    )


def downgrade() -> None:
    # Narrowing back is not safely reversible: any id above 2^31 would be silently corrupted
    # by a plain cast, and those are exactly the rows this revision exists for. Refuse rather
    # than quietly mangle the identifiers that link every row back to its source.
    op.execute(
        """
        DO $$
        DECLARE oversized bigint;
        BEGIN
            SELECT count(*) INTO oversized FROM restaurants WHERE osm_id > 2147483647;
            IF oversized > 0 THEN
                RAISE EXCEPTION
                    'cannot downgrade: % row(s) have an osm_id above 2^31 and would be '
                    'corrupted by narrowing to integer', oversized;
            END IF;
        END $$;
        """
    )
    op.alter_column(
        "restaurants",
        "osm_id",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=True,
        postgresql_using="osm_id::integer",
    )
