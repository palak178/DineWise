"""Structured logging, configured once per process.

JSON lines in a deployed environment, readable text locally. The deployed format is not
decoration: Railway aggregates stdout, and a traceback interleaved across twelve lines of
plain text is unsearchable, whereas one JSON object per event can be filtered by `run_id`.

Two properties this module exists to guarantee:

**Every log line can be joined to a trace.** `run_id` and `trace_id` pass through as extras and
are promoted to top-level keys, so the log aggregator and the committed trace JSONL can be read
side by side. A log that cannot be tied to the run it describes is an anecdote.

**No secret reaches a log line.** `trace.recorder.scrub_text` already exists to keep keys and
connection strings out of the trace, and it is reused here rather than reimplemented - a second
redaction list would drift, and the one that drifts is the one that leaks. Scrubbing is applied
to the rendered message and to every extra, because the most common way a key gets logged is as
an incidental field on an exception, not as a message someone wrote.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
from typing import Any, Final

from dinewise.trace.recorder import scrub, scrub_text

__all__ = ["JsonFormatter", "configure_logging"]

_CONFIGURED: list[bool] = []

#: Attributes `logging` puts on every record. Anything else was passed as an `extra` by us and
#: belongs in the output; listing the built-ins is the only way to tell the two apart.
_RESERVED: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

#: Promoted to top-level keys so a log aggregator can filter on them without parsing `extra`.
_PROMOTED: Final[tuple[str, ...]] = ("run_id", "trace_id", "request_id", "node", "step")

#: Libraries that log at INFO on every HTTP call. Left at WARNING so one planning run does not
#: bury its own five interesting lines under a hundred of httpx's.
_NOISY: Final[dict[str, int]] = {
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "LiteLLM": logging.WARNING,
    "litellm": logging.WARNING,
    "openai": logging.WARNING,
    "urllib3": logging.WARNING,
    "asyncio": logging.WARNING,
    "sqlalchemy.engine": logging.WARNING,
    "fastembed": logging.WARNING,
}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, scrubbed."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "at": dt.datetime.fromtimestamp(record.created, tz=dt.UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_text(record.getMessage()),
        }

        for key in _PROMOTED:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = scrub(value)

        # Scrubbed as one mapping, not value by value: `scrub` redacts by *key name* as well as
        # by value shape, and `{k: scrub(v)}` silently throws the key-name half away - so an
        # `api_key` extra holding a value no pattern matches would have been written in full.
        extras = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _RESERVED and key not in _PROMOTED and not key.startswith("_")
        }
        if extras:
            payload["extra"] = scrub(extras)

        if record.exc_info:
            # The traceback is wanted in logs and never in a response body; `main.py` is what
            # keeps the two apart. Scrubbed, because a connection string often appears inside
            # an asyncpg traceback rather than in anything we wrote.
            payload["exception"] = scrub_text(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Human-readable local format, scrubbed the same way.

    Scrubbing locally too, rather than only in production: a terminal is where a key is most
    likely to be pasted into a bug report or a screenshot.
    """

    def __init__(self) -> None:
        super().__init__(fmt="%(levelname)-8s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return scrub_text(super().format(record))


def configure_logging(*, level: int | None = None, json_logs: bool | None = None) -> None:
    """Install the handler. Idempotent, so importing twice does not double every line.

    Reads `LOG_LEVEL` and `LOG_JSON` from the environment rather than from `Settings`, because
    this runs before settings are loaded in some entry points and a logging setup that depends
    on configuration cannot report a configuration error.
    """
    if _CONFIGURED:
        return

    resolved_level = level if level is not None else _level_from_env()
    use_json = json_logs if json_logs is not None else _json_from_env()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if use_json else TextFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(resolved_level)

    for name, noisy_level in _NOISY.items():
        logging.getLogger(name).setLevel(max(noisy_level, resolved_level))

    _CONFIGURED.append(True)


def reset_logging() -> None:
    """For tests that need to reconfigure. Not used in production code."""
    _CONFIGURED.clear()


def _level_from_env() -> int:
    raw = os.environ.get("LOG_LEVEL", "INFO").upper()
    return getattr(logging, raw, logging.INFO) if raw.isalpha() else logging.INFO


def _json_from_env() -> bool:
    raw = os.environ.get("LOG_JSON")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    # Default by environment: a deployed process is being aggregated, a local one is being read.
    return os.environ.get("ENVIRONMENT", "local").lower() not in {"local", "test"}
