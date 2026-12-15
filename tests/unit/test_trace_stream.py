"""Reader tests: `?since=N` paging, the SSE generator, and JSONL replay.

No database is touched. The live path is exercised end to end against a real recorder; the
database path is exercised against a session double, and the SQL the fallback would issue is
asserted by compiling the statement the double was handed against the PostgreSQL dialect. That
is a real check of the filter, ordering and limit without a server — what it cannot check is
whether PostgreSQL accepts it, which is `tests/contract/`'s job and is marked `needs_db`.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from dinewise.db.models import RunRow, TraceEventRow
from dinewise.schemas import EventKind, RunStatus, TraceEvent
from dinewise.trace.recorder import TraceRecorder
from dinewise.trace.stream import (
    TraceNotFoundError,
    assert_total_order,
    events_since,
    load_trace,
    sse_events,
)

WALL = dt.datetime(2026, 6, 1, 18, 30, tzinfo=dt.UTC)


def make_recorder(tmp_path: Path, run_id: str, trace_id: str) -> TraceRecorder:
    return TraceRecorder(
        run_id=run_id,
        trace_id=trace_id,
        trace_dir=tmp_path / "traces",
        now=lambda: WALL,
        monotonic=lambda: 0.0,
    )


def fill(recorder: TraceRecorder, count: int) -> None:
    """A trace of `count` events, ending in a `run_end`."""
    recorder.run_start("digest-abc")
    while recorder.last_seq < count - 1:
        recorder.tool_call("kb_search", args={"page": recorder.last_seq}, result=["a"])
    recorder.run_end("complete")


class ExplodingSession:
    """Any use at all is a test failure: a live run must be readable with no database."""

    async def get(self, model: Any, pk: Any) -> Any:
        raise AssertionError("a live run must be served from memory, not the database")

    async def execute(self, statement: Any) -> Any:
        raise AssertionError("a live run must be served from memory, not the database")


class FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> FakeResult:
        return self

    def all(self) -> list[Any]:
        return self._rows


class FakeSession:
    """Session double for the database fallback.

    It does not re-implement `WHERE seq > :since`; instead it records the statement so a test
    can compile it and assert on the SQL. Faking the filter would only test the fake.
    """

    def __init__(self, run: RunRow | None, rows: list[TraceEventRow]) -> None:
        self._run = run
        self._rows = rows
        self.statements: list[Any] = []

    async def get(self, model: Any, pk: Any) -> Any:
        assert model is RunRow
        return self._run if self._run is not None and self._run.run_id == pk else None

    async def execute(self, statement: Any) -> FakeResult:
        self.statements.append(statement)
        return FakeResult(list(self._rows))


def db_rows(events: tuple[TraceEvent, ...], run_id: str) -> list[TraceEventRow]:
    """The rows the recorder's own `flush` would have written, built the same way."""
    return [
        TraceEventRow(
            run_id=run_id,
            trace_id=event.trace_id,
            seq=event.seq,
            kind=str(event.kind),
            node=event.node,
            at=event.at,
            payload=event.model_dump(mode="json"),
        )
        for event in events
    ]


# ---------------------------------------------------------------------------
# 1 · Paging a live run
# ---------------------------------------------------------------------------


class TestEventsSinceLive:
    async def test_three_polls_over_25_events_are_disjoint_in_order_and_complete(
        self, tmp_path: Path
    ) -> None:
        """The property the UI depends on: every event delivered exactly once, in order, with
        no hole and no repeat, across the poll boundaries."""
        recorder = make_recorder(tmp_path, "run_paging", "tr_paging")
        fill(recorder, 25)

        seen: list[int] = []
        since = 0
        pages = 0
        while True:
            page = await events_since("run_paging", since, limit=10)
            pages += 1
            seen.extend(event.seq for event in page.events)
            since = page.next_since
            if page.run_complete:
                break
            assert pages < 10, "paging did not terminate"

        assert pages == 3
        assert seen == list(range(1, 26))  # complete, in order, no duplicates
        assert len(set(seen)) == 25  # disjoint pages

    async def test_polling_from_the_last_seq_returns_an_empty_page(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_tail", "tr_tail")
        fill(recorder, 25)
        page = await events_since("run_tail", recorder.last_seq)
        assert page.events == ()
        assert page.next_since == 25
        assert page.run_complete is True

    async def test_run_complete_is_withheld_until_the_tail_page_is_delivered(
        self, tmp_path: Path
    ) -> None:
        """Reporting completion while a page is still unread would stop the UI's poll timer
        before it rendered the end of the run — indistinguishable from a hung step."""
        recorder = make_recorder(tmp_path, "run_tailpage", "tr_tailpage")
        fill(recorder, 25)
        first = await events_since("run_tailpage", 0, limit=10)
        assert first.run_complete is False
        assert first.next_since == 10

    async def test_a_run_still_in_flight_is_not_complete(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_inflight", "tr_inflight")
        recorder.run_start("digest-abc")
        recorder.step_start("retriever")
        page = await events_since("run_inflight", 0)
        assert [event.seq for event in page.events] == [1, 2]
        assert page.run_complete is False

    async def test_a_live_run_is_served_without_touching_the_database(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_nodb", "tr_nodb")
        fill(recorder, 4)
        page = await events_since("run_nodb", 0, session=ExplodingSession())  # type: ignore[arg-type]
        assert len(page.events) == 4

    async def test_the_page_carries_the_trace_id(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_tid", "tr_tid")
        fill(recorder, 3)
        page = await events_since("run_tid", 0)
        assert page.trace_id == recorder.trace_id

    async def test_an_unknown_run_with_no_session_is_not_found(self) -> None:
        """Distinct from an empty page: the API answers this with 404 and a slow-starting run
        with 200, and conflating them hides a genuinely missing run."""
        with pytest.raises(TraceNotFoundError):
            await events_since("run_that_never_existed", 0)


# ---------------------------------------------------------------------------
# 2 · Falling back to the database
# ---------------------------------------------------------------------------


class TestEventsSinceDatabaseFallback:
    """What a second Railway replica, or any poll after the process that ran the run has gone,
    reads. The in-process dict this replaced returned 404 in exactly that case."""

    @pytest.fixture
    def finished(self, tmp_path: Path) -> tuple[TraceRecorder, FakeSession]:
        recorder = make_recorder(tmp_path, "run_done", "tr_done")
        fill(recorder, 6)
        run = RunRow(
            run_id="run_done",
            trace_id="tr_done",
            status=RunStatus.COMPLETE,
            request={},
            request_digest="digest-abc",
            started_at=WALL,
        )
        session = FakeSession(run, db_rows(recorder.events, "run_done"))
        recorder.release()  # the run is over; later polls must read the database
        return recorder, session

    async def test_a_finished_run_is_served_from_the_database(
        self, finished: tuple[TraceRecorder, FakeSession]
    ) -> None:
        recorder, session = finished
        page = await events_since("run_done", 0, session=session)  # type: ignore[arg-type]
        assert page.trace_id == "tr_done"
        assert page.events == recorder.events  # validated back into the same objects
        assert page.next_since == 6
        assert page.run_complete is True

    async def test_the_query_filters_on_seq_orders_by_seq_and_limits(
        self, finished: tuple[TraceRecorder, FakeSession]
    ) -> None:
        _, session = finished
        await events_since("run_done", 3, limit=10, session=session)  # type: ignore[arg-type]
        compiled = session.statements[0].compile(dialect=postgresql.dialect())
        sql = " ".join(str(compiled).split())
        assert "FROM trace_events" in sql
        assert "trace_events.run_id = " in sql
        assert "trace_events.seq > " in sql
        assert "ORDER BY trace_events.seq" in sql
        assert "LIMIT" in sql
        assert 3 in compiled.params.values()  # the cursor is bound, not interpolated
        assert 10 in compiled.params.values()

    async def test_an_unknown_run_id_raises_trace_not_found(self) -> None:
        session = FakeSession(None, [])
        with pytest.raises(TraceNotFoundError, match="run_missing"):
            await events_since("run_missing", 0, session=session)  # type: ignore[arg-type]

    async def test_a_running_status_is_not_complete(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_live_other_replica", "tr_other")
        fill(recorder, 3)
        rows = db_rows(recorder.events, "run_live_other_replica")
        recorder.release()
        run = RunRow(
            run_id="run_live_other_replica",
            trace_id="tr_other",
            status=RunStatus.RUNNING,
            request={},
            request_digest="digest-abc",
            started_at=WALL,
        )
        page = await events_since(
            "run_live_other_replica",
            0,
            session=FakeSession(run, rows),  # type: ignore[arg-type]
        )
        assert page.run_complete is False

    async def test_a_degraded_run_is_complete(self, tmp_path: Path) -> None:
        """`degraded` is terminal: the run produced an answer with reduced capability. A UI
        that kept polling it would spin forever on a finished run."""
        recorder = make_recorder(tmp_path, "run_degraded", "tr_degraded")
        fill(recorder, 3)
        rows = db_rows(recorder.events, "run_degraded")
        recorder.release()
        run = RunRow(
            run_id="run_degraded",
            trace_id="tr_degraded",
            status=RunStatus.DEGRADED,
            request={},
            request_digest="digest-abc",
            started_at=WALL,
        )
        page = await events_since("run_degraded", 0, session=FakeSession(run, rows))  # type: ignore[arg-type]
        assert page.run_complete is True

    async def test_a_full_page_withholds_completion_even_for_a_terminal_run(
        self, tmp_path: Path
    ) -> None:
        recorder = make_recorder(tmp_path, "run_fullpage", "tr_fullpage")
        fill(recorder, 4)
        rows = db_rows(recorder.events, "run_fullpage")
        recorder.release()
        run = RunRow(
            run_id="run_fullpage",
            trace_id="tr_fullpage",
            status=RunStatus.COMPLETE,
            request={},
            request_digest="digest-abc",
            started_at=WALL,
        )
        page = await events_since(
            "run_fullpage",
            0,
            limit=4,
            session=FakeSession(run, rows),  # type: ignore[arg-type]
        )
        assert page.run_complete is False


# ---------------------------------------------------------------------------
# 3 · SSE
# ---------------------------------------------------------------------------


class TestSseStream:
    """Exists for API completeness and a `curl` demo. The UI polls instead, deliberately."""

    async def test_one_frame_per_event_then_a_complete_event(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_sse", "tr_sse")
        fill(recorder, 5)

        frames = [frame async for frame in sse_events("run_sse", limit=2, sleep=_no_sleep)]
        data_frames = [f for f in frames if f.startswith("id: ")]
        assert len(data_frames) == 5
        assert all(f.endswith("\n\n") for f in frames)
        assert frames[-1].startswith("event: complete")

        first = json.loads(data_frames[0].split("data: ", 1)[1])
        assert first["seq"] == 1
        assert first["kind"] == EventKind.RUN_START.value
        assert f"event: {EventKind.RUN_START.value}" in data_frames[0]

    async def test_an_unfinished_run_keeps_alive_and_then_times_out(self, tmp_path: Path) -> None:
        """An unbounded generator would hold a worker open forever if the orchestrator died,
        and a silently closed stream is indistinguishable from a finished run."""
        recorder = make_recorder(tmp_path, "run_sse_open", "tr_sse_open")
        recorder.run_start("digest-abc")

        frames = [frame async for frame in sse_events("run_sse_open", max_polls=2, sleep=_no_sleep)]
        assert frames[0].startswith("id: 1")
        assert ": keepalive\n\n" in frames
        assert frames[-1].startswith("event: timeout")
        assert json.loads(frames[-1].split("data: ", 1)[1]) == {"next_since": 1}


async def _no_sleep(_seconds: float) -> None:
    """Injected in place of `asyncio.sleep`, so no test waits on a poll interval."""
    return None


# ---------------------------------------------------------------------------
# 4 · JSONL replay
# ---------------------------------------------------------------------------


class TestLoadTrace:
    """What eval error analysis opens. A line this cannot parse must stop the analysis rather
    than quietly lower a denominator."""

    async def test_round_trip_through_jsonl_compares_equal(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_roundtrip", "tr_roundtrip")
        recorder.run_start("digest-abc", kb_snapshot_at=WALL)
        recorder.step_start("retriever")
        recorder.tool_call("kb_search", args={"q": "halal"}, result=["a", "b"], from_cassette=True)
        recorder.model_call(
            "claude-sonnet",
            purpose="planner",
            prompt="hello",
            tokens_in=10,
            tokens_out=4,
            cost_usd=0.01,
            fallback_from="claude-opus",
        )
        recorder.decision("escalate_to_web", "yes", because="stale hours", inputs={"stale": 2})
        recorder.degradation("researcher", "Tavily 503", "KB-only answer")
        recorder.error("researcher", "TimeoutError", "20s", recovered=True)
        recorder.step_end("retriever", summary="8 candidates")
        recorder.run_end("degraded")

        loaded = load_trace(recorder.jsonl_path)
        assert loaded == list(recorder.events)
        assert {event.kind for event in loaded} == set(EventKind)

    def test_timestamps_survive_the_round_trip_as_aware_utc(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_tz_roundtrip", "tr_tz_roundtrip")
        recorder.run_start("digest-abc")
        loaded = load_trace(recorder.jsonl_path)
        assert loaded[0].at == WALL
        assert loaded[0].at.utcoffset() == dt.timedelta(0)

    def test_blank_lines_are_tolerated(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_blank", "tr_blank")
        recorder.run_start("digest-abc")
        with recorder.jsonl_path.open("a", encoding="utf-8") as handle:
            handle.write("\n")
        assert len(load_trace(recorder.jsonl_path)) == 1

    def test_a_malformed_line_names_the_file_and_line_number(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.jsonl"
        path.write_text("not json at all\n")
        with pytest.raises(ValueError, match=r"broken\.jsonl:1: not valid JSON"):
            load_trace(path)

    def test_an_event_from_an_incompatible_schema_is_refused(self, tmp_path: Path) -> None:
        """The schema is append-only and discriminated precisely so a rename breaks loudly
        here rather than silently dropping events out of the error-analysis counts."""
        path = tmp_path / "stale.jsonl"
        path.write_text(json.dumps({"kind": "teleport", "trace_id": "t", "seq": 1}) + "\n")
        with pytest.raises(ValueError, match="not a valid trace event"):
            load_trace(path)

    def test_total_order_check_rejects_a_gap(self, tmp_path: Path) -> None:
        recorder = make_recorder(tmp_path, "run_gap", "tr_gap")
        fill(recorder, 4)
        events = list(recorder.events)
        assert_total_order(events)
        with pytest.raises(ValueError, match="gap-free"):
            assert_total_order([events[0], events[2]])
