.DEFAULT_GOAL := help
PY := .venv/bin/python
PYTEST := .venv/bin/pytest
SHELL := /bin/bash

.PHONY: help install check lint type test test-unit test-all db-up db-down db-check db-migrate \
        db-revision db-seed db-dump kb kb-stats kb-refresh kb-staleness kb-sample diagram \
        eval eval-retrieval \
        eval-deterministic eval-regression judge-calibration judge-calibration-prepare check-llm smoke api ui fmt \
        docker-build docker-up docker-down eval-cases-validate eval-cases-validate-strict

help:  ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

install:  ## Create the venv and install everything
	uv venv --python 3.12
	uv pip install -e ".[dev]"

LINT_PATHS := src tests evals scripts ui

fmt:  ## Format
	.venv/bin/ruff format $(LINT_PATHS)
	.venv/bin/ruff check --fix $(LINT_PATHS)

lint:  ## Lint
	.venv/bin/ruff check $(LINT_PATHS)
	.venv/bin/ruff format --check $(LINT_PATHS)

type:  ## Type-check
	# `ui` is checked by path rather than as a package: it is an application tree, not an
	# installed distribution, so it has no entry in [tool.mypy] packages. Leaving it out
	# entirely would exempt the one component a reviewer actually looks at.
	.venv/bin/mypy
	.venv/bin/mypy --strict ui

test:  ## Run tests that need no database, no API key and no network
	$(PYTEST) -m "not needs_db and not needs_llm and not needs_network"

test-unit:  ## Unit tests only — what CI's `test` job runs
	$(PYTEST) tests/unit -m "not needs_db and not needs_llm and not needs_network"

test-all:  ## Run every test, including those needing a database and keys
	$(PYTEST)

check: lint type test  ## Everything CI runs. Subagents must pass this before reporting done.

# ---------------------------------------------------------------------------
# Database — local Docker Compose, or Neon in production
# ---------------------------------------------------------------------------

db-up:  ## Start local PostgreSQL + pgvector and wait until it is actually usable
	docker compose up -d db
	@echo "waiting for pgvector to be ready..."
	@until [ "$$(docker inspect -f '{{.State.Health.Status}}' dinewise-db 2>/dev/null)" = "healthy" ]; do \
		sleep 2; printf '.'; \
	done; echo " ready"

db-down:  ## Stop the local database (keeps the data volume)
	docker compose stop db

db-reset:  ## Destroy the local database and its data volume
	docker compose down -v

db-check:  ## Report reachability, server version and whether pgvector is installed
	$(PY) -m dinewise.db.check

db-migrate:  ## Apply migrations to whatever DATABASE_URL points at
	.venv/bin/alembic upgrade head

db-revision:  ## Autogenerate a migration: make db-revision M="add x"
	.venv/bin/alembic revision --autogenerate -m "$(M)"

db-seed:  ## Load the committed KB snapshot (offline reproduction path)
	psql "$$(.venv/bin/python -c 'from dinewise.config import get_settings as g; print(g().database_url.replace("postgresql+asyncpg","postgresql"))')" \
		-v ON_ERROR_STOP=1 -f data/kb_seed.sql

db-dump:  ## Export the current KB as the committed seed file
	pg_dump "$$(.venv/bin/python -c 'from dinewise.config import get_settings as g; print(g().database_url.replace("postgresql+asyncpg","postgresql"))')" \
		--data-only --inserts --no-owner --no-privileges \
		-t restaurants -t restaurant_dietary -t kb_snapshots > data/kb_seed.sql

# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------

kb:  ## Rebuild the knowledge base from source (Overpass + first-party sites)
	$(PY) -m dinewise.kb.build

kb-stats:  ## Print honest coverage: per-neighborhood counts and per-field fill rates
	$(PY) -m dinewise.kb.stats

kb-staleness:  ## Report which stored fields have aged past their per-field TTL (no requests)
	$(PY) -m dinewise.kb.refresh

kb-refresh:  ## Re-crawl only the restaurants whose fields have expired. Makes real requests.
	$(PY) -m dinewise.kb.refresh --no-dry-run

diagram:  ## Print the agent graph as Mermaid, generated from the code
	@$(PY) -c "from dinewise.agents.orchestrator import graph_mermaid; print(graph_mermaid())"

kb-sample:  ## Export the deliverable KB sample (strips non-redistributable values)
	$(PY) -m dinewise.kb.export_sample

# ---------------------------------------------------------------------------
# Evals
# ---------------------------------------------------------------------------

eval-cases-validate:  ## Validate the eval case corpus (schema + corpus-level invariants)
	$(PY) -m evals.loader

eval-cases-validate-strict:  ## Also enforce the pre-registered per-class minimums
	$(PY) -m evals.loader --strict

eval-retrieval:  ## Retrieval metrics only: recall@10 and constraint-violation rate
	# Needs the database, makes no model calls and costs nothing. Exits non-zero when either
	# pre-registered target is missed, so CI treats a recall regression as a failure.
	$(PY) -m evals.retrieval_eval --markdown evals/results/retrieval.md

eval-deterministic:  ## Hard rules only. Must be green before spending anything on a judge.
	$(PY) -m evals.run_eval --deterministic-only --strict

eval:  ## Full suite -> evals/results/latest.md (EVAL_RESULTS.md cites it; see below)
	# `--markdown` was missing here, so this target's own help text was wrong: it promised
	# EVAL_RESULTS.md and wrote only the timestamped JSON. The machine report now lands at a
	# predictable path. EVAL_RESULTS.md stays hand-written on purpose - it has to say which
	# targets were met *and what the numbers cannot see*, and a generator cannot write the
	# second half. It cites this file so the two cannot drift silently.
	$(PY) -m evals.run_eval --strict --markdown evals/results/latest.md

eval-regression:  ## Re-run only the cases derived from previously-found failures
	$(PY) -m evals.run_eval --regression-only

judge-calibration:  ## Cohen's kappa against human labels + known-bad control set
	$(PY) -m evals.graders.calibration

judge-calibration-prepare:  ## Write the blind human label sheet. Makes no model call.
	$(PY) -m evals.graders.calibration --prepare

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

check-llm:  ## One cheap call per configured model; asserts structured output works
	$(PY) -m dinewise.llm.check

smoke:  ## One end-to-end run against the real stack, trace printed for inspection
	$(PY) -m dinewise.smoke

api:  ## Run the API locally
	.venv/bin/uvicorn dinewise.api.main:app --reload --port 8000

ui:  ## Run the Streamlit UI locally (expects the API on :8000)
	# PYTHONPATH is required, not decorative. `ui/` is a plain directory rather than an
	# installed package and `ui/app.py` imports `ui.api_client`; Streamlit puts the script's
	# own directory on `sys.path`, not the working directory. Without it the server binds and
	# then serves `ModuleNotFoundError: No module named 'ui'` to the first visitor.
	# `--server.headless` for the second reason Dockerfile.ui already documents: on a machine
	# that has never run Streamlit it prompts for an email on stdin, and with no tty it exits
	# 255 without binding. Both defects here were found by running the target rather than
	# reading it.
	PYTHONPATH=$(CURDIR) .venv/bin/streamlit run ui/app.py \
		--server.port 8501 --server.headless true

# ---------------------------------------------------------------------------
# Containers — the same two images Railway builds, run locally against the
# Compose database. See docs/deployment.md.
# ---------------------------------------------------------------------------

docker-build:  ## Build the API and UI images (no containers started)
	docker compose build api ui

docker-up:  ## Build if needed and start the whole stack: database + API + UI
	docker compose up -d --build
	@echo "API on http://localhost:8000  ·  UI on http://localhost:8501"

docker-down:  ## Stop the whole stack and remove its containers (keeps the data volume)
	docker compose down

# ---------------------------------------------------------------------------
# Neon Local — proxy to an ephemeral branch of the real Neon project.
# Not an offline path: needs NEON_API_KEY, NEON_PROJECT_ID and network access.
# ---------------------------------------------------------------------------

.PHONY: neon-local-up neon-local-down

neon-local-up:  ## Start the Neon Local proxy on :5434 (ephemeral cloud branch)
	docker compose --profile neon-local up -d neon-local
	@echo "Proxy on :5434. Point DATABASE_URL at it, then: make db-migrate"

neon-local-down:  ## Stop the proxy (deletes the ephemeral branch unless DELETE_BRANCH=false)
	docker compose --profile neon-local down neon-local
