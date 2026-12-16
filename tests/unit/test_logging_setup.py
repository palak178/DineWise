"""Structured logging, and the promise that no secret reaches a log line.

The scrubbing test is the one that matters. A key leaks into logs far more often as an
incidental field on an exception than as a message someone wrote, so the formatter has to
scrub the rendered message, every extra, and the formatted traceback - and all three are
asserted separately, because covering one proves nothing about the others.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from dinewise.logging_setup import JsonFormatter, configure_logging, reset_logging

SECRET = "gsk_abcdefghijklmnopqrstuvwxyz0123456789"
DSN = "postgresql://dinewise:hunter2@ep-example-123.eu-central-1.aws.neon.tech/neondb"


def _record(message: str, **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord(
        name="dinewise.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def _formatted(message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(JsonFormatter().format(_record(message, **extra)))
    return payload


class TestTheShape:
    def test_each_line_is_one_json_object(self) -> None:
        """Railway aggregates stdout. A traceback interleaved across twelve lines of plain text
        is unsearchable; one object per event can be filtered by run id."""
        payload = _formatted("hello")
        assert payload["message"] == "hello"
        assert payload["level"] == "INFO"
        assert payload["logger"] == "dinewise.test"
        assert payload["at"].endswith("+00:00")

    @pytest.mark.parametrize("key", ["run_id", "trace_id", "request_id", "node", "step"])
    def test_correlation_ids_are_promoted_to_top_level(self, key: str) -> None:
        """A log that cannot be tied to the run it describes is an anecdote. These are the keys
        a log aggregator filters on, so they must not be buried inside `extra`."""
        payload = _formatted("hello", **{key: "value"})
        assert payload[key] == "value"
        assert "extra" not in payload or key not in payload["extra"]

    def test_other_extras_are_kept_under_extra(self) -> None:
        payload = _formatted("hello", elapsed_ms=42, path="/api/plan")
        assert payload["extra"] == {"elapsed_ms": 42, "path": "/api/plan"}

    def test_logging_internals_do_not_leak_into_the_output(self) -> None:
        """`logging` puts two dozen attributes on every record. Emitting them all would bury
        the three fields anyone reads."""
        payload = _formatted("hello", run_id="run_1")
        assert set(payload) <= {"at", "level", "logger", "message", "run_id", "extra"}


class TestNothingSecretIsWritten:
    def test_a_key_in_the_message_is_scrubbed(self) -> None:
        payload = _formatted(f"calling with {SECRET}")
        assert SECRET not in json.dumps(payload)

    def test_a_key_in_an_extra_is_scrubbed(self) -> None:
        """The common case: not a message someone wrote, but a field attached to an error."""
        payload = _formatted("auth failed", api_key=SECRET)
        assert SECRET not in json.dumps(payload)

    def test_a_connection_string_in_a_traceback_is_scrubbed(self) -> None:
        """asyncpg puts the DSN in its own exception text, so the traceback is the likeliest
        place a live database credential ends up in a log."""
        try:
            raise RuntimeError(f"could not connect to {DSN}")
        except RuntimeError:
            import sys

            record = _record("database error")
            record.exc_info = sys.exc_info()
        payload = json.loads(JsonFormatter().format(record))
        assert "exception" in payload
        assert "hunter2" not in json.dumps(payload)

    def test_the_scrubber_is_the_trace_recorder_s_own(self) -> None:
        """Deliberately shared rather than reimplemented: two redaction lists drift, and the
        one that drifts is the one that leaks."""
        from dinewise.logging_setup import scrub_text as logging_scrub
        from dinewise.trace.recorder import scrub_text as recorder_scrub

        assert logging_scrub is recorder_scrub


class TestConfiguration:
    def test_configuring_twice_does_not_double_every_line(self) -> None:
        """Several entry points import each other. Two handlers on the root logger means every
        line twice, which is the kind of thing nobody notices until a log bill arrives."""
        reset_logging()
        try:
            configure_logging(json_logs=True)
            configure_logging(json_logs=True)
            assert len(logging.getLogger().handlers) == 1
        finally:
            reset_logging()

    def test_noisy_libraries_are_quietened(self) -> None:
        """One planning run makes dozens of HTTP calls. At INFO, httpx buries the five lines
        that describe what the agent actually decided."""
        reset_logging()
        try:
            configure_logging(level=logging.INFO, json_logs=True)
            assert logging.getLogger("httpx").level >= logging.WARNING
            assert logging.getLogger("litellm").level >= logging.WARNING
        finally:
            reset_logging()
