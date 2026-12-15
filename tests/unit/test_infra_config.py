"""Static validation of the deployment and CI configuration.

These files share one property that makes them unusually dangerous: nothing executes them
until something is already being deployed. A Dockerfile that copies a path which does not
exist fails at build time; a `railway.toml` key that Railway's schema does not define is
silently ignored and the service quietly builds with the wrong builder; a CI step that calls
a Makefile target nobody kept is a red cross on a commit that is actually fine.

The development sandbox cannot run `docker build`, `docker compose config` or PostgreSQL
(blockers 3 and 4 in VERIFICATION_STATUS.md), so these tests are the only check that runs
here. They are static by necessity and deliberately literal: they assert the invariants a
reviewer would otherwise have to re-read four files to confirm, and they keep holding as the
repo grows.

What they do NOT do is prove an image builds. Only `.github/workflows/ci.yml`'s `images` job
does that, and only on a runner that has a Docker daemon.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from dinewise.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]

DOCKERFILE_API = REPO_ROOT / "Dockerfile.api"
DOCKERFILE_UI = REPO_ROOT / "Dockerfile.ui"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
RAILWAY_API = REPO_ROOT / "railway.toml"
RAILWAY_UI = REPO_ROOT / "railway.ui.toml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
EVAL_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "eval.yml"
MAKEFILE = REPO_ROOT / "Makefile"
ENV_EXAMPLE = REPO_ROOT / ".env.example"
UI_CONFIG = REPO_ROOT / "ui" / "config.py"
DEPLOYMENT_DOC = REPO_ROOT / "docs" / "deployment.md"

DOCKERFILES = (DOCKERFILE_API, DOCKERFILE_UI)

# Host ports this project has claimed. docker-compose.yml documents why each one is what it
# is; the point of listing them here is that a new service cannot quietly take one.
RESERVED_HOST_PORTS = {5433, 5434, 8000, 8501}

# Keys Railway's own config schema defines, from
# https://backboard.railway.app/railway.schema.json, fetched 2026-12-15. Railway ignores
# anything else rather than rejecting it, which is the reason this list is pinned here.
RAILWAY_TOP_LEVEL_KEYS = {"$schema", "build", "deploy", "environments"}
RAILWAY_BUILD_KEYS = {
    "buildCommand",
    "builder",
    "dockerfilePath",
    "nixpacksConfigPath",
    "nixpacksPlan",
    "nixpacksVersion",
    "railpackVersion",
    "watchPatterns",
}
RAILWAY_DEPLOY_KEYS = {
    "cronSchedule",
    "drainingSeconds",
    "healthcheckPath",
    "healthcheckTimeout",
    "ipv6EgressEnabled",
    "limitOverride",
    "multiRegionConfig",
    "numReplicas",
    "overlapSeconds",
    "preDeployCommand",
    "preDeployTimeoutSeconds",
    "region",
    "registryCredentials",
    "requiredMountPath",
    "restartPolicyMaxRetries",
    "restartPolicyType",
    "runtime",
    "sleepApplication",
    "startCommand",
}


# ---------------------------------------------------------------------------
# Parsing helpers. A Dockerfile is not YAML and there is no parser in the
# dependency list, so the few constructs these files use are read directly.
# ---------------------------------------------------------------------------


def _logical_lines(dockerfile: Path) -> list[str]:
    """Dockerfile instructions with `\\`-continuations joined and comments dropped.

    Comment lines *inside* a continuation are legal and both Dockerfiles use them, so they
    are stripped before the join rather than after.
    """
    joined: list[str] = []
    current = ""
    for raw in dockerfile.read_text().splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1].rstrip() + " "
            continue
        current += stripped
        if current:
            joined.append(current)
        current = ""
    if current:
        joined.append(current)
    return joined


def _instructions(dockerfile: Path, keyword: str) -> list[str]:
    """Every argument string for one instruction keyword, in file order."""
    prefix = keyword.upper() + " "
    return [
        line[len(prefix) :]
        for line in _logical_lines(dockerfile)
        if line.upper().startswith(prefix)
    ]


def _copy_sources(dockerfile: Path) -> list[str]:
    """Build-context sources of every COPY, excluding those from another stage or image.

    `COPY --from=builder /opt/venv ...` reads from a previous stage, and
    `COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv ...` from a published image. Neither path
    exists in this repository, so neither is checked here.
    """
    sources: list[str] = []
    for args in _instructions(dockerfile, "COPY"):
        tokens = args.split()
        flags = [t for t in tokens if t.startswith("--")]
        operands = [t for t in tokens if not t.startswith("--")]
        if any(f.startswith("--from=") for f in flags):
            continue
        sources.extend(operands[:-1])  # the last operand is the destination
    return sources


def _runtime_stage(dockerfile: Path) -> list[str]:
    """Instructions belonging to the final stage, where the runtime invariants must hold."""
    lines = _logical_lines(dockerfile)
    starts = [i for i, line in enumerate(lines) if line.upper().startswith("FROM ")]
    return lines[starts[-1] :]


def _load_yaml(path: Path) -> dict[Any, Any]:
    """Keys are deliberately not typed as `str`: PyYAML resolves a workflow's bare `on:` key
    to the boolean `True` under YAML 1.1, so the trigger block is not reachable by `"on"`."""
    loaded = yaml.safe_load(path.read_text())
    assert isinstance(loaded, dict), f"{path.name} did not parse as a mapping"
    return loaded


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _string_values(obj: object) -> list[str]:
    """Every string anywhere in a parsed config, so a check can look at values rather than
    at the file's prose — a comment mentioning DATABASE_URL is not a DATABASE_URL."""
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for value in obj.values() for s in _string_values(value)]
    if isinstance(obj, list):
        return [s for item in obj for s in _string_values(item)]
    return []


def _make_targets() -> set[str]:
    pattern = re.compile(r"^([A-Za-z0-9_-]+):(?!=)")
    return {
        match.group(1)
        for line in MAKEFILE.read_text().splitlines()
        if (match := pattern.match(line))
    }


def _run_commands(workflow: dict[str, Any]) -> list[str]:
    commands: list[str] = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if "run" in step:
                commands.append(str(step["run"]))
    return commands


# ---------------------------------------------------------------------------
# Dockerfiles — the checklist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_every_copied_path_exists_in_the_repository(dockerfile: Path) -> None:
    """A COPY of a path that is not there fails only at build time — the one thing that
    cannot be run in this sandbox. This is the test that keeps holding as the repo grows."""
    missing = [src for src in _copy_sources(dockerfile) if not (REPO_ROOT / src).exists()]
    assert not missing, f"{dockerfile.name} copies paths that do not exist: {missing}"


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_no_copied_directory_is_empty(dockerfile: Path) -> None:
    """Git does not track empty directories, so a directory that exists on this machine but
    holds no files is absent from the build context Railway clones — and the COPY fails
    there while passing here. Checked separately from existence because the failure mode and
    the fix are different."""
    empty = [
        src
        for src in _copy_sources(dockerfile)
        if (REPO_ROOT / src).is_dir() and not any(p.is_file() for p in (REPO_ROOT / src).rglob("*"))
    ]
    assert not empty, f"{dockerfile.name} copies directories with no files in them: {empty}"


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_image_is_multi_stage_on_the_pinned_slim_base(dockerfile: Path) -> None:
    froms = _instructions(dockerfile, "FROM")
    assert len(froms) >= 2, f"{dockerfile.name} is not multi-stage"
    assert all(f.startswith("python:3.12-slim") for f in froms), froms


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_dependency_install_precedes_the_source_copy(dockerfile: Path) -> None:
    """Otherwise every source edit re-resolves and re-downloads the whole dependency set."""
    lines = _logical_lines(dockerfile)
    install = next(i for i, line in enumerate(lines) if "uv pip install -r pyproject.toml" in line)
    first_source_copy = next(
        i
        for i, line in enumerate(lines)
        if line.upper().startswith("COPY ") and re.search(r"\b(src|ui)\b", line)
    )
    assert install < first_source_copy, (
        f"{dockerfile.name} copies source before installing dependencies, so the dependency "
        "layer is invalidated by every code change"
    )


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_runtime_stage_runs_as_a_non_root_user(dockerfile: Path) -> None:
    users = _instructions(dockerfile, "USER")
    assert users, f"{dockerfile.name} never drops privileges"
    assert users[-1].strip() not in {"root", "0"}, users
    runtime = _runtime_stage(dockerfile)
    user_index = next(i for i, line in enumerate(runtime) if line.upper().startswith("USER "))
    copies_after_drop = [
        line for line in runtime[user_index:] if line.upper().startswith(("COPY ", "ADD "))
    ]
    assert not copies_after_drop, (
        f"{dockerfile.name} copies files after dropping to the app user: {copies_after_drop}"
    )


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_runtime_stage_sets_the_python_container_environment(dockerfile: Path) -> None:
    env = " ".join(_instructions(dockerfile, "ENV"))
    runtime_env = " ".join(line for line in _runtime_stage(dockerfile) if line.startswith("ENV "))
    assert "PYTHONDONTWRITEBYTECODE=1" in runtime_env, env
    assert "PYTHONUNBUFFERED=1" in runtime_env, env


@pytest.mark.parametrize(
    ("dockerfile", "health_path", "default_port"),
    [
        (DOCKERFILE_API, "/api/health", "8000"),
        (DOCKERFILE_UI, "/_stcore/health", "8501"),
    ],
    ids=["api", "ui"],
)
def test_healthcheck_hits_the_services_own_health_route(
    dockerfile: Path, health_path: str, default_port: str
) -> None:
    healthchecks = _instructions(dockerfile, "HEALTHCHECK")
    assert len(healthchecks) == 1, f"{dockerfile.name} should declare exactly one HEALTHCHECK"
    assert health_path in healthchecks[0], healthchecks[0]
    assert f"'{default_port}'" in healthchecks[0], (
        "the healthcheck must fall back to the same default port as the start command"
    )


@pytest.mark.parametrize(
    ("dockerfile", "default_port"),
    [(DOCKERFILE_API, "8000"), (DOCKERFILE_UI, "8501")],
    ids=["api", "ui"],
)
def test_start_command_binds_all_interfaces_and_reads_port_from_the_environment(
    dockerfile: Path, default_port: str
) -> None:
    """Railway supplies PORT at runtime, and a container bound to loopback publishes
    nothing."""
    cmd = _instructions(dockerfile, "CMD")
    assert len(cmd) == 1, f"{dockerfile.name} should declare exactly one CMD"
    assert "0.0.0.0" in cmd[0], cmd[0]
    assert f"${{PORT:-{default_port}}}" in cmd[0], cmd[0]
    assert f"PORT={default_port}" in " ".join(_runtime_stage(dockerfile)), (
        "the runtime stage should also carry PORT as a default, so `docker run` with no -e "
        "behaves the same as Compose"
    )


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.name)
def test_no_dotenv_or_credential_file_is_copied_into_an_image(dockerfile: Path) -> None:
    for src in _copy_sources(dockerfile):
        assert not Path(src).name.startswith(".env"), f"{dockerfile.name} copies {src}"
        assert Path(src).suffix not in {".pem", ".key"}, f"{dockerfile.name} copies {src}"
    assert "COPY . " not in dockerfile.read_text(), (
        f"{dockerfile.name} copies the whole context, which makes the .dockerignore the only "
        "thing standing between a developer's .env and a published image"
    )


def test_api_image_excludes_the_ui_and_ui_image_excludes_migrations_and_evals() -> None:
    """Each image carries what its own process reads and nothing else."""
    api_sources = _copy_sources(DOCKERFILE_API)
    ui_sources = _copy_sources(DOCKERFILE_UI)
    assert "ui" not in api_sources, api_sources
    assert "migrations" in api_sources, "the API image runs `alembic upgrade head` on deploy"
    assert "alembic.ini" in api_sources
    assert "config" in api_sources, "config/models.yaml is the default MODEL_CONFIG_PATH"
    assert "migrations" not in ui_sources, ui_sources
    assert "alembic.ini" not in ui_sources, ui_sources
    assert "evals" not in ui_sources, ui_sources
    assert "ui" in ui_sources, ui_sources


def test_only_the_api_image_pre_downloads_the_embedding_model() -> None:
    """The UI never embeds anything, so ~130MB of ONNX weights in that image would be
    ~130MB of weights nothing reads."""
    assert "FASTEMBED_CACHE_PATH" in DOCKERFILE_API.read_text()
    assert "EMBEDDING_MODEL" in DOCKERFILE_API.read_text(), (
        "the model name should be read from dinewise.config, never repeated in the Dockerfile"
    )
    assert "FASTEMBED_CACHE_PATH" not in DOCKERFILE_UI.read_text()


# ---------------------------------------------------------------------------
# .dockerignore
# ---------------------------------------------------------------------------


def test_dockerignore_excludes_secrets_and_local_state() -> None:
    patterns = {
        line.strip()
        for line in DOCKERIGNORE.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (".env", ".venv", ".git", "tests", "evals", "data/raw"):
        assert required in patterns, f".dockerignore does not exclude {required}"
    assert not any(p.startswith("!") for p in patterns), (
        "a negation re-includes a path the deny rules above it just excluded; none is needed "
        "here, and the .env rules must not acquire an exception"
    )


# ---------------------------------------------------------------------------
# docker-compose.yml — structural validation, since `docker compose config`
# cannot run in this sandbox either
# ---------------------------------------------------------------------------


def test_compose_declares_the_four_expected_services() -> None:
    compose = _load_yaml(COMPOSE_FILE)
    assert set(compose["services"]) == {"db", "neon-local", "api", "ui"}
    assert compose["services"]["db"]["image"] == "pgvector/pgvector:pg16", (
        "a plain postgres image does not ship the vector extension"
    )
    assert compose["services"]["neon-local"]["profiles"] == ["neon-local"], (
        "the Neon proxy needs network access and an API key, so it must stay profile-gated "
        "and out of the default `docker compose up`"
    )


def test_compose_publishes_no_colliding_host_ports() -> None:
    compose = _load_yaml(COMPOSE_FILE)
    published: list[int] = []
    for name, service in compose["services"].items():
        for mapping in service.get("ports", []):
            host = int(str(mapping).split(":")[0])
            assert host in RESERVED_HOST_PORTS, (
                f"service {name} publishes host port {host}, which is not one of this "
                f"project's reserved ports {sorted(RESERVED_HOST_PORTS)}"
            )
            published.append(host)
    assert len(published) == len(set(published)), f"host ports collide: {published}"


def test_compose_app_services_build_the_dockerfiles_that_exist() -> None:
    compose = _load_yaml(COMPOSE_FILE)
    for name, expected in (("api", "Dockerfile.api"), ("ui", "Dockerfile.ui")):
        build = compose["services"][name]["build"]
        assert build["dockerfile"] == expected
        assert (REPO_ROOT / build["context"] / expected).exists()


def test_compose_api_reaches_the_database_by_service_name_and_waits_for_health() -> None:
    """localhost inside the API container is the API container. The published 5433 is for
    the host only, and `service_healthy` means the vector extension is there, not merely
    that the server accepts connections."""
    api = _load_yaml(COMPOSE_FILE)["services"]["api"]
    assert "@db:5432/" in api["environment"]["DATABASE_URL"]
    assert api["depends_on"]["db"]["condition"] == "service_healthy"


def test_compose_bakes_in_no_real_credentials() -> None:
    """Provider keys must come from the host environment, never from a literal in the file.

    `db` is exempt because its credentials *are* literals on purpose: a throwaway local
    container whose password is `dinewise`, published on a host port and documented as such
    in .env.example. Exempting it is better than the alternative, which is a pointless
    `${POSTGRES_PASSWORD:-dinewise}` that makes a real secret and a fake one look alike.
    """
    compose = _load_yaml(COMPOSE_FILE)
    for name, service in compose["services"].items():
        if name == "db":
            continue
        for key, value in (service.get("environment") or {}).items():
            if key.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")):
                assert str(value).startswith("${"), f"{name}.{key} is a literal value"


# ---------------------------------------------------------------------------
# railway.toml / railway.ui.toml
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config_file", "dockerfile"),
    [(RAILWAY_API, "Dockerfile.api"), (RAILWAY_UI, "Dockerfile.ui")],
    ids=["api", "ui"],
)
def test_railway_service_builds_its_own_dockerfile(config_file: Path, dockerfile: str) -> None:
    config = _load_toml(config_file)
    assert config["build"]["builder"] == "DOCKERFILE", (
        "without this Railway falls back to Nixpacks and builds something else entirely"
    )
    assert config["build"]["dockerfilePath"] == dockerfile
    assert (REPO_ROOT / dockerfile).exists()


@pytest.mark.parametrize("config_file", [RAILWAY_API, RAILWAY_UI], ids=lambda p: p.name)
def test_railway_config_uses_only_keys_the_schema_defines(config_file: Path) -> None:
    """Railway ignores unknown keys silently, so a typo here is a setting that never applies
    and a deploy that behaves differently from the file that claims to configure it."""
    config = _load_toml(config_file)
    assert set(config) <= RAILWAY_TOP_LEVEL_KEYS, set(config) - RAILWAY_TOP_LEVEL_KEYS
    assert set(config["build"]) <= RAILWAY_BUILD_KEYS, set(config["build"]) - RAILWAY_BUILD_KEYS
    assert set(config["deploy"]) <= RAILWAY_DEPLOY_KEYS, set(config["deploy"]) - RAILWAY_DEPLOY_KEYS


@pytest.mark.parametrize("config_file", [RAILWAY_API, RAILWAY_UI], ids=lambda p: p.name)
def test_railway_restarts_on_failure_a_bounded_number_of_times(config_file: Path) -> None:
    deploy = _load_toml(config_file)["deploy"]
    assert deploy["restartPolicyType"] == "ON_FAILURE"
    assert 1 <= deploy["restartPolicyMaxRetries"] <= 10, (
        "an unbounded restart loop against a bad connection string looks like a transient "
        "fault instead of the configuration error it is"
    )


def test_railway_healthcheck_paths_match_the_dockerfile_healthchecks() -> None:
    """Two health definitions that disagree mean one of them is wrong and neither is
    checked."""
    assert _load_toml(RAILWAY_API)["deploy"]["healthcheckPath"] == "/api/health"
    assert "/api/health" in _instructions(DOCKERFILE_API, "HEALTHCHECK")[0]
    assert _load_toml(RAILWAY_UI)["deploy"]["healthcheckPath"] == "/_stcore/health"
    assert "/_stcore/health" in _instructions(DOCKERFILE_UI, "HEALTHCHECK")[0]


def test_railway_runs_migrations_before_the_new_revision_serves_traffic() -> None:
    deploy = _load_toml(RAILWAY_API)["deploy"]
    assert deploy["preDeployCommand"] == "alembic upgrade head"
    assert deploy["preDeployTimeoutSeconds"] >= 60
    assert "migrations" in _copy_sources(DOCKERFILE_API), (
        "the pre-deploy command runs inside the API image, so that image must carry the "
        "migration scripts"
    )


def test_only_the_api_service_can_migrate_the_database() -> None:
    assert "preDeployCommand" not in _load_toml(RAILWAY_UI)["deploy"]


def test_railway_configs_carry_no_credentials_or_connection_strings() -> None:
    """Railway's schema has no key for environment variables and config-as-code is committed,
    so anything secret-shaped in a *value* here would be a secret in the repository.
    Variables are set per service in the dashboard and documented in docs/deployment.md."""
    for config_file in (RAILWAY_API, RAILWAY_UI):
        for value in _string_values(_load_toml(config_file)):
            lowered = value.lower()
            assert "api_key" not in lowered, f"{config_file.name}: {value}"
            assert "postgres" not in lowered, f"{config_file.name}: {value}"
            assert "@" not in value, f"{config_file.name}: {value}"


# ---------------------------------------------------------------------------
# CI
# ---------------------------------------------------------------------------


def test_ci_runs_on_push_and_pull_request() -> None:
    # PyYAML resolves the bare key `on` to the boolean True (YAML 1.1), which is why this
    # reads `True` rather than `"on"`.
    triggers = _load_yaml(CI_WORKFLOW)[True]
    assert set(triggers) == {"push", "pull_request"}


def test_ci_has_the_four_gating_jobs_plus_the_image_build() -> None:
    jobs = _load_yaml(CI_WORKFLOW)["jobs"]
    assert {"lint", "types", "test", "migrations", "images"} == set(jobs)


def test_no_ci_job_is_allowed_to_fail_silently() -> None:
    """`continue-on-error` on a lint, type or test job turns the gate into a decoration."""
    for name, job in _load_yaml(CI_WORKFLOW)["jobs"].items():
        assert "continue-on-error" not in job, name
        for step in job["steps"]:
            assert "continue-on-error" not in step, f"{name}: {step}"


def test_every_make_target_ci_invokes_exists() -> None:
    targets = _make_targets()
    invoked = {
        line.split()[1]
        for workflow in (CI_WORKFLOW, EVAL_WORKFLOW)
        for command in _run_commands(_load_yaml(workflow))
        for line in command.splitlines()
        if line.strip().startswith("make ")
        for line in [line.strip()]
    }
    assert invoked, "no make targets found in the workflows; the parser is wrong"
    missing = invoked - targets
    assert not missing, f"CI calls Makefile targets that do not exist: {sorted(missing)}"


def test_every_venv_tool_ci_invokes_is_a_declared_dependency() -> None:
    """Steps that bypass `make` still have to call something `make install` provides."""
    pyproject = _load_toml(REPO_ROOT / "pyproject.toml")
    declared = " ".join(pyproject["project"]["dependencies"]) + " ".join(
        pyproject["project"]["optional-dependencies"]["dev"]
    )
    for command in _run_commands(_load_yaml(CI_WORKFLOW)):
        for token in re.findall(r"\.venv/bin/([A-Za-z0-9_-]+)", command):
            assert token in declared, f"CI runs .venv/bin/{token}, which nothing installs"


def test_ci_pins_python_312_and_caches_uv() -> None:
    for name, job in _load_yaml(CI_WORKFLOW)["jobs"].items():
        setup = [s for s in job["steps"] if "astral-sh/setup-uv" in str(s.get("uses", ""))]
        if not setup:
            assert name == "images", f"{name} installs nothing but is not the image build"
            continue
        assert setup[0]["with"]["python-version"] == "3.12"
        assert setup[0]["with"]["enable-cache"] is True
    assert _load_yaml(CI_WORKFLOW)["env"]["UV_CACHE_DIR"], (
        "uv needs a cache directory that is stable across steps for the cache to be restored"
    )


def test_ci_proves_the_migration_against_a_real_pgvector_server() -> None:
    """The sandbox can run neither Docker nor a local cluster, so this job is the only place
    the DDL in migrations/ ever meets a PostgreSQL server."""
    job = _load_yaml(CI_WORKFLOW)["jobs"]["migrations"]
    postgres = job["services"]["postgres"]
    assert postgres["image"] == "pgvector/pgvector:pg16"
    assert "pg_isready" in postgres["options"], "an unhealthy service would be raced"
    assert job["env"]["DATABASE_URL"].startswith("postgresql+asyncpg://")
    assert "5432:5432" in [str(p) for p in postgres["ports"]]
    steps = " ".join(str(step.get("run", "")) for step in job["steps"])
    assert "make db-migrate" in steps
    assert "alembic downgrade base" in steps, "an untested downgrade is a broken downgrade"


def test_ci_needs_no_api_key_to_pass() -> None:
    """The judge suite costs money per run; the gate on every commit must stay free."""
    text = CI_WORKFLOW.read_text()
    assert "secrets." not in text, "ci.yml must not depend on any repository secret"
    for forbidden in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TAVILY_API_KEY"):
        assert forbidden not in text, f"ci.yml references {forbidden}"


def test_the_eval_suite_is_on_demand_only_and_skips_without_a_key() -> None:
    workflow = _load_yaml(EVAL_WORKFLOW)
    assert set(workflow[True]) == {"workflow_dispatch"}, (
        "a judge-backed suite on push would bill every commit"
    )
    steps = workflow["jobs"]["eval"]["steps"]
    guard = steps[0]
    assert guard["id"] == "guard", "the key check must come before anything that needs one"
    for step in steps[1:]:
        assert step["if"] == "steps.guard.outputs.run == 'true'", step


# ---------------------------------------------------------------------------
# docs/deployment.md — the variable inventory
# ---------------------------------------------------------------------------

# Variables that are legitimately not DineWise settings. Each one is named in
# docs/deployment.md on purpose, and each has a source outside this repository.
_FOREIGN_ENV_NAMES = {
    # Set in the images for the Python runtime itself.
    "PYTHONDONTWRITEBYTECODE": "CPython",
    "PYTHONUNBUFFERED": "CPython",
    "VIRTUAL_ENV": "PEP 405",
    # Streamlit's own configuration surface (STREAMLIT_<SECTION>_<OPTION>).
    "STREAMLIT_SERVER_HEADLESS": "streamlit",
    "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "streamlit",
    # Read by fastembed/common/utils.py::define_cache_dir, verified in the installed package.
    "FASTEMBED_CACHE_PATH": "fastembed",
    # Injected by the platform.
    "RAILWAY_PUBLIC_DOMAIN": "railway",
    # Named only in the note recording that the Compose service used to set this instead of
    # DINEWISE_API_BASE_URL. Kept as a historical reference, not as a live variable.
    "BACKEND_URL": "historical; replaced by DINEWISE_API_BASE_URL",
}


def _backticked_env_names(markdown: str) -> set[str]:
    """Every `SHOUTING_SNAKE_CASE` token inside backticks that is plausibly a variable name.

    Four cheap exclusions keep this from needing an exception list: an underscore is
    required (so prose like `BAAI` or `DOCKERFILE` is not a candidate), a token followed by
    a file extension is a filename (`VERIFICATION_STATUS.md`), a token preceded by a dot is
    an attribute reference (`dinewise.config.EMBEDDING_MODEL`), and an `ENV_` prefix marks a
    Python constant whose *value* is the variable (`ui/config.py::ENV_API_BASE_URL`).
    """
    # Fenced blocks first: ``` is three backticks, which drags inline-code pairing one
    # backtick out of step for the whole rest of the file if they are left in. Found by
    # appending an invented variable to the document and watching this check pass anyway.
    inline_only = re.sub(r"```.*?```", "", markdown, flags=re.DOTALL)
    spans = re.findall(r"`([^`]+)`", inline_only)
    pattern = re.compile(r"(?<!\.)\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b(?!\.[a-z])")
    return {name for span in spans for name in pattern.findall(span) if not name.startswith("ENV_")}


def test_deployment_doc_names_no_variable_that_does_not_exist() -> None:
    """The one failure mode a deployment document cannot have is an invented variable name:
    it is indistinguishable from a real one until someone sets it and nothing happens."""
    declared = {name.upper() for name in Settings.model_fields}
    declared |= set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)=", ENV_EXAMPLE.read_text(), re.MULTILINE))
    declared |= set(
        re.findall(r'^ENV_[A-Z_]+ = "([A-Z0-9_]+)"', UI_CONFIG.read_text(), re.MULTILINE)
    )
    declared |= set(_FOREIGN_ENV_NAMES)

    unknown = _backticked_env_names(DEPLOYMENT_DOC.read_text()) - declared
    assert not unknown, (
        "docs/deployment.md names variables that exist in neither .env.example, "
        f"dinewise.config.Settings, ui/config.py nor the foreign-variable list: {sorted(unknown)}"
    )


def test_the_documented_ui_variables_are_the_ones_the_ui_reads() -> None:
    """`ui/config.py` is the UI process's only reader of the environment, so its ENV_*
    constants are the whole surface. If WS-4 renames one, this fails — which is the point."""
    ui_names = set(
        re.findall(r'^ENV_[A-Z_]+ = "([A-Z0-9_]+)"', UI_CONFIG.read_text(), re.MULTILINE)
    )
    documented = _backticked_env_names(DEPLOYMENT_DOC.read_text())
    assert ui_names, "ui/config.py declares no ENV_* constants; the parser or the file moved"
    assert ui_names <= documented, f"undocumented UI variables: {sorted(ui_names - documented)}"
