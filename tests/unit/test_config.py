"""Configuration tests.

These pin the behaviours that differ between a laptop and production — the category of bug
that passes every local test and then fails on Neon under concurrency.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from dinewise.config import Environment, Settings

NEON_POOLED = "postgresql://u:p@ep-cool-bird-12345678-pooler.us-east-2.aws.neon.tech/dinewise"
NEON_DIRECT = "postgresql://u:p@ep-cool-bird-12345678.us-east-2.aws.neon.tech/dinewise"
LOCAL = "postgresql+asyncpg://dinewise:dinewise@localhost:5433/dinewise"


def settings(**kw: object) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[arg-type]


class TestDatabaseUrlNormalisation:
    @pytest.mark.parametrize(
        "given",
        [
            "postgres://u:p@host/db",  # Railway and some CLIs emit this
            "postgresql://u:p@host/db",  # what the Neon console shows
            "postgresql+asyncpg://u:p@host/db",
        ],
    )
    def test_all_accepted_forms_become_asyncpg(self, given: str) -> None:
        """Each of these silently selects the *sync* driver under SQLAlchemy and then fails
        at the first `await`. Normalising on the way in is cheaper than diagnosing that."""
        assert settings(database_url=given).database_url.startswith("postgresql+asyncpg://")

    def test_non_postgres_url_rejected(self) -> None:
        """Guards against a stale SQLite URL surviving in someone's .env after the move to
        PostgreSQL — which would otherwise fail deep inside the first query."""
        with pytest.raises(ValidationError, match="must be a PostgreSQL URL"):
            settings(database_url="sqlite+aiosqlite:///data/kb.sqlite3")

    def test_credentials_masked_for_logs(self) -> None:
        masked = settings(database_url="postgresql://user:secret@host/db").masked_database_url()
        assert "secret" not in masked
        assert "user:***@host" in masked

    def test_masking_survives_password_containing_at_sign(self) -> None:
        """Neon passwords are generated and can contain '@'; a naive split on the first '@'
        leaks the tail of the password into logs."""
        masked = settings(
            database_url="postgresql://user:pa@ss@host.neon.tech/db"
        ).masked_database_url()
        assert "pa@ss" not in masked
        assert "host.neon.tech" in masked


class TestNeonDetection:
    def test_detects_neon_host(self) -> None:
        assert settings(database_url=NEON_DIRECT).is_neon
        assert not settings(database_url=LOCAL).is_neon

    def test_detects_pooled_endpoint(self) -> None:
        """Neon's pooled endpoint runs PgBouncer in transaction mode."""
        assert settings(database_url=NEON_POOLED).uses_pgbouncer
        assert not settings(database_url=NEON_DIRECT).uses_pgbouncer

    def test_detects_explicit_pgbouncer_flag(self) -> None:
        assert settings(database_url=f"{NEON_DIRECT}?pgbouncer=true").uses_pgbouncer

    def test_pgbouncer_disables_prepared_statements(self) -> None:
        """asyncpg prepares statements by default; PgBouncer in transaction mode may route
        the execute to a different server connection than the prepare, producing
        'prepared statement already exists' — intermittently, and only under concurrency."""
        args = settings(database_url=NEON_POOLED).engine_kwargs()["connect_args"]
        assert args["statement_cache_size"] == 0
        assert args["prepared_statement_cache_size"] == 0

    def test_direct_endpoint_keeps_prepared_statements(self) -> None:
        """Without PgBouncer, disabling the cache would give up real performance for nothing."""
        args = settings(database_url=NEON_DIRECT).engine_kwargs()["connect_args"]
        assert "statement_cache_size" not in args

    def test_neon_requires_ssl(self) -> None:
        assert settings(database_url=NEON_DIRECT).engine_kwargs()["connect_args"]["ssl"] == (
            "require"
        )

    def test_local_does_not_force_ssl(self) -> None:
        """Local Docker PostgreSQL has no TLS, so forcing SSL globally would break dev."""
        assert "ssl" not in settings(database_url=LOCAL).engine_kwargs()["connect_args"]


class TestPoolSettings:
    def test_pre_ping_enabled(self) -> None:
        """Neon scales compute to zero when idle; without pre-ping the first request after
        an idle period gets a dead connection and a 500."""
        assert settings().engine_kwargs()["pool_pre_ping"] is True

    def test_recycle_below_neon_idle_timeout(self) -> None:
        assert 0 < settings().engine_kwargs()["pool_recycle"] < 1800


class TestCapabilityReporting:
    def test_llm_unconfigured_by_default(self) -> None:
        assert settings().llm_configured is False

    @pytest.mark.parametrize(
        "key", ["anthropic_api_key", "openai_api_key", "gemini_api_key", "azure_api_key"]
    )
    def test_any_provider_counts_as_configured(self, key: str) -> None:
        """LiteLLM is provider-agnostic, so health must not privilege one vendor."""
        assert settings(**{key: "sk-test"}).llm_configured is True

    def test_web_search_reports_tavily_only(self) -> None:
        """The DuckDuckGo fallback needs no key, so web search is never wholly unavailable —
        only degraded, which the trace records rather than this flag."""
        assert settings().web_search_configured is False
        assert settings(tavily_api_key="tvly-x").web_search_configured is True


class TestCassetteMode:
    def test_defaults_to_replay(self) -> None:
        """Deterministic by default: an eval run should never hit the live web unless asked."""
        assert settings().cassette_mode == "replay"

    def test_invalid_mode_rejected(self) -> None:
        with pytest.raises(ValidationError, match="cassette_mode must be one of"):
            settings(cassette_mode="yolo")


class TestEnvironment:
    def test_defaults_to_local(self) -> None:
        assert settings().environment is Environment.LOCAL

    def test_application_name_identifies_environment(self) -> None:
        """Neon's dashboard shows connections by application_name; without this, a runaway
        connection cannot be traced back to an environment."""
        args = settings(environment=Environment.PRODUCTION).engine_kwargs()["connect_args"]
        assert args["server_settings"]["application_name"] == "dinewise-production"
