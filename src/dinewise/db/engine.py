"""Async engine and session management.

Targets local Docker PostgreSQL and Neon with the same code path; see
`Settings.engine_kwargs` for the two places they genuinely differ (TLS, and prepared
statements behind PgBouncer).

The pgvector type registration below is the non-obvious part. pgvector's SQLAlchemy type
handles bind parameters fine, but asyncpg returns a `vector` column as an opaque string
unless its codec is registered on the connection. Registering it in a `connect` event — once
per pooled connection, not per query — is what makes `Vector` columns come back as lists.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from dinewise.config import Settings, get_settings

log = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def _register_pgvector(engine: AsyncEngine) -> None:
    """Teach asyncpg the `vector` type on every pooled connection."""

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        async def _setup(conn: Any) -> None:
            from pgvector.asyncpg import register_vector

            await register_vector(conn)

        try:
            dbapi_connection.run_async(_setup)
        except Exception as exc:
            # Happens when the extension is not installed yet (a fresh database, before
            # migrations). Degrade loudly rather than failing connection setup, so that
            # `alembic upgrade head` — which is what creates the extension — can still run.
            log.warning(
                "pgvector codec not registered (%s). Vector columns will read back as "
                "strings until `CREATE EXTENSION vector` has run.",
                exc,
            )


def create_engine(settings: Settings | None = None) -> AsyncEngine:
    settings = settings or get_settings()
    engine = create_async_engine(settings.database_url, **settings.engine_kwargs())
    _register_pgvector(engine)
    log.info(
        "database engine created target=%s pgbouncer=%s url=%s",
        "neon" if settings.is_neon else "local",
        settings.uses_pgbouncer,
        settings.masked_database_url(),
    )
    return engine


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_engine()
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            get_engine(),
            expire_on_commit=False,  # responses are serialised after commit
            autoflush=False,
        )
    return _sessionmaker


@contextlib.asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Transactional scope. Commits on success, rolls back on any exception."""
    async with get_sessionmaker()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency. Read-only by convention; writers use `session_scope`."""
    async with get_sessionmaker()() as session:
        yield session


async def dispose_engine() -> None:
    """Close the pool on shutdown so Neon does not hold idle server connections."""
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _sessionmaker = None


async def check_connection(settings: Settings | None = None) -> dict[str, Any]:
    """Probe used by `/api/health` and by `make db-check`.

    Reports pgvector's presence explicitly: a database that answers `SELECT 1` but lacks the
    extension will fail only once semantic retrieval runs, which is far too late to notice.
    """
    settings = settings or get_settings()
    result: dict[str, Any] = {
        "reachable": False,
        "pgvector": False,
        "server_version": None,
        "target": "neon" if settings.is_neon else "local",
        "url": settings.masked_database_url(),
        "error": None,
    }
    try:
        async with get_engine().connect() as conn:
            result["reachable"] = True
            result["server_version"] = (await conn.scalar(text("SHOW server_version"))) or None
            result["pgvector"] = bool(
                await conn.scalar(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
            )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result
