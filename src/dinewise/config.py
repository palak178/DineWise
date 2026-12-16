"""Runtime configuration.

One settings object, populated from the environment, so that local Docker PostgreSQL and
Neon differ by a URL and nothing else. No module reads `os.environ` directly.

The Neon-specific handling below is not incidental — it is the kind of thing that works on a
laptop and fails in production, so it is encoded rather than left to a README note.
"""

from __future__ import annotations

import functools
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384
"""Fixed by the model. The `vector(384)` column and the Alembic migration must agree with
this constant, and `tests/unit/test_config.py` asserts they do — a mismatch here surfaces as
a confusing runtime error deep inside pgvector."""

EMBEDDING_CACHE_DIR = ".models/fastembed"
"""Where the ~130MB of ONNX weights live, pinned rather than left to FastEmbed's default.

FastEmbed defaults to a directory under the system temp dir, which on macOS is per-session.
The consequence showed up on the second KB rebuild: the weights downloaded during the first
build had evaporated with the temp dir, so the rebuild tried to re-download them and failed
when the network was unavailable. A build whose reproducibility depends on a temp directory
surviving is not reproducible, and on a deployment target it is a cold-start download on
every boot. Gitignored — it is a cache, not an artifact."""


class Environment(StrEnum):
    LOCAL = "local"
    CI = "ci"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    environment: Environment = Environment.LOCAL
    version: str = "0.1.0"

    # ---- Database ---------------------------------------------------------------
    database_url: str = Field(
        default="postgresql+asyncpg://dinewise:dinewise@localhost:5433/dinewise",
        description="Local default points at the Docker Compose service. Production is a "
        "Neon connection string. Same engine either way.",
    )
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_pool_timeout_s: int = Field(default=10, ge=1)
    db_pool_recycle_s: int = Field(
        default=1500,
        description="Recycle below Neon's idle timeout so the pool never hands out a "
        "connection the server has already dropped.",
    )
    db_echo: bool = False

    # ---- Models -------------------------------------------------------------------
    model_config_path: str = "config/models.yaml"
    llm_request_timeout_s: int = Field(default=60, ge=5)

    # Provider keys. LiteLLM reads most of these from the environment itself; they are
    # declared here only so `/api/health` can report whether *any* provider is configured
    # without a module having to guess at variable names.
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    azure_api_key: str | None = None

    #: Bedrock authenticates with a bearer token rather than an API key, and LiteLLM reads it
    #: from `AWS_BEARER_TOKEN_BEDROCK` itself. Declared for the same reason as the others -
    #: so health and profile selection can see it - plus one of its own: the token is a
    #: *temporary* STS credential with an expiry baked into it, so a run that worked an hour
    #: ago can fail on auth alone, and a reader of `/api/health` deserves to know the
    #: difference between "no Bedrock configured" and "Bedrock configured but stale".
    aws_bearer_token_bedrock: str | None = None
    aws_region_name: str = "us-east-1"

    # ---- Web search -----------------------------------------------------------------
    tavily_api_key: str | None = None
    web_search_max_calls: int = Field(default=6, ge=1, le=20)
    web_fetch_max_calls: int = Field(default=8, ge=1, le=30)
    web_timeout_s: int = Field(default=20, ge=5)

    # ---- Google Places: live verification only, never persisted ------------------------
    google_places_api_key: str | None = None

    # ---- Ingest ------------------------------------------------------------------------
    crawl_user_agent: str = (
        "DineWise/0.1 (restaurant KB for a technical assessment; respects robots.txt)"
    )
    crawl_delay_s: float = Field(default=1.5, ge=0.0)
    crawl_timeout_s: int = Field(default=20, ge=5)
    crawl_max_bytes: int = Field(default=2_000_000, ge=10_000)

    # ---- Eval ---------------------------------------------------------------------------
    cassette_dir: str = "evals/cassettes"
    cassette_mode: str = Field(
        default="replay",
        description="'replay' (deterministic, default), 'record', or 'live'.",
    )

    LIBPQ_ONLY_PARAMS: ClassVar[frozenset[str]] = frozenset(
        {
            "sslmode",
            "channel_binding",
            "sslrootcert",
            "sslcert",
            "sslkey",
            "target_session_attrs",
            "connect_timeout",
            "application_name",
            "options",
            "gssencmode",
        }
    )
    """Query parameters libpq understands and asyncpg does not.

    Neon hands out `?sslmode=require&channel_binding=require` and asyncpg raises
    `connect() got an unexpected keyword argument 'sslmode'` on it - a confusing failure,
    because the URL is perfectly valid and works in psql. TLS is configured through
    `engine_kwargs()` instead, which is where asyncpg actually wants it.
    """

    @field_validator("database_url")
    @classmethod
    def _normalise_driver(cls, v: str) -> str:
        """Accept the URL forms Neon and Railway hand out, and force the async driver.

        Neon's console shows `postgresql://...`; Railway and some tools emit `postgres://`.
        Both work with psycopg but silently select the *sync* driver under SQLAlchemy, which
        then fails at the first `await`. Normalising here is cheaper than diagnosing that.

        libpq-only query parameters are also stripped - see `LIBPQ_ONLY_PARAMS`. Dropping
        `sslmode=require` does NOT weaken the connection: `engine_kwargs()` passes
        `ssl="require"` to asyncpg for any Neon host, which is the same guarantee expressed
        in the way this driver accepts. A test asserts that pairing so the two cannot drift.
        """
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://") :]
        if v.startswith("postgresql://"):
            v = "postgresql+asyncpg://" + v[len("postgresql://") :]
        if not v.startswith("postgresql+asyncpg://"):
            raise ValueError(
                f"database_url must be a PostgreSQL URL, got {v.split('://')[0]!r}://..."
            )

        base, sep, query = v.partition("?")
        if not sep:
            return v
        kept = [
            pair
            for pair in query.split("&")
            if pair and pair.split("=", 1)[0].lower() not in cls.LIBPQ_ONLY_PARAMS
        ]
        return f"{base}?{'&'.join(kept)}" if kept else base

    @field_validator("cassette_mode")
    @classmethod
    def _valid_cassette_mode(cls, v: str) -> str:
        allowed = {"replay", "record", "live"}
        if v not in allowed:
            raise ValueError(f"cassette_mode must be one of {sorted(allowed)}, got {v!r}")
        return v

    # ---- Derived ---------------------------------------------------------------------

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_neon(self) -> bool:
        return "neon.tech" in self.database_url

    @computed_field  # type: ignore[prop-decorator]
    @property
    def uses_pgbouncer(self) -> bool:
        """Neon's pooled endpoint runs PgBouncer in transaction mode.

        Detected from the host rather than configured, because getting it wrong produces
        `prepared statement "__asyncpg_stmt_1__" already exists` under load — intermittently,
        and only once there is concurrency.
        """
        return "-pooler" in self.database_url or "pgbouncer=true" in self.database_url

    @computed_field  # type: ignore[prop-decorator]
    @property
    def llm_configured(self) -> bool:
        return any(
            (
                self.anthropic_api_key,
                self.openai_api_key,
                self.gemini_api_key,
                self.groq_api_key,
                self.azure_api_key,
                self.aws_bearer_token_bedrock,
            )
        )

    @property
    def configured_providers(self) -> tuple[str, ...]:
        """Which providers have a key, in the order profiles should be preferred.

        Used to pick a default `active_profile` when the configured one has no key, so a
        checkout with a Groq key but an Anthropic profile degrades to something that works
        instead of failing at the first call with a confusing auth error.
        """
        present = {
            # First: on this account it is the only profile with three genuinely distinct
            # tiers, which is what the verifier-above-writer design actually requires.
            "bedrock": self.aws_bearer_token_bedrock,
            "anthropic": self.anthropic_api_key,
            "openai": self.openai_api_key,
            "gemini": self.gemini_api_key,
            "groq": self.groq_api_key,
        }
        return tuple(name for name, key in present.items() if key)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def web_search_configured(self) -> bool:
        """Tavily is preferred; the DuckDuckGo fallback needs no key, so web search is never
        wholly unavailable — only degraded, which the trace records."""
        return self.tavily_api_key is not None

    def engine_kwargs(self) -> dict[str, Any]:
        """Connection arguments, differing by target.

        Two Neon-specific adjustments:

        1. **Prepared statements off behind PgBouncer.** asyncpg prepares statements by
           default; PgBouncer in transaction mode may route the execute to a different
           server connection than the prepare, so the statement is not there. Disabling the
           cache costs a little planning time and removes a whole class of flake.
        2. **SSL required.** Neon refuses plaintext. Local Docker has no TLS, so this is
           conditional rather than global.
        """
        connect_args: dict[str, Any] = {
            "timeout": self.db_pool_timeout_s,
            "server_settings": {"application_name": f"dinewise-{self.environment}"},
        }
        if self.is_neon:
            connect_args["ssl"] = "require"
        if self.uses_pgbouncer:
            connect_args["statement_cache_size"] = 0
            connect_args["prepared_statement_cache_size"] = 0

        return {
            "echo": self.db_echo,
            "pool_size": self.db_pool_size,
            "max_overflow": self.db_max_overflow,
            "pool_timeout": self.db_pool_timeout_s,
            "pool_recycle": self.db_pool_recycle_s,
            "pool_pre_ping": True,  # Neon scales to zero; a stale connection must not 500
            "connect_args": connect_args,
        }

    def masked_database_url(self) -> str:
        """URL with the password removed, safe for logs and `/api/health`.

        Connection strings end up in log lines and error messages by accident; masking at the
        single place they are rendered is more reliable than remembering not to print them.
        """
        url = self.database_url
        if "@" not in url:
            return url
        scheme, rest = url.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
