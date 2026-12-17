# Deployment

Two containers from one repository — a FastAPI service and a Streamlit UI — on Railway, with
PostgreSQL on Neon. The same two images run locally under Compose against the pgvector
container, so the only difference between a laptop and production is a connection string.

**What has actually been executed is recorded in `VERIFICATION_STATUS.md`, not here.** At the
time of writing, no image in this document has been built: the development sandbox denies the
Docker control socket (blocker 3) and cannot run a local PostgreSQL either (blocker 4). The
configuration is statically validated by `tests/unit/test_infra_config.py` and built for real
by the `images` job in `.github/workflows/ci.yml`, which is the only place a build happens
until someone runs `make docker-build` outside the sandbox.

---

## 1. The shape of it

| Piece | Where it runs | Built from |
|---|---|---|
| `api` — FastAPI on uvicorn | Railway service | `Dockerfile.api`, configured by `railway.toml` |
| `ui` — Streamlit | Railway service | `Dockerfile.ui`, configured by `railway.ui.toml` |
| both, in one container | single-port hosts | `Dockerfile` + `docker/entrypoint.sh` — see §7 |
| PostgreSQL 16 + pgvector | Neon | — |
| PostgreSQL 16 + pgvector (local) | Compose service `db` | `pgvector/pgvector:pg16` |

The UI talks to the API over HTTP and to nothing else — no database connection, no agent
calls — because the brief requires inputs to pass through "a backend you build". That is why the
UI image ships neither `migrations/` nor a model routing table: it has no use for either, and
an image that cannot migrate cannot migrate production by accident.

### Why two config files rather than one

Railway's config-as-code schema
(<https://backboard.railway.app/railway.schema.json>, fetched 2026-12-15) defines exactly
three top-level keys: `build`, `deploy` and `environments`. **It has no concept of
services.** A `[services.api]` table would not be rejected — it would be ignored, the
`dockerfilePath` would never apply, and Railway would fall back to Nixpacks and build
something that is not this application. So each service gets its own file, and the service
points at it:

| Service | Root directory | Config-as-code path |
|---|---|---|
| `api` | `/` | `railway.toml` (Railway's default; nothing to set) |
| `ui` | `/` | `railway.ui.toml` (Settings → Config-as-code) |

`tests/unit/test_infra_config.py` asserts every key in both files against the schema's key
set, because a key Railway ignores silently is worse than one it rejects.

---

## 2. Environment variables

Railway's schema has no key for environment variables — deliberately, since config-as-code is
committed and most of these are secrets. They are set per service in the dashboard
(Variables), or with `railway variables --set`.

Every name below exists in `.env.example` or `src/dinewise/config.py`, except where the table
says otherwise. Nothing here is invented: if a variable is not in one of those two files, it
is marked as belonging to the platform or to a third-party library, with its source named.

### `api` service

| Variable | Secret | Required | Default if unset | Notes |
|---|---|---|---|---|
| `DATABASE_URL` | **yes** | **yes** | local Docker URL — wrong in production | The Neon connection string, pasted from the console as-is. `postgres://`, `postgresql://` and `postgresql+asyncpg://` are all accepted; `config.py` normalises the driver. Prefer the **direct** endpoint over `-pooler`: SQLAlchemy already pools, and double pooling buys nothing. If the pooled endpoint is used anyway, `config.py` detects `-pooler` and disables prepared statements for it. |
| `ANTHROPIC_API_KEY` | **yes** | one provider key | none | Any one provider is enough; routing is provider-agnostic via LiteLLM. `/api/health` reports whether any is configured. |
| `OPENAI_API_KEY` | **yes** | alternative | none | |
| `GEMINI_API_KEY` | **yes** | alternative | none | |
| `AZURE_API_KEY` | **yes** | alternative | none | In `config.py` only, not `.env.example`. |
| `ENVIRONMENT` | no | recommended | `local` | Set to `production`. Only affects the `application_name` PostgreSQL sees and anything that branches on it; it does **not** switch TLS on — that is decided by the hostname. |
| `TAVILY_API_KEY` | **yes** | no | none | Without it web search falls back to keyless DuckDuckGo: degraded, not unavailable, and the degradation is recorded in the trace. |
| `GOOGLE_PLACES_API_KEY` | **yes** | no | none | Live verification only. Places values are never written to the KB. |
| `DB_POOL_SIZE` | no | no | `5` | |
| `DB_MAX_OVERFLOW` | no | no | `5` | |
| `DB_POOL_TIMEOUT_S` | no | no | `10` | |
| `DB_POOL_RECYCLE_S` | no | no | `1500` | Below Neon's idle timeout on purpose, so the pool never hands out a connection the server has already dropped. Raise it only if you know Neon's timeout. |
| `DB_ECHO` | no | no | `false` | Leave off. It logs every statement, including parameters. |
| `WEB_SEARCH_MAX_CALLS` | no | no | `6` | Per-run budget. |
| `WEB_FETCH_MAX_CALLS` | no | no | `8` | Per-run budget. |
| `WEB_TIMEOUT_S` | no | no | `20` | |
| `LLM_REQUEST_TIMEOUT_S` | no | no | `60` | |
| `MODEL_CONFIG_PATH` | no | no | `config/models.yaml` | The file is in the image at that relative path, and `WORKDIR` is `/app`. Do not set this. |
| `CRAWL_USER_AGENT`, `CRAWL_DELAY_S`, `CRAWL_TIMEOUT_S`, `CRAWL_MAX_BYTES` | no | no | see `config.py` | Ingest only. The API does not crawl. |
| `CASSETTE_MODE` | no | no | `replay` | Evals only. |
| `CASSETTE_DIR` | no | no | `evals/cassettes` | **Not in the API image** — `evals/` is excluded. Irrelevant in production. |
| `PORT` | no | — | `8000` (from the image) | **Supplied by Railway.** Not a DineWise variable; do not set it by hand. The start command reads `${PORT:-8000}` and binds `0.0.0.0`. |

### `ui` service

| Variable | Secret | Required | Default if unset | Notes |
|---|---|---|---|---|
| `DINEWISE_API_BASE_URL` | no | **yes** | `http://localhost:8000` — wrong in production | The API service's public URL, e.g. `https://dinewise-api.up.railway.app`. Declared in `ui/config.py` (`ENV_API_BASE_URL`), which is the UI process's single reader of the environment. Railway can supply it as a reference variable so it tracks the API's domain: `${{api.RAILWAY_PUBLIC_DOMAIN}}` with an `https://` prefix. |
| `DINEWISE_UI_FIXTURES` | no | no | unset = off | **Leave unset in production.** It renders recorded fixtures instead of live results; a screenshot of it would look like a live run. |
| `PORT` | no | — | `8501` (from the image) | Supplied by Railway. |

> **Resolved, and worth recording because it was a real bug.** `docker-compose.yml`
> originally set `BACKEND_URL` for the `ui` service while `ui/config.py` read
> `DINEWISE_API_BASE_URL`, and nothing read `BACKEND_URL`. Under Compose the UI fell back to
> `http://localhost:8000`, which inside the UI container is the UI container itself — so the
> UI would have failed to reach the API while looking correctly configured. Two workstreams
> each picked a reasonable name and neither was wrong on its own; it only surfaced when the
> deployment inventory was checked against what the code actually reads. Settled on the
> namespaced `DINEWISE_API_BASE_URL`, since an unprefixed `BACKEND_URL` is the kind of name
> that collides in a shared environment.

### Set inside the images — do not set in the dashboard

`PYTHONDONTWRITEBYTECODE`, `PYTHONUNBUFFERED`, `VIRTUAL_ENV`, `PATH`,
`STREAMLIT_SERVER_HEADLESS`, `STREAMLIT_BROWSER_GATHER_USAGE_STATS`, and:

- **`FASTEMBED_CACHE_PATH=/opt/fastembed`** (API image only). A FastEmbed variable, not a
  DineWise one — `fastembed/common/utils.py::define_cache_dir` reads it. It points at the
  pre-downloaded `BAAI/bge-small-en-v1.5` weights baked into the image. It is honoured
  **only when `cache_dir` is left as `None`**, so whatever loads `TextEmbedding` must not
  pass an explicit `cache_dir`; doing so would send it looking in an empty directory and
  re-download 130MB on the first request of every container. A note for WS-7.

---

## 3. First deploy

1. **Neon.** Create the project and a database. Copy the direct (non-pooler) connection
   string.
2. **Railway project**, two services, both from this repository, both with root directory
   `/`:
   - `api` — nothing to configure; it picks up `railway.toml`.
   - `ui` — set Config-as-code to `railway.ui.toml`.
3. **Variables** per the tables above. The API needs `DATABASE_URL` and one provider key
   before it will be useful; the UI needs `DINEWISE_API_BASE_URL`.
4. **Generate a domain** for each service.
5. **Deploy the API first.** Its pre-deploy command is `alembic upgrade head`, run inside the
   image that is about to serve traffic, before it serves any: a failed migration fails the
   deploy and leaves the previous revision running, instead of putting a new revision live
   against a schema it cannot use. `upgrade head` is idempotent, so a retried deploy is safe.
6. **Load the knowledge base.** The migration creates the schema; it does not populate it.
   Either run `make kb` against the Neon URL from a machine with network access, or load the
   committed snapshot with `make db-seed`. An empty KB is not a deployment failure and the
   API will start happily — it will simply have nothing to retrieve.
7. **Check it.** `curl https://<api-domain>/api/health`, then walk the canonical case through
   the UI.

### Rollback

Redeploy the previous deployment from the Railway dashboard. Schema changes are the
exception: a migration that dropped a column is not undone by redeploying the old image, so
an irreversible migration needs its own plan. `alembic downgrade` is exercised both ways on
every CI run (`migrations` job) precisely so that this path is not first tried in anger.

---

## 4. Running the images locally

```bash
make docker-build     # build both images, start nothing
make docker-up        # db + api + ui, waiting on the database healthcheck
make docker-down      # stop and remove the containers, keep the data volume
```

The API lands on <http://localhost:8000> and the UI on <http://localhost:8501>. Host ports
5433 (local `db`), 5434 (`neon-local` proxy), 8000 and 8501 are this project's; the Compose
file explains each choice and a unit test stops a fifth service quietly taking one.

Inside Compose the API reaches the database as `db:5432`, not `localhost:5433` — the
published port exists for the host alone.

---

## 5. Image decisions worth knowing

**Multi-stage, `python:3.12-slim`.** The builder owns `uv`, the resolver's scratch space and
the model download. The runtime stage receives the finished virtualenv from `/opt/venv`, the
model cache, and only the files the process reads. `uv` itself never ships.

**Why `/opt/venv` and not `uv pip install --system`.** One `COPY --from` moves the whole
dependency set; the path is identical in both stages so console-script shebangs stay valid;
and the system interpreter stays clean, so a stray `pip install` inside a running container
cannot half-upgrade a dependency the process is mid-flight on.

**Layer caching.** The dependency install is driven by `pyproject.toml` alone
(`uv pip install -r pyproject.toml`, which reads `[project.dependencies]`), so editing source
never re-resolves. There is no `uv.lock` in this repo; when one is committed, that line
should become `uv sync --frozen --no-dev --no-install-project`. It is not written as an
`if [ -f uv.lock ]` conditional today because that branch could not be executed here, and an
untested branch in the one file that cannot be built locally is worse than a comment.

**The embedding model is baked in.** FastEmbed downloads `BAAI/bge-small-en-v1.5` (~130MB)
on first use. Pre-downloading costs ~130MB of image and a network-dependent build; in
exchange, cold start does not include a HuggingFace download, the first request after a
scale-from-zero is not tens of seconds slower than the rest, the deployed image cannot be
broken by a hub outage, and the weights are a known set rather than whatever the hub serves
that day. Cold start is a measured acceptance criterion, which settles it. The model name is
read from `dinewise.config.EMBEDDING_MODEL` during the build rather than repeated in the
Dockerfile, so the weights in the image cannot be for a different model than the code asks
for. The UI image does not carry them: it never embeds anything.

**Non-root.** Both images create `app` (uid 10001) and drop to it after the last `COPY`. A
test asserts nothing is copied afterwards, since a `COPY` after `USER` lands owned by the
wrong user.

**No secrets in either image.** `.dockerignore` excludes `.env`, `.env.*`, `*.pem` and
`*.key`; neither Dockerfile uses `COPY . .`, so the ignore file is not the only thing
standing between a developer's `.env` and a published image. CI asserts no dotenv file
exists inside either built image.

**Sleep.** The API sets `sleepApplication = false` — a sleeping container pays the uvicorn
boot plus the first ONNX model load on whichever request wakes it, and cold start is measured.
The UI may sleep: there is no model to load, and a returning visitor loses only page state.

---

## 6. CI

`.github/workflows/ci.yml`, on push and pull request. Every job runs the same `make` targets
a developer runs locally, so green means `make check` passes rather than meaning "CI's own
idea of the checks passes". Nothing in it needs a secret.

| Job | What it proves |
|---|---|
| `lint` | `ruff check` and `ruff format --check` over `src tests evals scripts` |
| `types` | `mypy --strict` |
| `test` | `pytest tests/unit`, no database, no key, no network |
| `migrations` | `alembic upgrade head` against a real `pgvector/pgvector:pg16` service container, then `make db-check`, then a `downgrade base` / `upgrade head` round trip |
| `images` | Both images actually build; each runs as `app`; neither contains a dotenv file; the API image carries the model cache and can import the package; the UI image carries neither `migrations/` nor the model |

The last two exist because of blockers 3 and 4: the development sandbox can run neither
Docker nor PostgreSQL, so CI is the only place the migration meets a server and the only
place the images are ever built.

`.github/workflows/eval.yml` is `workflow_dispatch` only. The judge-backed suite makes real
model calls, and a per-commit judge bill is a bad reason to stop running evals. With no
`ANTHROPIC_API_KEY` secret configured it skips every step and stays green, with a notice
saying so — a red cross would imply something about the code, which a missing key does not.

---

## 7. One container, for hosts that expose one port

Railway runs two services happily. Hugging Face Spaces and Render's free tier expose a single
port, and Streamlit Community Cloud runs a Streamlit script and nothing else — so none of them
can host a separate FastAPI service.

Putting the agents in the UI would solve that and is not an option: the brief requires the
questionnaire to reach them "through a backend you build", and the UI is deliberately a thin
HTTP client (`ui/config.py`). So `Dockerfile` builds both into one image, uvicorn binds
loopback, and only Streamlit is published.

```
host :7860  ──▶  streamlit (ui/app.py)  ──HTTP──▶  127.0.0.1:8000 uvicorn  ──▶  Neon
```

`docker/entrypoint.sh` starts the API, waits for `/api/health` to answer 200, then starts the
UI, and brings the container down if either process exits — a UI served over a dead backend
reports healthy and fails every request. The wait loop is polled rather than `wait -n`, which
is absent from dash, the `/bin/sh` of the base image.

### Deploying to Hugging Face Spaces

1. Create a Space with the **Docker** SDK. Its own `README.md` front matter sets the port:

   ```yaml
   ---
   title: DineWise
   sdk: docker
   app_port: 7860
   ---
   ```

2. Add the secrets in Space settings — never in the repository:
   `DATABASE_URL` (the Neon **direct** endpoint, not `-pooler`), whichever model keys the
   active profile needs, `MODEL_PROFILE`, and `TAVILY_API_KEY` if live search should run.
3. The database is migrated and seeded from a laptop — `make db-migrate && make db-seed`
   against the Neon URL — not by the container. An image that migrates on boot migrates
   production on every restart, and a failed migration then takes the app down with it.
4. Check `/_stcore/health` and walk the canonical case before the link goes anywhere.

### Region, and why it is not a detail

Neon sits in `us-east-1`. A query from a laptop in India measured a **307 ms median** against
Neon versus **0.3 ms** against local Docker. Each request issues several queries, so a service
deployed far from the database turns a 20-second answer into a minute. Put the host in a US
region.

### Keeping a reviewer's visit off a paid account

The deployed instance runs on the free-tier providers, not on the Bedrock profile used for the
eval runs. Measured cost per request on Bedrock was a $0.1167 median and $0.4167 at the worst
case of 47, which is cheap per run and unbounded per visitor. Two controls belong in front of
a public link: a per-day cap on runs, and an honest banner when it is spent — the recorded
replay is a legitimate fallback *only* if it says it is one. A reviewer who is shown recorded
data without being told will reasonably conclude nothing runs at all.
