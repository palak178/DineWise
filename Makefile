.DEFAULT_GOAL := help
PY := .venv/bin/python
PYTEST := .venv/bin/pytest
SHELL := /bin/bash

.PHONY: help install check lint type test test-all db-up db-down db-check db-migrate \
        db-revision db-seed db-dump kb kb-stats kb-refresh eval eval-retrieval \
        eval-deterministic eval-regression judge-calibration check-llm smoke api ui fmt

help:  ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

install:  ## Create the venv and install everything
	uv venv --python 3.12
	uv pip install -e ".[dev]"

fmt:  ## Format
	.venv/bin/ruff format src tests evals scripts
	.venv/bin/ruff check --fix src tests evals scripts

lint:  ## Lint
	.venv/bin/ruff check src tests evals scripts
	.venv/bin/ruff format --check src tests evals scripts

type:  ## Type-check
	.venv/bin/mypy

test:  ## Run tests that need no database, no API key and no network
	$(PYTEST) -m "not needs_db and not needs_llm and not needs_network"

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

kb-refresh:  ## Re-crawl only fields whose per-field TTL has expired
	$(PY) -m dinewise.kb.refresh

kb-sample:  ## Export the deliverable KB sample (strips non-redistributable values)
	$(PY) -m dinewise.kb.export_sample

# ---------------------------------------------------------------------------
# Evals
# ---------------------------------------------------------------------------

eval-retrieval:  ## Retrieval metrics only: recall@10 and constraint-violation rate
	$(PY) -m evals.run_eval --retrieval-only

eval-deterministic:  ## Hard rules only. Must be green before spending anything on a judge.
	$(PY) -m evals.run_eval --deterministic-only

eval:  ## Full suite -> EVAL_RESULTS.md
	$(PY) -m evals.run_eval

eval-regression:  ## Re-run only the cases derived from previously-found failures
	$(PY) -m evals.run_eval --regression-only

judge-calibration:  ## Cohen's kappa against human labels + known-bad control set
	$(PY) -m evals.graders.calibration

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
	.venv/bin/streamlit run ui/app.py --server.port 8501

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
