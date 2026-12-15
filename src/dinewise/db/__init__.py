"""Persistence layer: PostgreSQL + pgvector.

Local development runs the `pgvector/pgvector:pg16` container from `docker-compose.yml`;
production runs Neon. They differ by connection string and by two details handled in
`dinewise.config.Settings.engine_kwargs` (TLS, and prepared statements behind PgBouncer).

The ORM models here are *not* the domain models. `dinewise.schemas` owns the domain and the
wire contract; this package owns storage; `dinewise.db.mappers` converts between them.
"""

from dinewise.db.engine import (
    check_connection,
    dispose_engine,
    get_engine,
    get_session,
    get_sessionmaker,
    session_scope,
)
from dinewise.db.models import (
    Base,
    DietaryRow,
    KBSnapshotRow,
    RestaurantRow,
    RunRow,
    TraceEventRow,
)

__all__ = [
    "Base",
    "DietaryRow",
    "KBSnapshotRow",
    "RestaurantRow",
    "RunRow",
    "TraceEventRow",
    "check_connection",
    "dispose_engine",
    "get_engine",
    "get_session",
    "get_sessionmaker",
    "session_scope",
]
