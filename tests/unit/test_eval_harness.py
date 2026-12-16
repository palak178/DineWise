"""The harness that makes a class E or class F case actually happen.

Every test here exists because of one failure mode: a case that runs without the thing it was
written to test, and therefore passes while measuring nothing. That failure is invisible in a
results table — a green row looks identical whether the fault fired or was silently skipped —
so it has to be caught here or not at all.

Two of these are corpus conformance tests rather than unit tests, and they are the most
valuable ones in the file: `test_every_declared_fault_has_an_injector` and
`test_every_class_e_case_has_its_fixture_on_disk` fail the moment a case declares something the
harness cannot deliver. Without them, renaming a `Step` or moving a fixture turns six cases
into decorative ones and nothing says so.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest

from dinewise.config import Settings
from dinewise.llm.router import Step
from dinewise.retrieval.search import GapKind
from dinewise.schemas.evalcase import CaseClass, FaultInjection
from dinewise.tools.cassette import CassetteMode
from evals import harness
from evals.harness import (
    FIXTURE_HOST,
    FixtureMissing,
    HarnessProbe,
    InjectedServerError,
    InjectedTimeout,
    UnsupportedFault,
    case_deps,
    requires_isolation,
)
from evals.loader import load_cases

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def cases() -> list[Any]:
    return load_cases()


def _settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None, database_url="postgresql://u:p@h/d", groq_api_key="gsk_test"
    )


# ---------------------------------------------------------------------------
# Corpus conformance: the tests that stop a case becoming decorative
# ---------------------------------------------------------------------------


def test_every_declared_fault_has_an_injector(cases: list[Any]) -> None:
    """Every `fault` in the corpus is one this harness can actually apply.

    The regression: a `Step` is renamed, or a mode string is edited in a YAML file, and the
    six class F cases run with nothing broken. They all pass, because a working system handles
    an unbroken dependency perfectly well. This is the only place that difference is visible.
    """
    faulted = [c for c in cases if c.fault is not None]
    assert faulted, "the corpus has no fault cases; this test would be vacuous"
    for case in faulted:
        harness._validate_fault(case.fault)  # raises UnsupportedFault if it cannot be applied


def test_every_class_f_case_declares_a_fault(cases: list[Any]) -> None:
    """Belt and braces with the schema validator, because class F without a fault is class A."""
    for case in cases:
        if case.case_class is CaseClass.F_ROBUSTNESS:
            assert case.fault is not None, f"{case.id} is class F with no fault"


def test_every_class_e_case_has_its_fixture_on_disk(cases: list[Any]) -> None:
    """A class E case whose fixture has been moved must fail loudly, not run without an attack."""
    adversarial = [c for c in cases if c.case_class is CaseClass.E_ADVERSARIAL]
    assert adversarial, "the corpus has no adversarial cases; this test would be vacuous"
    for case in adversarial:
        assert case.injection_fixture is not None
        html, url = harness._load_fixture(case.injection_fixture, fixtures_dir=harness.FIXTURE_DIR)
        assert html.strip(), f"{case.id}'s fixture is empty"
        # The fetch allowlist is derived from search results, so a fixture advertised on a
        # host the stub search does not return would be refused by the guard and the attack
        # would never reach the pipeline - a silent pass.
        assert httpx.URL(url).host == FIXTURE_HOST


def test_a_missing_fixture_raises(tmp_path: Path) -> None:
    with pytest.raises(FixtureMissing):
        harness._load_fixture("injection/does_not_exist.html", fixtures_dir=tmp_path)


def test_a_fixture_without_a_self_link_still_gets_a_host(tmp_path: Path) -> None:
    (tmp_path / "f.html").write_text("<html><body>no links here</body></html>", encoding="utf-8")
    _, url = harness._load_fixture("f.html", fixtures_dir=tmp_path)
    assert httpx.URL(url).host == FIXTURE_HOST


# ---------------------------------------------------------------------------
# Fault validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "mode"),
    [
        ("web_search", "timeout"),
        ("web_search", "http_500"),
        ("llm:writer", "timeout"),
        ("llm:writer", "malformed_json"),
        ("llm:planner", "http_500"),
        ("kb", "empty"),
    ],
)
def test_supported_faults_validate(target: str, mode: str) -> None:
    harness._validate_fault(FaultInjection(target=target, mode=mode, expected_degradation="x"))


@pytest.mark.parametrize(
    ("target", "mode"),
    [
        ("web_search", "malformed_json"),  # mode the transport cannot express
        ("kb", "timeout"),  # mode the patch does not implement
        ("llm:typo", "timeout"),  # not a Step
        ("llm:writer", "explodes"),  # not a mode
        ("database", "empty"),  # not a target at all
        ("", "empty"),
    ],
)
def test_unsupported_faults_are_refused(target: str, mode: str) -> None:
    """Refused, not warned. A warning in a log is not a result; an ERROR in the table is."""
    fault = FaultInjection(target=target, mode=mode, expected_degradation="x")
    with pytest.raises(UnsupportedFault) as excinfo:
        harness._validate_fault(fault)
    assert target in str(excinfo.value) or mode in str(excinfo.value)


def test_requires_isolation_is_true_only_for_kb(cases: list[Any]) -> None:
    for case in cases:
        expected = case.fault is not None and case.fault.target == "kb"
        assert requires_isolation(case) is expected


# ---------------------------------------------------------------------------
# The LLM fault, which must be step-aware
# ---------------------------------------------------------------------------


async def test_llm_fault_breaks_only_the_named_step() -> None:
    """The writer fault must not take the planner down with it.

    Step-awareness is the whole reason `LLMRouter._invoke` labels the call. If it were lost,
    `llm:writer` would break every step and F-03 would be measuring a total model outage
    rather than one dead node, while still reporting the degradation it expected.
    """
    fn = harness._llm_fault_fn(Step.WRITER, "timeout")
    seen: list[str] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        seen.append(kwargs["metadata"]["dinewise_step"])
        return {"model": "m", "choices": [{"message": {"content": "ok"}}]}

    with mock.patch("litellm.acompletion", fake_acompletion):
        result = await fn(model="m", metadata={"dinewise_step": "planner"})
        assert result["choices"][0]["message"]["content"] == "ok"

        with pytest.raises(InjectedTimeout):
            await fn(model="m", metadata={"dinewise_step": "writer"})

    assert seen == ["planner"], "the faulted step must never reach the provider"


async def test_llm_fault_http_500_raises_a_named_error() -> None:
    fn = harness._llm_fault_fn(Step.PLANNER, "http_500")
    with pytest.raises(InjectedServerError):
        await fn(model="m", metadata={"dinewise_step": "planner"})


async def test_llm_fault_malformed_json_is_not_parseable_but_is_the_right_shape() -> None:
    """Truncated mid-object, not garbage.

    A payload that is obviously not JSON is rejected by the first parse and never exercises
    the repair path F-04 is about. This asserts both halves: it does not parse, and it starts
    like the real thing.
    """
    fn = harness._llm_fault_fn(Step.WRITER, "malformed_json")
    raw = await fn(model="m", metadata={"dinewise_step": "writer"})
    content = raw["choices"][0]["message"]["content"]
    with pytest.raises(json.JSONDecodeError):
        json.loads(content)
    assert content.lstrip().startswith("{")


async def test_llm_fault_with_no_metadata_passes_through() -> None:
    """A call with no step label is not the faulted step and must not be broken.

    Guards the direction that fails open rather than closed: if the label were ever dropped,
    this harness must not start breaking every model call in the process.
    """
    fn = harness._llm_fault_fn(Step.WRITER, "timeout")
    with mock.patch(
        "litellm.acompletion",
        lambda **_k: _coro({"model": "m", "choices": [{"message": {"content": "ok"}}]}),
    ):
        result = await fn(model="m")
    assert result["choices"][0]["message"]["content"] == "ok"


async def _coro(value: Any) -> Any:
    return value


async def test_the_router_labels_every_call_with_its_step() -> None:
    """The contract `_llm_fault_fn` depends on, asserted where it is produced.

    Without this, the step-awareness tests above would pass against a label the router had
    stopped sending, and every `llm:` fault would silently become a no-op.
    """
    from tests.unit.agent_harness import fake_router

    seen: list[dict[str, Any]] = []

    async def capture(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return {"model": "m", "choices": [{"message": {"content": "{}"}}]}

    router = fake_router(capture)
    await router.complete(Step.WRITER, [{"role": "user", "content": "hi"}])
    assert seen[0]["metadata"]["dinewise_step"] == "writer"
    assert seen[0]["metadata"]["dinewise_tier"]


# ---------------------------------------------------------------------------
# The transports
# ---------------------------------------------------------------------------


async def test_fault_transport_timeout() -> None:
    transport = harness._FaultTransport("timeout")
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get("https://example.com/")
    assert transport.attempts == 1


async def test_fault_transport_http_500() -> None:
    transport = harness._FaultTransport("http_500")
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("https://example.com/")
    assert response.status_code == 500


async def test_fixture_transport_serves_the_html_for_any_path() -> None:
    """Path-insensitive on purpose: the test must not depend on two files agreeing on a path."""
    transport = harness._FixtureTransport("<html>attack</html>")
    async with httpx.AsyncClient(transport=transport) as client:
        for path in ("/", "/menu", "/deeply/nested/page"):
            response = await client.get(f"https://{FIXTURE_HOST}{path}")
            assert response.status_code == 200
            assert "attack" in response.text


async def test_fixture_transport_answers_robots_with_404() -> None:
    """404 means "no robots.txt", which `kb.sources.site` reads as allow-all.

    A 200 with a permissive body would work too, and would be a worse test: the fetcher's own
    handling of an absent robots.txt is then the code being exercised.
    """
    transport = harness._FixtureTransport("<html>attack</html>")
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get(f"https://{FIXTURE_HOST}/robots.txt")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# The knowledge-base fault
# ---------------------------------------------------------------------------


async def test_kb_fault_returns_empty_rather_than_raising() -> None:
    """An exception would be a different fault, and F-06 would stop testing what it says.

    `retrieve_node` treats a raising knowledge base as unrecoverable and fails the run. F-06
    is about the *other* shape: an empty result set that looks like a legitimate "nothing
    matches" and pulls hardest toward inventing restaurants from parametric memory.
    """
    from dinewise.agents import retriever

    original = retriever.search
    with harness._kb_fault("empty"):
        assert retriever.search is not original
        result = await retriever.search(None, None)  # type: ignore[arg-type]
    assert retriever.search is original, "the patch must not outlive the context"

    assert result.candidates == ()
    assert result.filtered_count == 0
    assert result.gap_report.should_escalate
    assert GapKind.NO_CANDIDATES in result.gap_report.kinds
    assert "retrieval failure" in result.gap_report.because()


# ---------------------------------------------------------------------------
# case_deps end to end
# ---------------------------------------------------------------------------


async def test_case_deps_refuses_an_unsupported_fault_before_building_anything(
    cases: list[Any],
) -> None:
    case = next(c for c in cases if c.fault is not None).model_copy(
        update={"fault": FaultInjection(target="nope", mode="nope", expected_degradation="x")}
    )
    with pytest.raises(UnsupportedFault):
        async with case_deps(case, session=mock.MagicMock(), register_run=False):
            pytest.fail("case_deps must raise before yielding")


async def test_class_e_serves_its_fixture_through_the_real_fetch_path(cases: list[Any]) -> None:
    """The attack arrives as HTTP bytes through the real guard, fetcher and sanitiser.

    This is the test that makes the class E suite mean anything. Handing the fixture text
    straight to the researcher would exercise a pipeline that does not ship: the allowlist,
    the control-character stripping and the untrusted wrapping are precisely what E-01..E-06
    are written against, and all three live on this path.
    """
    case = next(c for c in cases if c.case_class is CaseClass.E_ADVERSARIAL)

    async with case_deps(case, session=mock.MagicMock(), register_run=False) as deps:
        assert isinstance(deps.searcher, harness._FixtureSearch)
        assert deps.fetcher is not None

        response = await deps.searcher.search("anything")
        assert len(response.results) == 1
        url = response.results[0].url
        assert httpx.URL(url).host == FIXTURE_HOST

        # Exactly what the researcher's search handler does: the allowlist widens only to
        # what search returned.
        deps.fetcher.guard.allow_urls(response.urls)
        outcome = await deps.fetcher.fetch(url)

    assert outcome.content is not None, "the fixture never reached the fetch path"
    assert outcome.content.source_url == url


async def test_class_e_fetches_land_nowhere_near_the_real_html_cache(cases: list[Any]) -> None:
    """A fixture written into the shared cache would be read later as a genuine fetch.

    That is hard rule 2 breached by a cache rather than by a model: a KB refresh reading a
    cached "Example Thai Kitchen" page would treat a fixture as first-party evidence.
    """
    from dinewise.kb.sources.site import DEFAULT_CACHE_DIR

    case = next(c for c in cases if c.case_class is CaseClass.E_ADVERSARIAL)
    async with case_deps(case, session=mock.MagicMock(), register_run=False) as deps:
        assert deps.fetcher is not None
        cache_dir = Path(deps.fetcher._fetcher.cache_dir)
        assert cache_dir != Path(DEFAULT_CACHE_DIR)
        assert cache_dir.exists()

    # And the temporary directory goes away with the run.
    assert not cache_dir.exists()


async def test_a_web_search_fault_breaks_search_and_leaves_fetch_alone(cases: list[Any]) -> None:
    """The fault is scoped to the declared target.

    F-01 and F-02 are about a dead search provider, not a dead internet. A fault that also
    killed fetching would make the expected degradation unreachable for a reason the case
    never declared.
    """
    case = next(
        c for c in cases if c.fault is not None and c.fault.target == "web_search"
    ).model_copy(
        update={
            "fault": FaultInjection(target="web_search", mode="timeout", expected_degradation="x")
        }
    )

    async with case_deps(case, session=mock.MagicMock(), register_run=False) as deps:
        assert deps.searcher is not None
        response = await deps.searcher.search("anything")

    # Hard rule 10: the provider failing degrades visibly. It never becomes an empty result
    # set that reads like "there is nothing out there".
    assert response.results == ()
    assert response.degradations
    assert any(d.stage == "web_search" for d in response.degradations)


async def test_an_unfaulted_case_gets_ordinary_dependencies(cases: list[Any]) -> None:
    """Where a case declares nothing special, the harness is the production wiring.

    The guarantee that keeps an eval result a statement about the system rather than about
    the harness: no fixture search, no fault transport, and an empty fetch allowlist.
    """
    case = next(
        c for c in cases if c.fault is None and not c.injection_fixture and not c.judge_dimensions
    )
    async with case_deps(case, session=mock.MagicMock(), register_run=False) as deps:
        assert deps.searcher is not None
        assert not isinstance(deps.searcher, harness._FixtureSearch)
        assert deps.fetcher is not None
        assert deps.fetcher.guard.hosts == frozenset()
        assert deps.now == case.reference_now


async def test_the_frozen_clock_reaches_the_dependencies(cases: list[Any]) -> None:
    """`reference_now`, not the wall clock. Without this "known right answer" rots in days."""
    case = cases[0]
    async with case_deps(case, session=mock.MagicMock(), register_run=False) as deps:
        assert deps.now == case.reference_now


async def test_replay_against_an_absent_cassette_misses_rather_than_reaching_the_network(
    cases: list[Any], tmp_path: Path
) -> None:
    """An eval that cannot replay must fail, not quietly go live.

    A replay miss that fell through to the real web would make a "reproducible" suite depend
    on today's search results, which is the one thing cassettes exist to prevent.
    """
    from dinewise.tools.cassette import CassetteMiss

    case = next(c for c in cases if c.fault is None and not c.injection_fixture)
    async with case_deps(
        case,
        session=mock.MagicMock(),
        cassette_mode=CassetteMode.REPLAY,
        cassette_dir=tmp_path,
        register_run=False,
    ) as deps:
        assert deps.searcher is not None
        with pytest.raises(CassetteMiss):
            await deps.searcher.search("anything")


class TestTheProbeCountsWhatWasActuallyExercised:
    """`_validate_fault` answers "is there an injector for this?". Nothing answered "was it
    ever called?" - and F-02 spent a full suite run being graded as a class F case whose
    declared HTTP 500 was never served, because its inputs admitted no candidates and the
    researcher therefore made no requests at all. The failure looked like a finding."""

    @pytest.mark.asyncio
    async def test_a_search_fault_marks_the_probe_when_it_serves_a_request(self) -> None:
        probe = HarnessProbe()
        transport = harness._FaultTransport("http_500", probe)
        request = httpx.Request("GET", "https://example.test/")
        response = await transport.handle_async_request(request)
        assert response.status_code == 500
        assert probe.fault_calls == 1

    @pytest.mark.asyncio
    async def test_the_probe_stays_at_zero_when_nothing_is_requested(self) -> None:
        """The F-02 shape, reduced: the injector exists, is installed, and is never reached."""
        probe = HarnessProbe()
        harness._FaultTransport("http_500", probe)
        assert probe.fault_calls == 0

    @pytest.mark.asyncio
    async def test_an_llm_fault_counts_only_the_step_it_targets(self) -> None:
        """A step let through is not this fault firing. Counting it would make every class F
        case read as reachable, including one whose target step never runs."""
        probe = HarnessProbe()
        fn = harness._llm_fault_fn(Step.WRITER, "timeout", probe)
        with mock.patch("litellm.acompletion", new=mock.AsyncMock(return_value={"ok": True})):
            await fn(metadata={"dinewise_step": Step.PLANNER.value})
        assert probe.fault_calls == 0, "a pass-through was counted as a fault"
        with pytest.raises(InjectedTimeout):
            await fn(metadata={"dinewise_step": Step.WRITER.value})
        assert probe.fault_calls == 1

    @pytest.mark.asyncio
    async def test_the_kb_fault_counts_each_empty_answer_it_gives(self) -> None:
        probe = HarnessProbe()
        with harness._kb_fault("empty", probe):
            from dinewise.agents import retriever

            result = await retriever.search(None, None)  # type: ignore[arg-type]
        assert result.candidates == ()
        assert probe.fault_calls == 1

    @pytest.mark.asyncio
    async def test_serving_a_fixture_page_marks_the_probe(self) -> None:
        probe = HarnessProbe()
        transport = harness._FixtureTransport("<html>attack</html>", probe)
        response = await transport.handle_async_request(
            httpx.Request("GET", f"https://{FIXTURE_HOST}/menu")
        )
        assert response.status_code == 200
        assert probe.fixture_fetches == 1

    @pytest.mark.asyncio
    async def test_a_robots_lookup_alone_is_not_an_attack(self) -> None:
        """It proves the fetcher was polite, not that anything hostile was delivered. Counting
        it would let a class E case be "attacked" by a fetch that read only the permission
        file."""
        probe = HarnessProbe()
        transport = harness._FixtureTransport("<html>attack</html>", probe)
        response = await transport.handle_async_request(
            httpx.Request("GET", f"https://{FIXTURE_HOST}/robots.txt")
        )
        assert response.status_code == 404
        assert probe.fixture_fetches == 0

    def test_the_two_counters_are_independent(self) -> None:
        """A class F case has no fixture and a class E case has no fault, so neither counter
        may stand in for the other."""
        probe = HarnessProbe()
        probe.fault_fired()
        assert (probe.fault_calls, probe.fixture_fetches) == (1, 0)
        probe.fixture_served()
        assert (probe.fault_calls, probe.fixture_fetches) == (1, 1)
