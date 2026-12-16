# syntax=docker/dockerfile:1

# DineWise, API and UI in one container.
#
# For single-container hosts that expose one port (Hugging Face Spaces, Render free tier).
# `Dockerfile.api` and `Dockerfile.ui` remain the two-service deployment and are what
# docker-compose.yml uses; this exists because a Streamlit-only host cannot run a separate
# backend, and putting agent logic in the UI would break the brief's backend requirement.
#
# The build stage is the one from Dockerfile.api, including the baked embedding model: the
# API embeds queries, so cold start would otherwise include a ~130MB download.

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.0 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
RUN uv venv /opt/venv

COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install -r pyproject.toml

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --no-deps .

ENV FASTEMBED_CACHE_PATH=/opt/fastembed
RUN python -c "\
from dinewise.config import EMBEDDING_MODEL; \
from fastembed import TextEmbedding; \
TextEmbedding(EMBEDDING_MODEL); \
print('cached', EMBEDDING_MODEL)"


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    FASTEMBED_CACHE_PATH=/opt/fastembed \
    PYTHONPATH=/app \
    PORT=7860 \
    API_PORT=8000 \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false

# uid 1000: Hugging Face Spaces expects it and mounts a writable home for that user.
RUN useradd --create-home --uid 1000 --shell /bin/sh app

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
# Owned by app: FastEmbed locks inside its cache when loading a model.
COPY --from=builder --chown=1000:1000 /opt/fastembed /opt/fastembed

COPY --chown=1000:1000 config ./config
COPY --chown=1000:1000 migrations ./migrations
COPY --chown=1000:1000 alembic.ini ./alembic.ini
COPY --chown=1000:1000 ui ./ui
COPY --chown=1000:1000 docker/entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh

# The UI reaches the API over loopback. Set here rather than in the entrypoint so it is
# visible in `docker inspect` and overridable at deploy time.
ENV DINEWISE_API_BASE_URL=http://127.0.0.1:8000

USER app
EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, sys, urllib.request; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '7860') + '/_stcore/health', timeout=4).status == 200 else 1)"

CMD ["./entrypoint.sh"]
