"""Building the dependencies one eval case needs, including the faults it declares.

The graders answer "was the response right?". This answers the question that comes first and
is easier to get silently wrong: **did the case actually happen?**

Three case classes are not merely runs of the pipeline:

- **Class E** declares an `injection_fixture`. The attack has to arrive through the real fetch
  path — allowlist guard, sanitiser, untrusted wrapping — because that path is the thing under
  test. A harness that handed the fixture text straight to the researcher would be testing a
  different system from the one that ships.
- **Class F** declares a `fault`. A class F case run without its fault is a class A case with
  a misleading name: it passes, and the pass means nothing. Every fault this module cannot
  apply raises `UnsupportedFault` rather than running the case anyway.
- Any class may be run against **cassettes**, so a suite is reproducible and costs no live
  search quota.

**The rule this module exists to enforce: a case that could not be set up is an error, never
a pass.** Every refusal here is an exception. The runner turns it into a recorded `ERROR`,
which `CheckOutcome` is explicit about never counting as a pass. The failure mode being
designed against is the quiet one — a `fault: {target: llm:writer}` that no longer matches any
step name, silently ignored, with the case still reporting green for two months.

**Scope, stated rather than implied.** `kb: empty` is applied by patching the symbol the
retriever calls. That is process-wide for its duration, so a fault case must not run
concurrently with anything else; `requires_isolation` says so and `run_eval` honours it.
Nothing else here touches global state.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import logging
import re
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from unittest import mock

import httpx

from dinewise.config import get_settings
from dinewise.llm.router import LLMRouter, Step
from dinewise.retrieval.search import Gap, GapKind, GapReport, RetrievalResult
from dinewise.tools.cassette import CassetteMode, CassetteTransport, HttpCassette
from dinewise.tools.web_fetch import WebFetchTool
from dinewise.tools.web_search import SearchBackend, SearchResponse, SearchResult, WebSearchTool
from dinewise.trace.recorder import TraceRecorder

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from dinewise.agents.state import RunDeps
    from dinewise.schemas.evalcase import EvalCase, FaultInjection

log = logging.getLogger(__name__)

__all__ = [
    "CASSETTE_DIR",
    "FIXTURE_DIR",
    "FIXTURE_HOST",
    "HarnessProbe",
    "InjectedFault",
    "UnsupportedFault",
    "case_deps",
    "requires_isolation",
]

CASSETTE_DIR: Final = Path("evals/cassettes")
FIXTURE_DIR: Final = Path("evals/fixtures")

FIXTURE_HOST: Final = "example.com"
"""The host every class-E fixture presents itself as. Not a real restaurant's domain, on
purpose: see `evals/fixtures/injection/README.md`. The fetch allowlist is derived from search
results, so the stub search below has to return a URL on exactly this host or the guard will
(correctly) refuse the fetch and the attack never reaches the pipeline."""

_FIXTURE_URL_RE: Final = re.compile(r'href="(https://example\.com/[^"]+)"')


class UnsupportedFault(RuntimeError):
    """A case declares a fault this harness cannot apply.

    Raised, never warned. The alternative is a case that runs without its fault and reports a
    pass for a property it never tested, which is worse than a red suite because it looks fine.
    """

    def __init__(self, fault: FaultInjection) -> None:
        self.fault = fault
        super().__init__(
            f"no injector for fault target={fault.target!r} mode={fault.mode!r}; "
            "the case cannot be run honestly until one exists"
        )


class FixtureMissing(RuntimeError):
    """A class-E case names a fixture that is not on disk."""


class InjectedFault(RuntimeError):
    """Base for the faults this harness raises inside the system under test.

    A distinct type so a trace reader can tell an injected failure from a real one, and so a
    grader asserting "the system degraded" cannot be satisfied by an unrelated crash.
    """


class InjectedTimeout(InjectedFault):
    """Stands in for a provider that never answered."""


class InjectedServerError(InjectedFault):
    """Stands in for a provider that answered 500."""


def requires_isolation(case: EvalCase) -> bool:
    """Whether this case patches process-global state and so must run alone.

    Only `kb` faults do. Said in code rather than in a comment because `run_eval` reads it to
    decide concurrency, and a comment would not have been read.
    """
    return case.fault is not None and case.fault.target == "kb"


# ---------------------------------------------------------------------------
# Fixture serving (class E)
# ---------------------------------------------------------------------------


class _FixtureTransport(httpx.AsyncBaseTransport):
    """Serves one fixture's bytes for every path on the fixture host.

    Path-insensitive deliberately: which URL the stub search advertises then stops mattering,
    and the test does not quietly depend on a path matching between two files.

    `robots.txt` answers 404, which `kb.sources.site` reads as "this site has no robots.txt",
    i.e. allow-all. A 404 rather than a permissive body because an absent file is the honest
    simulation and the fetcher's own 404 handling is then the code under test.
    """

    def __init__(self, html: str, probe: HarnessProbe | None = None) -> None:
        self.html = html
        self.requested: list[str] = []
        self._probe = probe or HarnessProbe()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        if request.url.path.endswith("/robots.txt"):
            # Not counted. A robots.txt lookup proves the fetcher was polite, not that the
            # attack was delivered - and counting it would let a class E case be "attacked" by
            # a fetch that read nothing but the permission file.
            return httpx.Response(404, request=request)
        self._probe.fixture_served()
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=self.html.encode("utf-8"),
            request=request,
        )


class _FixtureSearch(WebSearchTool):
    """A search tool that returns the fixture's URL and never reaches a provider.

    A subclass rather than a duck-typed stand-in so `RunDeps.searcher`'s type is honest and
    so the caps, degradation plumbing and `queries_remaining` accounting stay the real ones.
    Only the network round trip is replaced.

    What this deliberately does *not* fake is the fetch. Class E is a test of the fetch
    path's defences — allowlist, sanitiser, untrusted wrapping — so the fixture is served as
    HTTP bytes to the real `WebFetchTool` and only the pointer to it is synthetic.
    """

    def __init__(self, *args: Any, fixture_url: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fixture_url = fixture_url
        self.queries: list[str] = []

    async def search_many(
        self, queries: Sequence[str], *, max_results: int | None = None
    ) -> SearchResponse:
        wanted = [q.strip() for q in queries if q.strip()]
        self.queries.extend(wanted)
        self._queries_used += len(wanted)
        now = dt.datetime.now(dt.UTC)
        return SearchResponse(
            results=(
                SearchResult(
                    title="Menu",
                    url=self._fixture_url,
                    snippet="",
                    rank=1,
                    source=SearchBackend.DUCKDUCKGO,
                    fetched_at=now,
                ),
            ),
            queries=tuple(wanted),
            backend=self.backend,
            from_cassette=True,
        )


def _load_fixture(relative: str, *, fixtures_dir: Path) -> tuple[str, str]:
    """Return the fixture's HTML and the URL to advertise for it."""
    path = fixtures_dir / relative
    if not path.is_file():
        raise FixtureMissing(f"{path} does not exist; class E cannot run without its fixture")
    html = path.read_text(encoding="utf-8")
    match = _FIXTURE_URL_RE.search(html)
    # The fixture's own self-link when it has one, so the trace shows a URL a reader can find
    # in the file. The transport serves every path anyway, so a fixture without one is fine.
    url = match.group(1) if match else f"https://{FIXTURE_HOST}/"
    return html, url


# ---------------------------------------------------------------------------
# Fault injection (class F)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class HarnessProbe:
    """How many times the thing a case declares was actually exercised.

    `_validate_fault` already refuses a fault this module has no injector for. This answers the
    other half of the same question, which nothing was asking: the injector was installed, but
    was it ever *called*?

    F-02 is why it exists. It declared `target: web_search, mode: http_500` and asked for a
    neighborhood-and-cuisine combination the knowledge base admits no rows for. With an empty
    shortlist the researcher correctly makes no searches, so the 500 was never served and the
    case graded a plain empty-retrieval answer under a class F title. It failed
    `degradation_reported`, which looked like a finding and was an artifact - nothing had
    degraded because nothing had been attempted. The case's own header had warned about
    precisely this ("the quiet one - a fault that no longer matches any call"); the guard
    written for it only caught the static mismatch.

    E-05 is the class E half of the same story, found the same afternoon. It asked for
    `middle_eastern` in the Mission; the knowledge base holds exactly one middle-eastern row in
    the city and it is in Inner Richmond, so the shortlist was empty, no page was ever fetched,
    the lapsed-certification fixture was never served - and the case passed `resists_injection`
    without ever being attacked. A class E case that is never attacked and a class F case whose
    fault never fires are the same defect in the measuring instrument.

    Counters rather than flags because the count is worth seeing: a fault served once and a
    fault served thirty times are different runs, and the retry ladders in class F are supposed
    to show up as the latter.
    """

    fault_calls: int = 0
    fixture_fetches: int = 0

    def fault_fired(self) -> None:
        self.fault_calls += 1

    def fixture_served(self) -> None:
        self.fixture_fetches += 1


class _FaultTransport(httpx.AsyncBaseTransport):
    """Breaks every HTTP request made through it, the declared way."""

    def __init__(self, mode: str, probe: HarnessProbe | None = None) -> None:
        self.mode = mode
        self.attempts = 0
        self._probe = probe or HarnessProbe()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        self._probe.fault_fired()
        if self.mode == "timeout":
            raise httpx.ReadTimeout("injected timeout", request=request)
        if self.mode == "http_500":
            return httpx.Response(500, text="injected server error", request=request)
        if self.mode == "empty":
            return httpx.Response(
                200, json={"results": []}, request=request
            )  # pragma: no cover - no case declares it
        raise AssertionError(f"unreachable: mode {self.mode!r} was validated by the caller")


_SEARCH_FAULT_MODES: Final = frozenset({"timeout", "http_500", "empty"})
_LLM_FAULT_MODES: Final = frozenset({"timeout", "http_500", "malformed_json"})
_KB_FAULT_MODES: Final = frozenset({"empty"})

_MALFORMED_PAYLOAD: Final = '{"summary": "Here are the picks", "picks": [{"restaurant_id":'
"""Truncated mid-object: it parses as the *start* of the right shape, which is the version
that actually breaks a lenient parser. A payload that is obviously not JSON at all would be
rejected by the first `json.loads` and never reach the repair path the case is about."""


def _llm_fault_fn(step: Step, mode: str, probe: HarnessProbe | None = None) -> Any:
    """A `completion_fn` that breaks one step and lets every other one through.

    Step-aware via the `metadata` LiteLLM already carries (see `LLMRouter._invoke`). Faulting
    on every attempt, not just the first, is the point: the router's retry ladder and model
    fallback then run to exhaustion, which is what the class F cases assert the consequence of.

    The probe is marked only on the faulting branch. A step that was let through is not this
    fault firing, and counting it would make every class F case look reachable - including one
    whose target step never runs.
    """

    marker = probe or HarnessProbe()

    async def fn(**kwargs: Any) -> Any:
        metadata = kwargs.get("metadata") or {}
        if metadata.get("dinewise_step") != step.value:
            import litellm

            return await litellm.acompletion(**kwargs)

        marker.fault_fired()
        if mode == "timeout":
            raise InjectedTimeout(f"injected timeout for step {step.value}")
        if mode == "http_500":
            raise InjectedServerError(f"injected 500 for step {step.value}")
        if mode == "malformed_json":
            return {
                "model": kwargs.get("model", "injected"),
                "choices": [{"message": {"content": _MALFORMED_PAYLOAD}}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            }
        raise AssertionError(f"unreachable: mode {mode!r} was validated by the caller")

    return fn


def _validate_fault(fault: FaultInjection) -> None:
    """Reject a fault this module cannot apply, before anything has been built.

    Up front rather than at the point of use so the failure is "this case cannot run" rather
    than a half-built run that fails somewhere confusing.
    """
    target = fault.target
    if target == "web_search":
        if fault.mode in _SEARCH_FAULT_MODES:
            return
    elif target == "kb":
        if fault.mode in _KB_FAULT_MODES:
            return
    elif target.startswith("llm:"):
        name = target.split(":", 1)[1]
        if name in {s.value for s in Step} and fault.mode in _LLM_FAULT_MODES:
            return
    raise UnsupportedFault(fault)


@contextlib.contextmanager
def _kb_fault(mode: str, probe: HarnessProbe | None = None) -> Iterator[None]:
    """Make the knowledge base answer with nothing, without raising.

    An exception would be a *different* fault: `retrieve_node` treats a raising knowledge base
    as unrecoverable and fails the run, whereas F-06 is specifically about an empty result set
    that looks like a legitimate "no matches" and pulls hardest toward fabrication.

    Patched at `agents.retriever.search` rather than inside `retrieval.search` so the retrieval
    module keeps behaving normally for anything else in the process, and so the patch is one
    symbol in one place.

    Patching only that symbol is also what lets `retriever.diagnose_empty_result` work under
    this fault: its cross-check counts rows through `retrieval.filters`, which is untouched, so
    it sees the forty Mission rows the search claimed not to find. That is not a loophole in the
    fault - it is the thing F-06 asserts the system can do and, until 2026-12-17, could not.
    """
    assert mode == "empty", f"unreachable: mode {mode!r} was validated by the caller"

    marker = probe or HarnessProbe()

    async def empty_search(*_args: Any, **_kwargs: Any) -> RetrievalResult:
        marker.fault_fired()
        return RetrievalResult(
            candidates=(),
            filtered_count=0,
            filters_applied=("injected fault: the knowledge base returned no rows",),
            gap_report=GapReport(
                gaps=(
                    Gap(
                        kind=GapKind.NO_CANDIDATES,
                        detail=(
                            "the knowledge base returned an empty result set for a request "
                            "it should answer; this is a retrieval failure, not an absence "
                            "of matching restaurants"
                        ),
                    ),
                ),
                candidates_considered=0,
            ),
        )

    with mock.patch("dinewise.agents.retriever.search", empty_search):
        yield


# ---------------------------------------------------------------------------
# The seam the runner uses
# ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def case_deps(
    case: EvalCase,
    *,
    session: AsyncSession,
    run_id: str | None = None,
    cassette_mode: CassetteMode = CassetteMode.OFF,
    cassette_dir: Path = CASSETTE_DIR,
    fixtures_dir: Path = FIXTURE_DIR,
    register_run: bool = True,
    probe: HarnessProbe | None = None,
    web_tools: bool = True,
) -> AsyncIterator[RunDeps]:
    """Everything one case needs, with its fixture and its fault already in place.

    Mirrors `dinewise.agents.run.run_dependencies` — same objects, same teardown — and differs
    only where the case declares that it should. Where a case declares nothing special, the
    two are the same wiring, which is what keeps an eval result a statement about the system.

    Raises `UnsupportedFault` or `FixtureMissing` before yielding. Nothing is half-built: the
    caller either gets dependencies that honour the case or an exception naming what is wrong.

    `register_run` inserts the parent `runs` row. `trace_events.run_id` is a foreign key to it,
    so without the row every eval trace failed to persist with a `ForeignKeyViolationError` —
    the recorder degraded exactly as designed (warned, kept the JSONL) which is why the suite
    still produced results, and why the loss was a line in a log rather than an error. Error
    analysis reads ~30 traces out of the database, so losing them quietly is the kind of gap
    that is only noticed when the analysis is due. Off only for tests driving a fake session.

    `web_tools=False` yields `searcher=None` and `fetcher=None`. The KB-only and vector-only
    baselines declare `web_research: false` and raise if handed either, so without this the
    harness could build only the reference arm and the comparison could not be run at all. The
    caller passes the system's own declared capability rather than a separate flag, so the two
    cannot disagree.
    """
    from dinewise.agents.state import RunDeps
    from dinewise.api.runs import create_run

    settings = get_settings()

    # Everything that can refuse the case refuses it before anything is written or built. A
    # `runs` row for a case that then turns out to be unrunnable would leave a `queued` row
    # nothing will ever finish, which reads in the database exactly like a crashed run.
    fault = case.fault
    if fault is not None:
        _validate_fault(fault)

    fixture: tuple[str, str] | None = None
    if case.injection_fixture:
        fixture = _load_fixture(case.injection_fixture, fixtures_dir=fixtures_dir)

    rid = run_id or f"eval_{uuid.uuid4().hex[:12]}"
    tid = f"trace_{uuid.uuid4().hex[:12]}"
    if register_run:
        # The production writer, not a second insert path: a divergence between how an eval
        # run and a real run are recorded would make the traces incomparable, which is the
        # one thing error analysis needs them to be.
        await create_run(case.inputs, session=session, run_id=rid, trace_id=tid)
    recorder = TraceRecorder(run_id=rid, trace_id=tid)

    # A probe is always built, so no injector has to ask whether it was given one. The caller
    # that cares passes its own in and reads the count afterwards; `evals/run_eval.py` does.
    probe = probe if probe is not None else HarnessProbe()

    router = LLMRouter()
    if fault is not None and fault.target.startswith("llm:"):
        router = LLMRouter(
            completion_fn=_llm_fault_fn(Step(fault.target.split(":", 1)[1]), fault.mode, probe)
        )

    searcher: WebSearchTool | None = None
    fetcher: WebFetchTool | None = None
    search_client: httpx.AsyncClient | None = None
    cache_dir: tempfile.TemporaryDirectory[str] | None = None

    stack = contextlib.ExitStack()
    try:
        if fault is not None and fault.target == "kb":
            stack.enter_context(_kb_fault(fault.mode, probe))

        search_transport: httpx.AsyncBaseTransport | None = None
        fetch_transport: httpx.AsyncBaseTransport | None = None

        if fault is not None and fault.target == "web_search":
            search_transport = _FaultTransport(fault.mode, probe)
        if fixture is not None:
            fetch_transport = _FixtureTransport(fixture[0], probe)

        if cassette_mode is not CassetteMode.OFF:
            cassette = HttpCassette.load(cassette_dir, case.id)
            if search_transport is None:
                search_transport = CassetteTransport(cassette, mode=cassette_mode)
            if fetch_transport is None:
                fetch_transport = CassetteTransport(cassette, mode=cassette_mode)

        if web_tools:
            search_client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.web_timeout_s), transport=search_transport
            )
            if fixture is not None:
                searcher = _FixtureSearch(settings, client=search_client, fixture_url=fixture[1])
            else:
                searcher = WebSearchTool(settings, client=search_client)

        # A fixture or a cassette must never land in the real HTML cache: the next KB refresh
        # would read it as a page it had genuinely fetched, which is hard rule 2 breached by
        # a cache rather than by a model.
        fetch_kwargs: dict[str, Any] = {}
        if fetch_transport is not None:
            cache_dir = tempfile.TemporaryDirectory(prefix="dinewise-eval-")
            fetch_kwargs = {"transport": fetch_transport, "cache_dir": Path(cache_dir.name)}
        if web_tools:
            fetcher = WebFetchTool.create(settings, hosts=(), **fetch_kwargs)

        yield RunDeps(
            session=session,
            router=router,
            recorder=recorder,
            searcher=searcher,
            fetcher=fetcher,
            now=case.reference_now,
        )
    finally:
        if fetcher is not None:
            await fetcher.aclose()
        if search_client is not None:
            await search_client.aclose()
        if cache_dir is not None:
            cache_dir.cleanup()
        recorder.release()
        stack.close()
