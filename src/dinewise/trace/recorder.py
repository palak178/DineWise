"""The trace recorder — the one place trace events are created.

The brief requires the screen to show "the agent's trace (its steps and tool calls) alongside
the final picks", and the same events are the substrate for eval error analysis. One artifact,
two consumers, which is why the recorder is ours rather than the orchestration framework's:
`dinewise.schemas.trace` is the frozen contract and this module only *fills it in*.

Four decisions worth defending:

1. **Two sinks, both always active.** An in-memory list so a run in flight can be polled
   without a database round trip per poll, and an append-only JSONL file under
   `data/traces/<trace_id>.jsonl`. The JSONL is what gets annotated as a golden trace and
   what error analysis reads; it keeps working when there is no database at all.

2. **Database persistence is optional and degrades.** A trace is an *account* of the user's
   request, never a precondition for answering it, so a failed trace write produces a warning
   and nothing else. Conventions §10 says failures degrade honestly: the warning names the
   seq range that did not reach the database, and the JSONL still has it.

3. **Sequence numbers are assigned here, not by the database.** `?since=N` paging is only
   total-ordered and gap-free if a single writer hands out the numbers; an autoincrement
   column would also work, but not until after a commit, which is too late for the in-memory
   sink to be consistent with it.

4. **Redaction is a safety requirement, not a nicety.** Traces are persisted and committed, so
   model calls record a `prompt_hash` instead of prompt text, tool calls record a
   `result_digest` instead of a payload, and every free-text and argument value is scrubbed
   for secret shapes on the way in. Redacting at the one place events are built is the only
   version of this that stays true as callers multiply.

Emission is synchronous on purpose: a node should never have to `await` to say what it just
did, and a sync `with recorder.step(...)` works identically inside and outside a coroutine.
Database writes are therefore batched into `await recorder.flush(session)`.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import re
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from dinewise.db.models import TraceEventRow
from dinewise.schemas import (
    CostSummary,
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
    TraceEvent,
)

log = logging.getLogger(__name__)

DEFAULT_TRACE_DIR: Final[Path] = Path("data/traces")
"""Gitignored (`data/traces/`); a curated, annotated golden trace is committed under `docs/`."""

PREVIEW_LIMIT: Final[int] = 500
"""Characters kept in `result_preview`. The schema caps it at 1000; half that is already more
than a reader of the trace pane will read, and the digest is what makes the result verifiable."""

TERMINAL_KINDS: Final[frozenset[EventKind]] = frozenset({EventKind.RUN_END})
"""Seeing one of these means the run will emit nothing further, which is what lets the polling
endpoint report `run_complete` and the UI stop its timer."""

REDACTED: Final[str] = "[redacted]"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_SECRET_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[_\-.])(?:api[_-]?key|apikey|secret|token|password|passwd|passphrase|authorization"
    r"|auth|credential|credentials|cookie|private[_-]?key|connection[_-]?string|database[_-]?url"
    r"|dsn|bearer)(?:$|[_\-.])",
    re.IGNORECASE,
)
"""Matched against *whole segments* of a key, so `api_key` and `authorization` are redacted
while `tokens_in` and `max_tokens` — the token *counts* the trace pane renders — are not."""

_SECRET_VALUE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # Provider key shapes. Deliberately prefix-anchored rather than "any long random string":
    # a result digest is also a long random-looking string and must survive.
    re.compile(r"sk-(?:ant-)?[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\btvly-[A-Za-z0-9_\-]{10,}"),
    # Groq and Neon. Last to be added and the two that matter most here, because they are the
    # credentials this deployment actually holds: a Groq rate-limit error echoes the request
    # back, and a Neon password is a live database credential rather than a metered API key.
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}"),
    re.compile(r"\bnpg_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    # `API_KEY=...` / `"token": "..."` embedded in free text, e.g. a stack trace or an error
    # message that echoed a request header back at us.
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|authorization)\b\s*[:=]\s*"
        r"[\"']?[A-Za-z0-9._\-]{8,}[\"']?"
    ),
    # Credentials inside a URL, which is how a PostgreSQL connection string leaks.
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s/@:]+:[^\s/@]+@\S+"),
)


def scrub_text(value: str) -> str:
    """Replace anything shaped like a secret. Cheap, and applied to every string recorded."""
    for pattern in _SECRET_VALUE_PATTERNS:
        value = pattern.sub(REDACTED, value)
    return value


def scrub(value: Any) -> Any:
    """Recursively redact a JSON-ish value by key name and by value shape.

    Both halves are needed: a key named `api_key` hides a value of any shape, and a value
    shaped like `sk-ant-...` is a secret whatever the key is called.
    """
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            out[key] = REDACTED if _SECRET_KEY_RE.search(key) else scrub(item)
        return out
    if isinstance(value, list | tuple):
        return [scrub(item) for item in value]
    return value


def hash_text(text: str) -> str:
    """Stable digest used for prompts and tool results. Prefixed so the algorithm is legible."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_value(value: Any) -> str:
    """Digest of a tool result of any shape.

    Canonical JSON (sorted keys) so the same result digests identically across runs, which is
    what makes cassette replay verifiable from the trace alone.
    """
    if isinstance(value, str):
        return hash_text(value)
    return hash_text(json.dumps(value, sort_keys=True, default=str, ensure_ascii=False))


def _preview_of(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return _truncate(scrub_text(text))


def _truncate(text: str, limit: int = PREVIEW_LIMIT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"… (+{len(text) - limit} chars)"


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def require_aware(value: dt.datetime, field: str) -> dt.datetime:
    """Reject naive datetimes and normalise to UTC (conventions §7).

    A naive timestamp in a trace is worse than a missing one: it compares wrong across the DST
    boundary San Francisco actually observes, and the trace pane computes every elapsed time by
    subtracting two of these.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware; got naive {value!r}")
    return value.astimezone(dt.UTC)


# ---------------------------------------------------------------------------
# Live-run registry
# ---------------------------------------------------------------------------

_LIVE_RECORDERS: weakref.WeakValueDictionary[str, TraceRecorder] = weakref.WeakValueDictionary()
"""Run id -> recorder, for runs still in this process.

Weak so a finished run cannot leak: once the orchestrator drops its recorder the entry
disappears and `dinewise.trace.stream` falls back to the database, which is also the path a
second Railway replica takes.
"""


def live_recorder(run_id: str) -> TraceRecorder | None:
    """The recorder for a run in flight in *this* process, if there is one."""
    return _LIVE_RECORDERS.get(run_id)


def live_run_ids() -> tuple[str, ...]:
    return tuple(_LIVE_RECORDERS.keys())


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class TraceRecorder:
    """Append-only recorder for one run.

    One instance per run, carrying its `run_id` and `trace_id`. Every method returns the event
    it recorded, so a caller that wants to assert on it (the graders do) need not go looking.
    """

    def __init__(
        self,
        run_id: str,
        trace_id: str,
        *,
        session: AsyncSession | None = None,
        trace_dir: Path | None = None,
        write_jsonl: bool = True,
        node: str | None = None,
        now: Callable[[], dt.datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        register: bool = True,
    ) -> None:
        self.run_id = run_id
        self.trace_id = trace_id
        self.default_node = node

        self._session = session
        self._trace_dir = DEFAULT_TRACE_DIR if trace_dir is None else trace_dir
        self._write_jsonl = write_jsonl
        self._now = now
        # Elapsed times come from a monotonic clock, never from wall time: NTP steps and the
        # DST change both make wall-clock subtraction produce negative durations.
        self._monotonic = monotonic
        self._t0 = monotonic()

        self._lock = threading.Lock()
        self._seq = 0
        self._events: list[TraceEvent] = []
        self._pending: list[TraceEvent] = []
        self._open_steps: list[tuple[str, float]] = []
        self._node_stack: list[str] = []
        self._complete = False
        self._jsonl_failed = False
        self._warned_no_session = False

        if register:
            _LIVE_RECORDERS[run_id] = self

    # ---- Introspection ----------------------------------------------------

    @property
    def events(self) -> tuple[TraceEvent, ...]:
        """Everything recorded so far. A tuple, because the sink is append-only."""
        with self._lock:
            return tuple(self._events)

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def run_complete(self) -> bool:
        """True once a `run_end` has been recorded."""
        return self._complete

    @property
    def jsonl_path(self) -> Path:
        return self._trace_dir / f"{self.trace_id}.jsonl"

    @property
    def current_node(self) -> str | None:
        return self._node_stack[-1] if self._node_stack else self.default_node

    def events_after(self, since: int, limit: int | None = None) -> tuple[TraceEvent, ...]:
        """Events with `seq > since`, in order. The in-memory half of `?since=N` paging."""
        with self._lock:
            # seq starts at 1 and is gap-free, so the slice index is the cursor itself; this
            # keeps paging O(page) rather than O(trace) on every poll.
            start = max(0, since)
            window = self._events[start:]
        return tuple(window if limit is None else window[:limit])

    def elapsed_ms(self) -> int:
        """Milliseconds since this recorder was created."""
        return int((self._monotonic() - self._t0) * 1000)

    def totals(self) -> CostSummary:
        """Tokens and cost so far, broken down by node.

        Same shape and same keying as `ui.components.trace_pane.running_cost`, so the running
        figure in the pane and the final figure in `PlanResponse.cost` are comparable rather
        than two independent guesses. Only model calls carry cost; tool calls are free.
        """
        total_usd = 0.0
        tokens_in = 0
        tokens_out = 0
        by_node: dict[str, float] = {}
        for event in self.events:
            if not isinstance(event, ModelCallEvent):
                continue
            total_usd += event.cost_usd
            tokens_in += event.tokens_in
            tokens_out += event.tokens_out
            key = event.node or event.purpose
            by_node[key] = round(by_node.get(key, 0.0) + event.cost_usd, 6)
        return CostSummary(
            total_usd=round(total_usd, 6),
            total_tokens_in=tokens_in,
            total_tokens_out=tokens_out,
            by_node=by_node,
        )

    def tokens_by_node(self) -> dict[str, dict[str, int]]:
        """Token counts per node, which `CostSummary.by_node` (dollars only) cannot carry."""
        out: dict[str, dict[str, int]] = {}
        for event in self.events:
            if not isinstance(event, ModelCallEvent):
                continue
            key = event.node or event.purpose
            bucket = out.setdefault(key, {"tokens_in": 0, "tokens_out": 0, "calls": 0})
            bucket["tokens_in"] += event.tokens_in
            bucket["tokens_out"] += event.tokens_out
            bucket["calls"] += 1
        return out

    # ---- Event constructors -----------------------------------------------

    def run_start(
        self,
        request_digest: str,
        *,
        kb_snapshot_at: dt.datetime | None = None,
        node: str | None = None,
    ) -> RunStartEvent:
        snapshot = (
            None if kb_snapshot_at is None else require_aware(kb_snapshot_at, "kb_snapshot_at")
        )
        seq, at = self._stamp()
        event = RunStartEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            request_digest=request_digest,
            kb_snapshot_at=snapshot,
        )
        self._record(event)
        return event

    def run_end(
        self,
        status: str,
        *,
        duration_ms: int | None = None,
        total_cost_usd: float | None = None,
        node: str | None = None,
    ) -> RunEndEvent:
        seq, at = self._stamp()
        event = RunEndEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            status=status,
            duration_ms=self.elapsed_ms() if duration_ms is None else duration_ms,
            total_cost_usd=self.totals().total_usd if total_cost_usd is None else total_cost_usd,
        )
        self._record(event)
        return event

    def step_start(self, label: str, *, node: str | None = None) -> StepStartEvent:
        seq, at = self._stamp()
        event = StepStartEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            label=label,
        )
        self._record(event)
        with self._lock:
            self._open_steps.append((label, self._monotonic()))
        return event

    def step_end(
        self,
        label: str,
        *,
        duration_ms: int | None = None,
        summary: str | None = None,
        node: str | None = None,
    ) -> StepEndEvent:
        measured = self._close_step(label)
        seq, at = self._stamp()
        event = StepEndEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            label=label,
            duration_ms=measured if duration_ms is None else duration_ms,
            summary=None if summary is None else scrub_text(summary),
        )
        self._record(event)
        return event

    def model_call(
        self,
        model: str,
        purpose: str,
        *,
        prompt: str | None = None,
        prompt_hash: str | None = None,
        prompt_version: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
        queued_ms: int = 0,
        temperature: float | None = None,
        attempt: int = 1,
        fallback_from: str | None = None,
        ok: bool = True,
        error: str | None = None,
        node: str | None = None,
    ) -> ModelCallEvent:
        """Record one LLM call.

        `prompt` is accepted and **hashed, never stored**: traces are committed and rendered,
        a prompt is the most likely place for a user's details or an injected page to end up,
        and the hash is what error analysis actually needs — it ties a behaviour change to a
        prompt change.
        """
        if prompt is not None and prompt_hash is not None:
            raise ValueError("pass either prompt or prompt_hash, not both")
        seq, at = self._stamp()
        event = ModelCallEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            model=model,
            purpose=purpose,
            prompt_version=prompt_version,
            prompt_hash=hash_text(prompt) if prompt is not None else prompt_hash,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            queued_ms=queued_ms,
            latency_ms=latency_ms,
            temperature=temperature,
            attempt=attempt,
            fallback_from=fallback_from,
            ok=ok,
            error=None if error is None else _truncate(scrub_text(error)),
        )
        self._record(event)
        return event

    def tool_call(
        self,
        tool: str,
        *,
        args: Mapping[str, Any] | None = None,
        result: Any = None,
        result_digest: str | None = None,
        result_preview: str | None = None,
        result_count: int | None = None,
        latency_ms: int = 0,
        waited_ms: int = 0,
        ok: bool = True,
        error: str | None = None,
        from_cassette: bool = False,
        node: str | None = None,
    ) -> ToolCallEvent:
        """Record one tool invocation.

        `result` is digested and previewed, not stored: a fetched menu page is tens of
        kilobytes and would drown the trace. Pass `result_digest`/`result_preview` explicitly
        when the tool already computed them (cassette replay does).
        """
        digest = result_digest
        preview = result_preview
        if result is not None:
            if digest is None:
                digest = digest_value(result)
            if preview is None:
                preview = _preview_of(result)
            if (
                result_count is None
                and isinstance(result, Sequence)
                and not isinstance(result, str)
            ):
                result_count = len(result)
        seq, at = self._stamp()
        event = ToolCallEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            tool=tool,
            args=scrub(dict(args or {})),
            result_digest=digest,
            result_preview=None if preview is None else _truncate(scrub_text(preview)),
            result_count=result_count,
            latency_ms=latency_ms,
            waited_ms=waited_ms,
            ok=ok,
            error=None if error is None else _truncate(scrub_text(error)),
            from_cassette=from_cassette,
        )
        self._record(event)
        return event

    def decision(
        self,
        decision: str,
        chosen: str,
        because: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        node: str | None = None,
    ) -> DecisionEvent:
        """Record a branch point with its actual reason (conventions §6)."""
        seq, at = self._stamp()
        event = DecisionEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            decision=decision,
            chosen=chosen,
            because=scrub_text(because),
            inputs=scrub(dict(inputs or {})),
        )
        self._record(event)
        return event

    def degradation(
        self,
        stage: str,
        what_failed: str,
        consequence: str,
        *,
        node: str | None = None,
    ) -> DegradationEvent:
        seq, at = self._stamp()
        event = DegradationEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            stage=stage,
            what_failed=_truncate(scrub_text(what_failed)),
            consequence=_truncate(scrub_text(consequence)),
        )
        self._record(event)
        return event

    def error(
        self,
        where: str,
        error_type: str,
        message: str,
        *,
        recovered: bool = False,
        node: str | None = None,
    ) -> ErrorEvent:
        seq, at = self._stamp()
        event = ErrorEvent(
            trace_id=self.trace_id,
            seq=seq,
            at=at,
            node=self._node(node),
            where=where,
            error_type=error_type,
            message=_truncate(scrub_text(message)),
            recovered=recovered,
        )
        self._record(event)
        return event

    def exception(
        self,
        where: str,
        exc: BaseException,
        *,
        recovered: bool = False,
        node: str | None = None,
    ) -> ErrorEvent:
        """`error` from a caught exception, so the type name is never retyped by hand."""
        return self.error(
            where,
            type(exc).__name__,
            str(exc) or repr(exc),
            recovered=recovered,
            node=node,
        )

    # ---- The step context manager -----------------------------------------

    @contextlib.contextmanager
    def step(
        self,
        label: str,
        *,
        node: str | None = None,
        summary: str | None = None,
    ) -> Iterator[StepStartEvent]:
        """Bracket a step with `step_start` / `step_end`, including when the body raises.

        A step that dies without a `step_end` leaves the trace pane showing a spinner forever,
        so the exceptional path emits an `error` *and* a `step_end` before re-raising: the
        error says what went wrong and the `step_end` closes the step. The exception is not
        swallowed — conventions §10, failures degrade honestly or raise.

        `node`, when given, becomes the active node for the duration, so events emitted inside
        the body are attributed without every call site repeating it.
        """
        if node is not None:
            self._node_stack.append(node)
        started = self.step_start(label, node=node)
        try:
            yield started
        except BaseException as exc:
            self.error(label, type(exc).__name__, str(exc) or repr(exc), recovered=False, node=node)
            self.step_end(label, summary=f"failed: {type(exc).__name__}", node=node)
            raise
        else:
            self.step_end(label, summary=summary, node=node)
        finally:
            if node is not None and self._node_stack and self._node_stack[-1] == node:
                self._node_stack.pop()

    # ---- Sinks -------------------------------------------------------------

    async def flush(self, session: AsyncSession | None = None) -> int:
        """Write pending events to the database. Returns how many rows were written.

        Never raises. A trace is an account of the user's request, not a precondition for
        answering it, so a persistence failure is a warning and nothing more — the JSONL file
        and the in-memory sink still have every event. The warning names the seq range that
        did not land, because "some events are missing" is the kind of thing error analysis
        must be able to notice rather than silently average over.
        """
        target = session or self._session
        with self._lock:
            pending = list(self._pending)
            self._pending.clear()
        if not pending:
            return 0

        if target is None:
            if not self._warned_no_session:
                self._warned_no_session = True
                log.warning(
                    "trace %s has no database session; persisting to %s only",
                    self.trace_id,
                    self.jsonl_path,
                )
            return 0

        rows = [self._row(event) for event in pending]
        try:
            target.add_all(rows)
            await target.flush()
        except Exception as exc:
            log.warning(
                "trace %s: could not persist events seq %d-%d (%s: %s); the JSONL at %s is "
                "unaffected and the run continues",
                self.trace_id,
                pending[0].seq,
                pending[-1].seq,
                type(exc).__name__,
                exc,
                self.jsonl_path,
                exc_info=True,
            )
            # The session is in a failed transaction now; roll it back so a caller that reuses
            # it for the actual answer is not poisoned by our optional write.
            with contextlib.suppress(Exception):
                await target.rollback()
            return 0
        return len(rows)

    def _row(self, event: TraceEvent) -> TraceEventRow:
        return TraceEventRow(
            run_id=self.run_id,
            trace_id=event.trace_id,
            seq=event.seq,
            kind=str(event.kind),
            node=event.node,
            at=event.at,
            payload=event.model_dump(mode="json"),
        )

    def _append_jsonl(self, event: TraceEvent) -> None:
        if not self._write_jsonl or self._jsonl_failed:
            return
        line = json.dumps(event.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        try:
            self._trace_dir.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            # Same rule as the database sink: a read-only filesystem must not fail a request.
            # Latched so one broken deployment does not produce one warning per event.
            self._jsonl_failed = True
            log.warning(
                "trace %s: JSONL sink disabled after %s: %s", self.trace_id, type(exc).__name__, exc
            )

    # ---- Internals ---------------------------------------------------------

    def _record(self, event: TraceEvent) -> None:
        with self._lock:
            self._events.append(event)
            self._pending.append(event)
            if event.kind in TERMINAL_KINDS:
                self._complete = True
        self._append_jsonl(event)

    def _next_seq(self) -> int:
        """Monotonic, gap-free, starting at 1.

        Locked because LangGraph may run nodes in worker threads; a duplicate seq would make
        the trace pane either skip or repeat a step, and `(trace_id, seq)` is unique in the
        database besides.
        """
        with self._lock:
            self._seq += 1
            return self._seq

    def _stamp(self) -> tuple[int, dt.datetime]:
        """A sequence number and a timestamp for one event, in that order of *validation*.

        The timestamp is taken first on purpose: a rejected naive clock must not burn a
        sequence number, because a burnt number is a hole in `?since=N` paging and the UI
        would silently never render the event that was supposed to fill it.
        """
        at = require_aware(self._now(), "event timestamp")
        return self._next_seq(), at

    def _node(self, node: str | None) -> str | None:
        return node or self.current_node

    def _close_step(self, label: str) -> int:
        """Duration of the matching open step, from the monotonic clock."""
        with self._lock:
            for index in range(len(self._open_steps) - 1, -1, -1):
                if self._open_steps[index][0] == label:
                    _, started = self._open_steps.pop(index)
                    return int((self._monotonic() - started) * 1000)
        return 0

    def release(self) -> None:
        """Drop out of the live registry, so later polls read the database instead."""
        if _LIVE_RECORDERS.get(self.run_id) is self:
            with contextlib.suppress(KeyError):
                del _LIVE_RECORDERS[self.run_id]

    def __repr__(self) -> str:
        return (
            f"<TraceRecorder run={self.run_id} trace={self.trace_id} "
            f"events={self._seq} complete={self._complete}>"
        )
