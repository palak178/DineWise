"""`make db-check` — report whether the configured database is actually usable.

Separate from `/api/health` so it can be run before the application exists, which is exactly
when a connection string is most likely to be wrong.

Checks pgvector's presence explicitly rather than inferring it from a successful `SELECT 1`:
a database that connects but lacks the extension fails only once semantic retrieval runs.
"""

from __future__ import annotations

import asyncio
import sys

from dinewise.config import get_settings
from dinewise.db.engine import check_connection, dispose_engine


async def _main() -> int:
    settings = get_settings()
    result = await check_connection(settings)
    await dispose_engine()

    print(f"target          : {result['target']}")
    print(f"url             : {result['url']}")
    print(f"reachable       : {result['reachable']}")
    print(f"server_version  : {result['server_version']}")
    print(f"pgvector        : {result['pgvector']}")
    print(f"pgbouncer mode  : {settings.uses_pgbouncer}")
    if result["error"]:
        print(f"error           : {result['error']}")

    if not result["reachable"]:
        print(
            "\nNot reachable. For local development: `make db-up`. "
            "For Neon: check DATABASE_URL in .env.",
            file=sys.stderr,
        )
        return 1
    if not result["pgvector"]:
        print(
            "\nConnected, but pgvector is missing. Run `make db-migrate` — the initial "
            "migration issues CREATE EXTENSION vector.",
            file=sys.stderr,
        )
        return 2
    print("\nOK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
