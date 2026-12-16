"""A refusal is evidence too: restaurant_dietary.supported.

Revision ID: 0003_dietary_supported
Revises: 0002_osm_id_bigint
Create Date: 2026-12-16

`kb.extract.find_contradictions` finds sentences where a restaurant says, in writing, that it
does *not* accommodate a diet - "we do not offer gluten-free bread". `merge_pages` carried
them. `safety.dietary.resolve_need` already knew how to turn one into
`ConstraintStatus.FAILS`, and `resolve_all` already took a `contradicted_kinds` argument.

The chain was broken in exactly one place: `kb.enrich.apply_enrichment` wrote only
`extracted.dietary` and dropped `extracted.contradictions` on the floor. So `FAILS` was
reachable in the safety layer and unreachable in the product, and a restaurant that had
published a refusal was stored, retrieved and rendered identically to one nobody had asked.
Both came back as "call to confirm" - which sends a diner to the phone to be told something
the website already said.

It surfaced while wiring the deterministic grader: the `contradicts_dietary_need` exclusion
rule had no column to read, so it could never fire, and the two eval cases that declare it
(A-05, G-06) would have passed while checking nothing.

### Why a boolean beside `level` rather than a fourth level

The evidence ladder is `verified` / `likely` / `unknown` and the order is load-bearing -
`merge_pages` takes `min(level, ...)` per axis, and `resolve_need` branches on it. A
`contradicted` member would have to sort somewhere in that order, and there is no correct
place: a refusal is not weaker evidence than "likely", nor stronger than "verified". It is a
*verified statement with a negative value*. So `level` keeps saying how well evidenced the
statement is and `supported` says what it states. The two are orthogonal and now modelled that
way.

### Why `server_default` and `nullable=False`

Every existing row was written by a pipeline that only ever stored positive support, so `true`
is the correct value for all of them and backfilling is not a guess. The server default means
the column can be added to a populated table in one statement, and - more importantly - that a
seed file or a raw INSERT that predates this revision keeps working and keeps meaning what it
meant. A nullable column would have introduced a third state, "nobody said", which is already
expressed by the absence of a row.

`ck_dietary_verified_has_evidence` is deliberately left alone: a refusal is stored as
`level='verified'` and does carry a quoted snippet, so it satisfies the existing constraint
without modification. That is a consequence of modelling it as a verified negative rather than
a new level, and it is the main practical argument for having done so.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0003_dietary_supported"
down_revision: str | None = "0002_osm_id_bigint"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "restaurant_dietary",
        sa.Column(
            "supported",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment=(
                "False marks a first-party refusal - 'we do not offer gluten-free bread' - "
                "which resolves the need to FAILS rather than to CALL_TO_CONFIRM. Separate "
                "from `level` because a refusal is a verified statement with a negative "
                "value, not a fourth rung of the evidence ladder."
            ),
        ),
    )


def downgrade() -> None:
    """Drops the column, and with it every stored refusal.

    Destructive in a way worth naming: after a downgrade, a restaurant that said no in writing
    reverts to being indistinguishable from one that was never asked, and the product goes back
    to sending those diners to the phone. The data is recoverable only by re-crawling.
    """
    op.drop_column("restaurant_dietary", "supported")
