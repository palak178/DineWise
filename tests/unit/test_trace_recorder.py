"""Recorder tests.

No database is touched: every database interaction goes through a session double, one of which
fails on purpose. There is no reachable PostgreSQL in this environment, and a trace recorder
whose degradation path has only been reasoned about is exactly the kind of thing that fails
the first time it matters.

What is asserted here is the property, not the library: that `?since=N` paging cannot have a
hole in it, that a step cannot die without closing, that a planted key cannot reach a
committed file, and that losing the database loses nothing but the database.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from dinewise.schemas import (
    DecisionEvent,
    DegradationEvent,
    ErrorEvent,
    EventKind,
    ModelCallEvent,
    RunEndEvent,
    RunStartEvent,
    StepEndEvent,
    StepStartEvent,
    ToolCallEvent,
)
from dinewise.trace.recorder import (
    REDACTED,
    TraceRecorder,
    digest_value,
    hash_text,
    scrub,
    scrub_text,
)

PLANTED_KEY = "sk-ant-api03-FAKEKEYPLANTEDBYTESTS0000000000000000"
"""A fake key, shaped like a real one. If this string ever appears in a recorded event or in
the JSONL file, the redaction layer is broken and traces cannot be committed."""

PLANTED_DSN = "postgresql://dinewise:hunter2@db.example.com:5432/dinewise"

WALL = dt.datetime(2026, 6, 1, 18, 30, tzinfo=dt.UTC)


class FakeClock:
    """A monotonic clock and a wall clock a test can drive, so no test ever sleeps."""

    def __init__(self, *, wall: dt.datetime = WALL, start: float = 100.0) -> None:
        self.wall = wall
        self.t = start

    def monotonic(self) -> float:
        return self.t

    def now(self) -> dt.datetime:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.t += seconds


class RecordingSession:
    """Session double that accepts writes and remembers them."""

    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.flushes = 0

    def add_all(self, rows: Any) -> None:
        self.rows.extend(rows)

    async def flush(self) -> None:
        self.flushes += 1

    async def rollback(self) -> None:  # pragma: no cover - not reached on the happy path
        raise AssertionError("rollback must not be called when the write succeeded")


class FailingSession:
    """Session double standing in for an unreachable database.

    `rollback` fails too: the recorder must survive a session that is broken in both
    directions, which is what an exhausted connection pool actually looks like.
    """

    def __init__(self) -> None:
        self.rows: list[Any] = []
        self.rollbacks = 0

    def add_all(self, rows: Any) -> None:
        self.rows.extend(rows)

    async def flush(self) -> None:
        raise RuntimeError("connection refused: no PostgreSQL here")

    async def rollback(self) -> None:
        self.rollbacks += 1
        raise RuntimeError("rollback failed too")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def recorder(tmp_path: Path, clock: FakeClock, request: pytest.FixtureRequest) -> TraceRecorder:
    """A recorder writing its JSONL under `tmp_path`, never under `data/traces/`."""
    return TraceRecorder(
        run_id=f"run_{request.node.name}",
        trace_id=f"tr_{request.node.name}",
        trace_dir=tmp_path / "traces",
        now=clock.now,
        monotonic=clock.monotonic,
    )


def emit_all_nine(rec: TraceRecorder) -> None:
    """Emit one of every kind in the frozen union, interleaved rather than grouped."""
    rec.run_start("digest-abc")
    rec.step_start("retriever")
    rec.tool_call("kb_search", args={"q": "halal"}, result=["a", "b"])
    rec.model_call("claude-sonnet", purpose="planner", tokens_in=10, tokens_out=5, cost_usd=0.01)
    rec.decision("escalate_to_web", "yes", because="2 of 8 candidates have stale hours")
    rec.degradation("researcher", "Tavily timed out", "KB-only answer, stated as such")
    rec.error("researcher", "TimeoutError", "timed out after 20s", recovered=True)
    rec.step_end("retriever", summary="8 candidates")
    rec.run_end("degraded")


# ---------------------------------------------------------------------------
# 1 · Sequence numbers
# ---------------------------------------------------------------------------


class TestSequenceNumbers:
    """`?since=N` paging is only total-ordered and gap-free if one writer assigns the numbers.
    A duplicate or a hole makes the trace pane skip or repeat a step."""

    def test_sequence_is_gap_free_and_strictly_increasing_across_all_nine_kinds(
        self, recorder: TraceRecorder
    ) -> None:
        emit_all_nine(recorder)
        seqs = [event.seq for event in recorder.events]
        assert seqs == list(range(1, 10))

    def test_first_sequence_number_is_one(self, recorder: TraceRecorder) -> None:
        assert recorder.run_start("digest-abc").seq == 1

    def test_recorder_can_emit_every_kind_in_the_frozen_union(
        self, recorder: TraceRecorder
    ) -> None:
        """A recorder that cannot emit one of the nine kinds is a hole in a graded
        deliverable, and the hole would only show up as a missing row in the UI."""
        emit_all_nine(recorder)
        assert {event.kind for event in recorder.events} == set(EventKind)

    def test_every_event_carries_the_runs_trace_id(self, recorder: TraceRecorder) -> None:
        emit_all_nine(recorder)
        assert {event.trace_id for event in recorder.events} == {recorder.trace_id}

    def test_events_after_returns_the_tail_in_order(self, recorder: TraceRecorder) -> None:
        emit_all_nine(recorder)
        tail = recorder.events_after(6)
        assert [event.seq for event in tail] == [7, 8, 9]

    def test_events_after_the_last_seq_is_empty(self, recorder: TraceRecorder) -> None:
        emit_all_nine(recorder)
        assert recorder.events_after(recorder.last_seq) == ()


# ---------------------------------------------------------------------------
# 2 · Time
# ---------------------------------------------------------------------------


class TestTimestamps:
    """Conventions §7: timezone-aware only. A naive timestamp in a trace compares wrong across
    the DST boundary San Francisco observes, and every elapsed time in the pane is a
    subtraction of two of these."""

    def test_timestamps_are_timezone_aware_utc(self, recorder: TraceRecorder) -> None:
        event = recorder.run_start("digest-abc")
        assert event.at.tzinfo is not None
        assert event.at.utcoffset() == dt.timedelta(0)

    def test_a_naive_clock_is_rejected_rather_than_assumed_to_be_utc(self, tmp_path: Path) -> None:
        rec = TraceRecorder(
            run_id="run_naive",
            trace_id="tr_naive",
            trace_dir=tmp_path,
            now=lambda: dt.datetime(2026, 6, 1, 18, 30),  # deliberately naive
        )
        with pytest.raises(ValueError, match="timezone-aware"):
            rec.run_start("digest-abc")

    def test_a_naive_kb_snapshot_is_rejected(self, recorder: TraceRecorder) -> None:
        with pytest.raises(ValueError, match="kb_snapshot_at"):
            recorder.run_start(
                "digest-abc",
                kb_snapshot_at=dt.datetime(2026, 5, 30, 12, 0),  # deliberately naive
            )

    def test_a_rejected_timestamp_does_not_burn_a_sequence_number(self, tmp_path: Path) -> None:
        """A refused event must leave no hole behind. If the seq were consumed before the
        timestamp was validated, `?since=N` would wait forever for a number that will never
        be emitted, and the trace pane would stop rendering at the gap."""
        stamps = iter([dt.datetime(2026, 6, 1, 18, 30), WALL, WALL])  # first one naive
        rec = TraceRecorder(
            run_id="run_burn", trace_id="tr_burn", trace_dir=tmp_path, now=lambda: next(stamps)
        )
        with pytest.raises(ValueError, match="timezone-aware"):
            rec.run_start("digest-abc")
        assert rec.last_seq == 0
        assert rec.run_start("digest-abc").seq == 1
        assert rec.step_start("retriever").seq == 2

    def test_a_naive_kb_snapshot_does_not_burn_a_sequence_number(
        self, recorder: TraceRecorder
    ) -> None:
        with pytest.raises(ValueError, match="kb_snapshot_at"):
            recorder.run_start("digest-abc", kb_snapshot_at=dt.datetime(2026, 5, 30, 12, 0))
        assert recorder.run_start("digest-abc").seq == 1

    def test_a_non_utc_timestamp_is_normalised_to_utc(self, tmp_path: Path) -> None:
        pacific = dt.timezone(dt.timedelta(hours=-7))
        rec = TraceRecorder(
            run_id="run_tz",
            trace_id="tr_tz",
            trace_dir=tmp_path,
            now=lambda: dt.datetime(2026, 6, 1, 11, 30, tzinfo=pacific),
        )
        event = rec.run_start("digest-abc")
        assert event.at == dt.datetime(2026, 6, 1, 18, 30, tzinfo=dt.UTC)
        assert event.at.utcoffset() == dt.timedelta(0)

    def test_elapsed_time_comes_from_the_monotonic_clock_not_the_wall_clock(
        self, recorder: TraceRecorder, clock: FakeClock
    ) -> None:
        """The wall clock is frozen for the whole test; only the monotonic clock moves. A
        duration computed from wall time would therefore be zero."""
        with recorder.step("retriever"):
            clock.advance(1.5)
        end = recorder.events[-1]
        assert isinstance(end, StepEndEvent)
        assert end.duration_ms == 1500
        assert recorder.events[0].at == recorder.events[-1].at

    def test_run_end_duration_defaults_to_elapsed_monotonic_time(
        self, recorder: TraceRecorder, clock: FakeClock
    ) -> None:
        clock.advance(2.25)
        event = recorder.run_end("complete")
        assert event.duration_ms == 2250


# ---------------------------------------------------------------------------
# 3 · The step context manager
# ---------------------------------------------------------------------------


class TestStepContextManager:
    """A step that dies without a `step_end` leaves the UI spinning forever, so the
    exceptional path is the one that matters."""

    def test_step_brackets_the_body_with_start_and_end(self, recorder: TraceRecorder) -> None:
        with recorder.step("retriever", summary="8 candidates"):
            pass
        kinds = [event.kind for event in recorder.events]
        assert kinds == [EventKind.STEP_START, EventKind.STEP_END]
        end = recorder.events[-1]
        assert isinstance(end, StepEndEvent)
        assert end.label == "retriever"
        assert end.summary == "8 candidates"

    def test_a_raising_body_emits_an_error_and_a_step_end_and_reraises(
        self, recorder: TraceRecorder
    ) -> None:
        with pytest.raises(RuntimeError, match="overpass is down"), recorder.step("researcher"):
            raise RuntimeError("overpass is down")

        kinds = [event.kind for event in recorder.events]
        assert kinds == [EventKind.STEP_START, EventKind.ERROR, EventKind.STEP_END]

        error = recorder.events[1]
        assert isinstance(error, ErrorEvent)
        assert error.where == "researcher"
        assert error.error_type == "RuntimeError"
        assert "overpass is down" in error.message
        assert error.recovered is False

        end = recorder.events[2]
        assert isinstance(end, StepEndEvent)
        assert end.label == "researcher"
        assert end.summary is not None and "RuntimeError" in end.summary

    def test_a_cancelled_step_still_closes(self, recorder: TraceRecorder) -> None:
        """`BaseException`, not `Exception`: an asyncio cancellation must not be the one case
        that leaves the trace pane spinning."""
        with pytest.raises(KeyboardInterrupt), recorder.step("writer"):
            raise KeyboardInterrupt
        assert recorder.events[-1].kind is EventKind.STEP_END

    def test_step_node_is_applied_to_events_emitted_inside_the_body(
        self, recorder: TraceRecorder
    ) -> None:
        with recorder.step("retrieve", node="retriever"):
            recorder.tool_call("kb_search", args={"q": "halal"})
        assert [event.node for event in recorder.events] == ["retriever"] * 3

    def test_the_active_node_is_popped_when_the_step_ends(self, recorder: TraceRecorder) -> None:
        with recorder.step("retrieve", node="retriever"):
            pass
        assert recorder.current_node is None
        assert recorder.decision("d", "c", because="b").node is None

    def test_nested_steps_close_innermost_first(
        self, recorder: TraceRecorder, clock: FakeClock
    ) -> None:
        with recorder.step("outer"):
            clock.advance(1.0)
            with recorder.step("inner"):
                clock.advance(2.0)
        labels = [(event.kind, getattr(event, "label", None)) for event in recorder.events]
        assert labels == [
            (EventKind.STEP_START, "outer"),
            (EventKind.STEP_START, "inner"),
            (EventKind.STEP_END, "inner"),
            (EventKind.STEP_END, "outer"),
        ]
        durations = [e.duration_ms for e in recorder.events if isinstance(e, StepEndEvent)]
        assert durations == [2000, 3000]


# ---------------------------------------------------------------------------
# 4 · Redaction
# ---------------------------------------------------------------------------


class TestRedaction:
    """Traces are persisted and committed, so a secret that reaches one is a secret that
    reaches the repository. Tested with a planted fake key rather than by reading the
    regexes."""

    def test_a_planted_api_key_reaches_neither_the_event_nor_the_jsonl(
        self, recorder: TraceRecorder
    ) -> None:
        recorder.tool_call(
            "web_fetch",
            args={
                "url": "https://example.com/menu",
                "api_key": PLANTED_KEY,
                "headers": {"Authorization": f"Bearer {PLANTED_KEY}"},
            },
            result=f"upstream said: key {PLANTED_KEY} is invalid",
            error=f"401 using {PLANTED_KEY}",
        )
        event = recorder.events[-1]
        assert isinstance(event, ToolCallEvent)

        serialised = json.dumps(event.model_dump(mode="json"))
        on_disk = recorder.jsonl_path.read_text()
        assert PLANTED_KEY not in serialised
        assert PLANTED_KEY not in on_disk
        assert "hunter2" not in on_disk

        assert event.args["api_key"] == REDACTED
        assert event.args["headers"]["Authorization"] == REDACTED
        assert event.args["url"] == "https://example.com/menu"
        assert event.result_preview is not None and REDACTED in event.result_preview
        assert event.error is not None and PLANTED_KEY not in event.error

    def test_a_connection_string_password_is_scrubbed(self, recorder: TraceRecorder) -> None:
        event = recorder.degradation("db", f"could not reach {PLANTED_DSN}", "in-memory only")
        assert "hunter2" not in event.what_failed
        assert REDACTED in event.what_failed
        assert PLANTED_DSN not in recorder.jsonl_path.read_text()

    def test_secrets_are_scrubbed_from_decision_inputs(self, recorder: TraceRecorder) -> None:
        event = recorder.decision(
            "escalate_to_web",
            "yes",
            because="hours are stale",
            inputs={"provider_token": PLANTED_KEY, "stale_count": 2},
        )
        assert event.inputs["provider_token"] == REDACTED
        assert event.inputs["stale_count"] == 2

    def test_token_counts_are_not_mistaken_for_secrets(self, recorder: TraceRecorder) -> None:
        """The key-name rule matches whole segments, so `max_tokens` survives. Redaction that
        eats the numbers the cost panel renders is its own kind of broken."""
        event = recorder.tool_call("llm_probe", args={"max_tokens": 500, "tokens_in": 12})
        assert event.args == {"max_tokens": 500, "tokens_in": 12}

    def test_a_result_digest_is_not_mistaken_for_a_secret(self, recorder: TraceRecorder) -> None:
        """A sha256 is also a long random-looking string; the value patterns are prefix-
        anchored so the digest that makes cassette replay verifiable survives."""
        digest = digest_value({"restaurants": ["a", "b"]})
        assert scrub_text(digest) == digest

    def test_prompt_text_is_hashed_and_never_recorded(self, recorder: TraceRecorder) -> None:
        prompt = f"You are a planner. The user's phone is 555-0100 and the key is {PLANTED_KEY}."
        event = recorder.model_call(
            "claude-sonnet", purpose="planner", prompt=prompt, prompt_version="planner.md@v3"
        )
        assert isinstance(event, ModelCallEvent)
        assert event.prompt_hash == hash_text(prompt)
        dumped = json.dumps(event.model_dump(mode="json"))
        assert "555-0100" not in dumped
        assert PLANTED_KEY not in dumped
        assert "planner" in dumped  # the purpose and prompt version are still readable

    def test_passing_both_a_prompt_and_a_hash_is_refused(self, recorder: TraceRecorder) -> None:
        with pytest.raises(ValueError, match="not both"):
            recorder.model_call("m", purpose="p", prompt="hi", prompt_hash="sha256:abc")

    def test_a_tool_result_body_is_digested_and_previewed_not_stored(
        self, recorder: TraceRecorder
    ) -> None:
        body = "menu item\n" * 5_000
        event = recorder.tool_call("web_fetch", result=body)
        assert isinstance(event, ToolCallEvent)
        assert event.result_digest == digest_value(body)
        assert event.result_preview is not None
        assert len(event.result_preview) < 1_000  # the schema's own ceiling
        assert len(recorder.jsonl_path.read_text()) < len(body)

    def test_result_count_is_taken_from_a_sequence_result(self, recorder: TraceRecorder) -> None:
        event = recorder.tool_call("kb_search", result=[{"id": "r1"}, {"id": "r2"}])
        assert isinstance(event, ToolCallEvent)
        assert event.result_count == 2

    def test_scrub_walks_nested_structures(self) -> None:
        payload = {"results": [{"auth": {"api-key": PLANTED_KEY}}, {"note": PLANTED_KEY}]}
        cleaned = scrub(payload)
        assert PLANTED_KEY not in json.dumps(cleaned)


# ---------------------------------------------------------------------------
# 5 · Sinks
# ---------------------------------------------------------------------------


class TestJsonlSink:
    """The JSONL is the artifact error analysis reads and the golden trace is annotated from,
    so it exists whether or not a database does."""

    def test_one_line_per_event_in_order(self, recorder: TraceRecorder) -> None:
        emit_all_nine(recorder)
        lines = recorder.jsonl_path.read_text().splitlines()
        assert len(lines) == 9
        assert [json.loads(line)["seq"] for line in lines] == list(range(1, 10))

    def test_the_file_is_named_for_the_trace_id(self, recorder: TraceRecorder) -> None:
        recorder.run_start("digest-abc")
        assert recorder.jsonl_path.name == f"{recorder.trace_id}.jsonl"

    def test_an_unwritable_sink_warns_once_and_does_not_raise(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A read-only filesystem must not fail the user's request either."""
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        rec = TraceRecorder(run_id="run_ro", trace_id="tr_ro", trace_dir=blocker / "traces")
        with caplog.at_level(logging.WARNING, logger="dinewise.trace.recorder"):
            rec.run_start("digest-abc")
            rec.run_end("complete")
        assert len(rec.events) == 2
        assert caplog.text.count("JSONL sink disabled") == 1


class TestDatabasePersistenceDegrades:
    """Rule: a trace-persistence failure must never fail the user's request."""

    async def test_a_failing_write_warns_and_does_not_raise(
        self, recorder: TraceRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        emit_all_nine(recorder)
        session = FailingSession()
        with caplog.at_level(logging.WARNING, logger="dinewise.trace.recorder"):
            written = await recorder.flush(session)  # type: ignore[arg-type]
        assert written == 0
        assert session.rollbacks == 1  # attempted, and its own failure was absorbed
        assert "could not persist events seq 1-9" in caplog.text
        assert len(recorder.events) == 9  # the in-memory sink is untouched
        assert len(recorder.jsonl_path.read_text().splitlines()) == 9

    async def test_no_session_warns_once_and_keeps_going(
        self, recorder: TraceRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="dinewise.trace.recorder"):
            recorder.run_start("digest-abc")
            assert await recorder.flush() == 0
            recorder.run_end("complete")
            assert await recorder.flush() == 0
        assert caplog.text.count("has no database session") == 1
        assert len(recorder.events) == 2

    async def test_a_successful_flush_writes_one_row_per_event(
        self, recorder: TraceRecorder
    ) -> None:
        emit_all_nine(recorder)
        session = RecordingSession()
        assert await recorder.flush(session) == 9  # type: ignore[arg-type]
        assert session.flushes == 1
        assert [row.seq for row in session.rows] == list(range(1, 10))

    async def test_rows_carry_the_run_id_and_the_serialised_event(
        self, recorder: TraceRecorder
    ) -> None:
        recorder.decision("escalate_to_web", "yes", because="stale hours")
        session = RecordingSession()
        await recorder.flush(session)  # type: ignore[arg-type]
        row = session.rows[0]
        assert row.run_id == recorder.run_id
        assert row.trace_id == recorder.trace_id
        assert row.kind == "decision"
        assert row.payload["because"] == "stale hours"
        assert row.at.tzinfo is not None

    async def test_flushing_twice_does_not_rewrite_events(self, recorder: TraceRecorder) -> None:
        """`(trace_id, seq)` is unique in the database; a second flush that re-sent the same
        events would raise an integrity error on every poll."""
        emit_all_nine(recorder)
        session = RecordingSession()
        assert await recorder.flush(session) == 9  # type: ignore[arg-type]
        assert await recorder.flush(session) == 0  # type: ignore[arg-type]
        assert len(session.rows) == 9

    async def test_a_session_given_at_construction_is_used_by_default(self, tmp_path: Path) -> None:
        session = RecordingSession()
        rec = TraceRecorder(
            run_id="run_default_session",
            trace_id="tr_default_session",
            session=session,  # type: ignore[arg-type]
            trace_dir=tmp_path,
        )
        rec.run_start("digest-abc")
        assert await rec.flush() == 1


# ---------------------------------------------------------------------------
# 6 · Totals
# ---------------------------------------------------------------------------


class TestTotals:
    """The brief asks for cost per request and the pane shows a running total, so the
    breakdown is keyed exactly as `ui.components.trace_pane.running_cost` keys it."""

    def test_tokens_and_cost_are_summed_and_attributed_per_node(
        self, recorder: TraceRecorder
    ) -> None:
        recorder.model_call(
            "claude-sonnet",
            purpose="plan",
            tokens_in=100,
            tokens_out=40,
            cost_usd=0.01,
            node="planner",
        )
        recorder.model_call(
            "claude-haiku",
            purpose="verify",
            tokens_in=200,
            tokens_out=10,
            cost_usd=0.002,
            node="verifier",
        )
        recorder.model_call(
            "claude-haiku",
            purpose="verify",
            tokens_in=50,
            tokens_out=5,
            cost_usd=0.003,
            node="verifier",
        )
        totals = recorder.totals()
        assert totals.total_tokens_in == 350
        assert totals.total_tokens_out == 55
        assert totals.total_usd == pytest.approx(0.015)
        assert totals.by_node == {"planner": 0.01, "verifier": 0.005}

    def test_a_model_call_without_a_node_is_attributed_to_its_purpose(
        self, recorder: TraceRecorder
    ) -> None:
        recorder.model_call("claude-haiku", purpose="judge", cost_usd=0.004)
        assert recorder.totals().by_node == {"judge": 0.004}

    def test_tool_calls_do_not_contribute_cost(self, recorder: TraceRecorder) -> None:
        recorder.tool_call("kb_search", result=["a"], node="retriever")
        assert recorder.totals().total_usd == 0.0
        assert recorder.totals().by_node == {}

    def test_run_end_defaults_its_cost_to_the_running_total(self, recorder: TraceRecorder) -> None:
        recorder.model_call("claude-sonnet", purpose="plan", cost_usd=0.0125, node="planner")
        event = recorder.run_end("complete")
        assert isinstance(event, RunEndEvent)
        assert event.total_cost_usd == pytest.approx(0.0125)

    def test_tokens_by_node_counts_calls_as_well_as_tokens(self, recorder: TraceRecorder) -> None:
        recorder.model_call("m", purpose="p", tokens_in=10, tokens_out=1, node="writer")
        recorder.model_call("m", purpose="p", tokens_in=20, tokens_out=2, node="writer")
        assert recorder.tokens_by_node() == {
            "writer": {"tokens_in": 30, "tokens_out": 3, "calls": 2}
        }


# ---------------------------------------------------------------------------
# 7 · What the UI needs to render
# ---------------------------------------------------------------------------


class TestRenderableFields:
    """The trace pane renders `because`, `fallback_from` and `from_cassette` specifically.
    Each is a product requirement rather than a field that happens to exist."""

    def test_a_decision_carries_its_reason(self, recorder: TraceRecorder) -> None:
        event = recorder.decision(
            "escalate_to_web",
            "yes",
            because="2 of 8 candidates have hours older than the 7-day TTL",
            inputs={"stale": 2, "total": 8},
        )
        assert isinstance(event, DecisionEvent)
        assert "7-day TTL" in event.because
        assert event.inputs == {"stale": 2, "total": 8}

    def test_model_substitution_is_visible(self, recorder: TraceRecorder) -> None:
        """Silent model substitution is a defect (conventions §6); the recorder is where it
        stops being silent."""
        event = recorder.model_call(
            "claude-haiku", purpose="writer", fallback_from="claude-sonnet", attempt=2
        )
        assert isinstance(event, ModelCallEvent)
        assert event.fallback_from == "claude-sonnet"
        assert event.attempt == 2

    def test_a_replayed_tool_call_is_marked(self, recorder: TraceRecorder) -> None:
        event = recorder.tool_call("web_search", from_cassette=True, result=["a"])
        assert isinstance(event, ToolCallEvent)
        assert event.from_cassette is True

    def test_a_degradation_names_its_consequence(self, recorder: TraceRecorder) -> None:
        event = recorder.degradation(
            "researcher", "Tavily returned 503", "answer is KB-only and says so"
        )
        assert isinstance(event, DegradationEvent)
        assert event.consequence == "answer is KB-only and says so"

    def test_exception_helper_records_the_type_name(self, recorder: TraceRecorder) -> None:
        event = recorder.exception("verifier", TimeoutError("20s"), recovered=True)
        assert isinstance(event, ErrorEvent)
        assert event.error_type == "TimeoutError"
        assert event.recovered is True

    def test_run_start_carries_the_request_digest_and_snapshot(
        self, recorder: TraceRecorder
    ) -> None:
        snapshot = dt.datetime(2026, 5, 30, 12, 0, tzinfo=dt.UTC)
        event = recorder.run_start("digest-abc", kb_snapshot_at=snapshot)
        assert isinstance(event, RunStartEvent)
        assert event.request_digest == "digest-abc"
        assert event.kb_snapshot_at == snapshot

    def test_a_step_start_is_rendered_by_its_label(self, recorder: TraceRecorder) -> None:
        event = recorder.step_start("Searching the knowledge base")
        assert isinstance(event, StepStartEvent)
        assert event.label == "Searching the knowledge base"

    def test_run_complete_flips_only_on_run_end(self, recorder: TraceRecorder) -> None:
        recorder.run_start("digest-abc")
        assert recorder.run_complete is False
        recorder.run_end("complete")
        assert recorder.run_complete is True
