"""The ASGI application.

Three cross-cutting concerns live here rather than in the routes, because each has to apply
to every request or it does not apply at all:

1. **Structured logs keyed by `trace_id`.** Every log line a request produces carries the same
   id as the trace it belongs to, so a log and a trace can be read together. This is what
   makes an error report from the deployed service actionable rather than a timestamp.
2. **A body-size cap applied before parsing.** Pydantic would reject an oversized request
   anyway, but only after reading and parsing it.
3. **No secret ever reaches a response.** Unhandled exceptions are logged in full and answered
   with a generic message plus the trace id, because a stack trace in an HTTP response is the
   usual way a connection string gets published.

`lifespan` disposes the engine on shutdown. Without it, Railway's SIGTERM leaves asyncpg
connections open and the next deploy starts while the old pool is still holding them.
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from dinewise.api.limits import MAX_BODY_BYTES
from dinewise.api.routes import router
from dinewise.config import get_settings
from dinewise.db.engine import dispose_engine
from dinewise.llm.router import load_routing_config
from dinewise.logging_setup import configure_logging

logger = logging.getLogger(__name__)

__all__ = ["app", "create_app"]

REQUEST_ID_HEADER = "X-Request-ID"
TRACE_ID_HEADER = "X-Trace-ID"


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Configure logging on startup; dispose the connection pool on shutdown.

    The routing config is parsed here, at boot, and the failure is deliberately fatal.

    It used to be parsed inside the first model call of every run, which meant a server whose
    code and `config/models.yaml` had drifted apart started cleanly, passed its health check,
    accepted requests, and then failed **every single run** on a `ValidationError`. That is
    what a real user hit: a server running code from before `provider_timeout_floor_s` was
    added to `RoutingConfig`, reading a config file that had it, and `extra="forbid"` doing
    exactly its job at the worst possible moment - once per request, in the one place nobody
    was looking. `extra="forbid"` is right and stays; what was wrong was *when* it fired.

    So a mismatch now refuses to start, which is the only honest reading of it: a process that
    cannot route a model call cannot serve this API, and a process that reports itself healthy
    while unable to answer anything is worse than one that is plainly down.
    """
    configure_logging()
    settings = get_settings()
    routing = load_routing_config()
    logger.info(
        "api starting",
        extra={
            "environment": settings.environment.value,
            "version": settings.version,
            "llm_configured": settings.llm_configured,
            "database": settings.masked_database_url(),
            "routing_steps": len(routing.steps),
        },
    )
    try:
        yield
    finally:
        await dispose_engine()
        logger.info("api stopped")


def create_app() -> FastAPI:
    """Build the application. A factory so tests get a clean instance per module."""
    settings = get_settings()
    app = FastAPI(
        title="DineWise",
        version=settings.version,
        summary="Group restaurant planning for San Francisco, with its reasoning shown.",
        description=(
            "Answers a preset questionnaire by retrieving over a local restaurant knowledge "
            "base first, escalating to live web search only to close specific named gaps, and "
            "refusing to assert an allergen fact it cannot support with a first-party quote."
        ),
        lifespan=lifespan,
    )

    # Permissive CORS: the UI is a separate Railway service on a different origin, and there
    # is no auth and no cookie to protect - every endpoint is either public data or a run the
    # caller just created. If auth is ever added this must be narrowed in the same commit.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _observability(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Assign ids, cap the body, time the request, and never leak an exception body."""
        request_id = request.headers.get(REQUEST_ID_HEADER) or f"req_{uuid.uuid4().hex[:12]}"
        request.state.request_id = request_id

        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return _problem(
                status.HTTP_413_CONTENT_TOO_LARGE,
                f"request body exceeds {MAX_BODY_BYTES} bytes",
                request_id,
            )

        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            # Logged with the traceback, answered without it. A stack trace in a response body
            # is the ordinary way a connection string becomes public.
            logger.exception(
                "unhandled error", extra={"request_id": request_id, "path": request.url.path}
            )
            return _problem(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "internal error; the request id below will appear in the server logs",
                request_id,
            )

        elapsed_ms = int((time.monotonic() - started) * 1000)
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "elapsed_ms": elapsed_ms,
            },
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        """422 with the field errors, and nothing else.

        FastAPI's default includes the submitted input in the response. For this API that
        input is a questionnaire - a person's dietary needs - and echoing it back into a log
        aggregator is a disclosure nobody asked for.
        """
        request_id = getattr(request.state, "request_id", "unknown")
        fields = [
            {"field": ".".join(str(p) for p in err.get("loc", ())), "problem": err.get("msg", "")}
            for err in exc.errors()
        ]
        logger.info(
            "request rejected",
            extra={"request_id": request_id, "fields": [f["field"] for f in fields]},
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "detail": "request did not match the contract",
                "errors": fields,
                "request_id": request_id,
            },
        )

    app.include_router(router)

    @app.get("/", include_in_schema=False)
    async def _root() -> dict[str, Any]:
        return {
            "service": "dinewise",
            "version": settings.version,
            "docs": "/docs",
            "health": "/api/health",
        }

    return app


def _problem(code: int, detail: str, request_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=code,
        content={"detail": detail, "request_id": request_id},
        headers={REQUEST_ID_HEADER: request_id},
    )


app = create_app()
