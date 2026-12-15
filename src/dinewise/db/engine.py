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

from sqlalchemy import text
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


def _register_pgvector(_engine: AsyncEngine) -> None:
    """Deliberately a no-op. See below — removing this call would be the bug.

    This used to call `pgvector.asyncpg.register_vector` on every pooled connection, which
    looks obviously right and is actively wrong for this stack. `register_vector` installs an
    asyncpg codec that expects a Python `list`, while `pgvector.sqlalchemy.Vector`'s
    `bind_processor` unconditionally converts the list to pgvector's text form `'[1,2,3]'`.
    With both active, every insert failed with:

        invalid input for query argument $20: '[-0.0332...' (expected list or ndarray)

    and the error named neither pgvector nor the column, which is what made it slow to place.

    `register_vector` is for code that talks to asyncpg directly. Everything here goes through
    SQLAlchemy, so the `Vector` type already handles both directions and asyncpg sends the
    text form, which PostgreSQL accepts for a `vector` parameter. The function is kept as a
    no-op with this explanation rather than deleted, because "teach the driver about the
    vector type" is the first thing anyone will try to add back.

    `tests/contract/test_migrations.py` round-trips a real embedding to prove reads and
    writes both work without it.
    """
    return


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
