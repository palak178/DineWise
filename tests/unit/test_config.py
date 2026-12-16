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


#: Every credential `Settings` reads. Cleared from the environment for the whole module by the
#: fixture below.
@pytest.fixture(autouse=True)
def _no_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every assertion about an *absent* provider independent of who is running the suite.

    `_env_file=None` stops `Settings` reading `.env`, which is what the tests below were
    written to rely on - but it does not stop pydantic-settings reading the real environment,
    and that is by design. So a developer with `GROQ_API_KEY` exported in their shell, a
    `make check` invoked after sourcing `.env`, or a CI job with provider secrets set, all see
    `configured_providers` come back non-empty and three tests fail for a reason that has
    nothing to do with the code. Found exactly that way.

    DERIVED from `Settings.model_fields` rather than hand-listed, and that change has its own
    bug behind it. This fixture used to carry a literal tuple of seven credential variable
    names. Adding Bedrock as a provider added `aws_bearer_token_bedrock` to `Settings` and
    nobody added it here, so with that token exported `configured_providers` returned
    `('bedrock',)` where the test asserted `()` - the exact failure this fixture exists to
    prevent, reintroduced by the exact mechanism its docstring described. A list that must be
    updated by hand every time a provider is added will eventually not be.

    So it now clears the environment variable for *every* settings field, not just the ones
    judged to be secrets. That is deliberately broader than the name suggests: it makes these
    tests hermetic rather than merely credential-safe, it needs no opinion about which field
    counts as sensitive, and it cannot rot when a field is added. `Settings` sets no
    `env_prefix` and is case-insensitive, so the variable for a field is simply its name
    upper-cased; the tests below all pass what they need explicitly.
    """
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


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


# ---------------------------------------------------------------------------
# libpq-only query parameters
#
# Added after a real failure: Neon hands out
# `?sslmode=require&channel_binding=require`, and asyncpg raises
# `connect() got an unexpected keyword argument 'sslmode'` on it. The URL is valid and works
# in psql, which is what makes the error confusing, and it was invisible until a real
# database was reachable.
# ---------------------------------------------------------------------------


def test_libpq_only_params_are_stripped_from_the_async_url() -> None:
    s = Settings(
        database_url=(
            "postgresql://u:p@ep-x-pooler.c-12.us-east-1.aws.neon.tech/db"
            "?sslmode=require&channel_binding=require"
        )
    )
    assert "sslmode" not in s.database_url
    assert "channel_binding" not in s.database_url
    assert s.database_url.startswith("postgresql+asyncpg://")
    assert s.database_url.endswith("/db")


def test_stripping_sslmode_does_not_weaken_tls_for_neon() -> None:
    """The pairing that makes the strip safe, asserted so the two halves cannot drift.

    Dropping `sslmode=require` would be a real downgrade if nothing replaced it. What
    replaces it is `engine_kwargs()` passing `ssl` to asyncpg, which is the same guarantee
    expressed the way this driver accepts it.
    """
    s = Settings(database_url="postgresql://u:p@ep-x.us-east-1.aws.neon.tech/db?sslmode=require")
    assert s.is_neon
    connect_args = s.engine_kwargs().get("connect_args", {})
    assert connect_args.get("ssl"), "TLS must still be required after stripping sslmode"


def test_non_libpq_query_params_are_preserved() -> None:
    """`pgbouncer=true` is read by `uses_pgbouncer`, so it must survive the strip."""
    s = Settings(database_url="postgresql://u:p@host/db?pgbouncer=true&sslmode=require")
    assert "pgbouncer=true" in s.database_url
    assert "sslmode" not in s.database_url
    assert s.uses_pgbouncer


def test_a_url_with_only_libpq_params_loses_the_question_mark() -> None:
    s = Settings(database_url="postgresql://u:p@host/db?sslmode=require")
    assert s.database_url == "postgresql+asyncpg://u:p@host/db"


def test_a_url_with_no_query_string_is_untouched() -> None:
    s = Settings(database_url="postgresql://u:p@host/db")
    assert s.database_url == "postgresql+asyncpg://u:p@host/db"


def test_groq_key_counts_as_a_configured_provider() -> None:
    """`_env_file=None` is load-bearing, not boilerplate.

    `Settings` reads `.env`, so a developer who has a real Gemini key on disk would see
    `configured_providers` include `gemini` here and this assertion would fail for them and
    pass in CI - the worst shape of flaky test, since it blames the wrong thing. Caught
    exactly that way: the first version of this test failed locally once a real key existed.
    """
    s = Settings(
        groq_api_key="gsk_test",
        database_url="postgresql://u:p@host/db",
        _env_file=None,
    )
    assert s.llm_configured
    assert "groq" in s.configured_providers
    assert "gemini" not in s.configured_providers


def test_settings_can_be_constructed_without_reading_the_developers_dotenv() -> None:
    """Guards the escape hatch the test above depends on.

    If `_env_file=None` ever stops being honoured, every test asserting the *absence* of a
    provider silently starts depending on whoever is running it. The `_no_ambient_credentials`
    fixture closes the other half of that hole - the real environment, which `_env_file=None`
    never covered.
    """
    s = Settings(database_url="postgresql://u:p@host/db", _env_file=None)
    assert s.configured_providers == ()
    assert not s.llm_configured


def test_bedrock_is_configured_by_its_token_and_not_by_its_region() -> None:
    """The region has a default and the token does not, which is the whole trap.

    `aws_region_name` defaults to `us-east-1`, so it is *always* truthy. Keying Bedrock's
    availability off it - the obvious thing to do, since a region is what the other AWS
    settings look like - would report Bedrock as configured on a checkout with no AWS
    credentials at all, and the first real call would then fail with an auth error instead of
    the router cleanly skipping a provider it cannot reach. Both halves are asserted because
    only asserting the positive would let that bug through.
    """
    without = Settings(database_url="postgresql://u:p@host/db", _env_file=None)
    assert without.aws_region_name == "us-east-1"  # the default is present...
    assert "bedrock" not in without.configured_providers  # ...and does not imply a provider

    with_token = Settings(
        aws_bearer_token_bedrock="bedrock-api-key-test",
        database_url="postgresql://u:p@host/db",
        _env_file=None,
    )
    assert with_token.llm_configured
    assert with_token.configured_providers == ("bedrock",)
