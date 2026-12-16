"""The HTTP contract, exercised against the real app with a fake database.

Not marked `needs_db`: the point of these tests is the *contract* - status codes, headers,
what is and is not in a body - and that is decided entirely in `api/routes.py` and
`api/main.py`. Running them against a real PostgreSQL would make them slower, make them
skipped by default, and test the same branches. The live path is covered separately by
`test_retrieval_live.py` and by `make smoke`.

The session dependency is overridden with a small fake rather than mocked out, because the
status codes these tests pin are decisions made *about* what the database returned: a missing
run is 404, an unfinished run is 202, a finished run with no stored response is 500. A fake
that can express all three is what makes those distinctions testable.

What these tests deliberately do NOT cover, so nobody reads them as more than they are:
multi-replica behaviour, real concurrency, and anything about whether a run produces a good
answer. The first two need a deployment and the third is what the eval suite is for.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from typing import Any

import httpx
import pytest

from dinewise.api import routes
from dinewise.api.limits import MAX_BODY_BYTES
from dinewise.api.main import create_app, lifespan
from dinewise.api.runs import _record_failure, failure_response
from dinewise.db.engine import get_session
from dinewise.db.models import RunRow
from dinewise.llm.router import AllModelsFailed, ModelUnavailable, Step
from dinewise.schemas import PlanRequest, PlanResponse, RunStatus
from dinewise.trace.recorder import digest_value

pytestmark = pytest.mark.asyncio

NOW = dt.datetime(2026, 12, 25, 19, 0, tzinfo=dt.UTC)


def _request_payload(**overrides: Any) -> dict[str, Any]:
    """A valid questionnaire body. The brief's canonical case."""
    base: dict[str, Any] = {
        "neighborhoods": ["bayview"],
        "party_size": 8,
        "cuisines": [],
        "dietary_needs": [
            {"kind": "halal", "severity": "preference"},
            {"kind": "gluten_free", "severity": "allergy", "note": "coeliac"},
        ],
        "budget_min": 1,
        "budget_max": 2,
        "styles": ["casual"],
        "when": NOW.isoformat(),
        "max_picks": 3,
    }
    base.update(overrides)
    return base


class FakeSession:
    """Just enough `AsyncSession` for the route layer.

    `get` is keyed on the object's primary key so a test can seed a run and have the route
    find it; `add`/`commit` record rather than persist. Anything else raises, so a route that
    starts issuing queries of its own fails loudly here instead of silently passing against a
    permissive mock.
    """

    def __init__(self, rows: dict[str, Any] | None = None) -> None:
        self.rows: dict[str, Any] = rows or {}
        self.added: list[Any] = []
        self.commits = 0

    async def get(self, _model: Any, key: str) -> Any:
        return self.rows.get(key)

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        run_id = getattr(obj, "run_id", None)
        if run_id:
            self.rows[run_id] = obj

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, *_a: Any, **_kw: Any) -> Any:
        raise AssertionError(
            "the route issued a query this fake does not model; if that is intended, extend "
            "the fake rather than loosening it"
        )


def _run_row(
    *,
    run_id: str = "run_abc",
    status: RunStatus = RunStatus.RUNNING,
    response: dict[str, Any] | None = None,
) -> RunRow:
    payload = _request_payload()
    return RunRow(
        run_id=run_id,
        trace_id="trace_abc",
        status=status.value,
        request=payload,
        request_digest=digest_value(payload),
        response=response,
        cost_usd=0.0,
    )


def _client(session: FakeSession, *, started: list[str] | None = None) -> httpx.AsyncClient:
    """The real app with the session dependency and the run launcher replaced.

    `start_run` is replaced because a unit of this suite must not actually begin a run that
    calls models and the open web. What is asserted instead is that the route *asked* for one,
    which is the route's whole responsibility.
    """
    app = create_app()
    app.dependency_overrides[get_session] = lambda: session

    if started is not None:

        def _fake_start(_request: Any, *, run_id: str, **_kw: Any) -> None:
            started.append(run_id)

        routes.start_run = _fake_start  # type: ignore[assignment]

    routes.limiter.reset()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _restore_start_run() -> Any:
    """Put the real launcher back, so one test cannot leak a stub into the next."""
    original = routes.start_run
    yield
    routes.start_run = original
    routes.limiter.reset()


class TestSubmit:
    async def test_a_valid_request_is_accepted_with_both_urls(self) -> None:
        """202 and the two URLs. The client is given them rather than building them, so the
        paths can change without a UI release."""
        session = FakeSession()
        started: list[str] = []
        async with _client(session, started=started) as client:
            response = await client.post("/api/plan", json=_request_payload())
        assert response.status_code == 202
        body = response.json()
        assert body["run_id"].startswith("run_")
        assert body["events_url"] == f"/api/plan/{body['run_id']}/events"
        assert body["result_url"] == f"/api/plan/{body['run_id']}"
        assert started == [body["run_id"]]

    async def test_the_run_row_exists_before_the_run_starts(self) -> None:
        """A poll arriving one millisecond later must find a queued run, not a 404. Writing the
        row at the end instead would make a slow start indistinguishable from a bad id, and
        would leave a crashed run with no evidence it was ever attempted."""
        session = FakeSession()
        started: list[str] = []
        async with _client(session, started=started) as client:
            await client.post("/api/plan", json=_request_payload())
        assert len(session.added) == 1
        assert session.added[0].status == RunStatus.QUEUED.value
        assert session.commits >= 1

    async def test_an_invalid_request_is_422_and_does_not_echo_the_questionnaire(self) -> None:
        """FastAPI's default 422 includes the submitted input. Here that input is a person's
        dietary needs, and echoing it into a log aggregator is a disclosure nobody asked for."""
        async with _client(FakeSession()) as client:
            response = await client.post(
                "/api/plan", json=_request_payload(party_size=0, dietary_needs=[])
            )
        assert response.status_code == 422
        body = response.text
        assert "party_size" in body
        assert "coeliac" not in body, "the rejected questionnaire was echoed back"

    async def test_a_naive_datetime_is_refused(self) -> None:
        """Every hard filter in this system is a datetime comparison. A naive `when` would be
        compared against an aware `now` and raise deep inside retrieval, or worse, be coerced."""
        async with _client(FakeSession()) as client:
            response = await client.post(
                "/api/plan", json=_request_payload(when="2026-12-25T19:00:00")
            )
        assert response.status_code == 422

    async def test_the_rate_limit_refuses_with_retry_after(self) -> None:
        """Each accepted request starts a run that spends money. A client told only "no"
        retries immediately, which turns a refused burst into a tight loop."""
        session = FakeSession()
        started: list[str] = []
        limit = routes.limiter.limit.max_requests
        async with _client(session, started=started) as client:
            codes = [
                (await client.post("/api/plan", json=_request_payload())).status_code
                for _ in range(limit + 1)
            ]
            refused = await client.post("/api/plan", json=_request_payload())
        assert codes[:limit] == [202] * limit
        assert refused.status_code == 429
        assert int(refused.headers["Retry-After"]) >= 1
        assert len(started) == limit, "a refused request must not start a run"

    async def test_an_oversized_body_is_refused_before_it_is_parsed(self) -> None:
        """A `PlanRequest` is well under a kilobyte. Parsing a megabyte to discover it is
        invalid is the expensive way to find out."""
        async with _client(FakeSession()) as client:
            response = await client.post(
                "/api/plan",
                content=json.dumps({"padding": "x" * (MAX_BODY_BYTES + 1024)}),
                headers={"content-type": "application/json"},
            )
        assert response.status_code == 413


class TestResult:
    async def test_an_unknown_run_is_404(self) -> None:
        async with _client(FakeSession()) as client:
            response = await client.get("/api/plan/run_missing")
        assert response.status_code == 404

    async def test_an_unfinished_run_is_202_not_an_empty_answer(self) -> None:
        """200 with no picks is a legitimate answer this product gives - "nothing in the KB
        matched". A still-running run must therefore not look like one."""
        session = FakeSession({"run_abc": _run_row(status=RunStatus.RUNNING)})
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")
        assert response.status_code == 202
        assert response.json()["status"] == "running"

    async def test_a_finished_run_returns_its_stored_response(self) -> None:
        stored = PlanResponse(
            run_id="run_abc",
            trace_id="trace_abc",
            status=RunStatus.COMPLETE,
            request=PlanRequest.model_validate(_request_payload()),
            summary="Two casual options in Bayview.",
        )
        session = FakeSession(
            {
                "run_abc": _run_row(
                    status=RunStatus.COMPLETE, response=stored.model_dump(mode="json")
                )
            }
        )
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")
        assert response.status_code == 200
        assert response.json()["summary"] == "Two casual options in Bayview."

    async def test_degraded_is_terminal_and_served_as_an_answer(self) -> None:
        """A run that answered without live verification produced a real answer. Treating
        `degraded` as non-terminal would leave the UI polling a finished run forever, and would
        hide the degradation machinery in exactly the runs where it fired."""
        stored = PlanResponse(
            run_id="run_abc",
            trace_id="trace_abc",
            status=RunStatus.DEGRADED,
            request=PlanRequest.model_validate(_request_payload()),
            summary="Live verification was unavailable.",
        )
        session = FakeSession(
            {
                "run_abc": _run_row(
                    status=RunStatus.DEGRADED, response=stored.model_dump(mode="json")
                )
            }
        )
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")
        assert response.status_code == 200
        assert response.json()["status"] == "degraded"

    async def test_a_terminal_run_with_no_stored_response_is_an_error_not_a_poll(self) -> None:
        """It means the run finished and the result was lost. Answering 202 would have the
        client poll forever for something that will never arrive."""
        session = FakeSession({"run_abc": _run_row(status=RunStatus.COMPLETE, response=None)})
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")
        assert response.status_code == 500

    async def test_a_failed_run_is_answered_honestly_not_with_a_500(self) -> None:
        """Palak saw the old behaviour in a browser: HTTP 500 and `run '...' finished as
        failed but its result was not stored`.

        A failed run is not a server error from the client's side. The request was valid, the
        resource exists, the run reached a terminal state - it has an answer, and the answer
        is "we could not". Serving that as a 500 was the one message in this product that
        broke the rule the rest of it is built on.
        """
        session = FakeSession({"run_abc": _run_row(status=RunStatus.FAILED, response=None)})
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "failed"
        assert body["picks"] == []
        assert body["summary"], "a failed run still has to say something"
        assert body["degradations"], "and has to say what went wrong"

    async def test_the_failure_answer_does_not_leak_the_exception(self) -> None:
        """The raw text belongs in `row.error` and the logs, not in front of a diner. A
        `RateLimitError` naming an organisation id and a token budget is the same defect as
        the retriever's log lines reaching the answer, and this is the path where printing the
        exception is most tempting."""
        row = _run_row(status=RunStatus.FAILED, response=None)
        row.error = (
            "AllModelsFailed: all models failed for step planner: groq/openai/gpt-oss-20b "
            "(litellm.RateLimitError: Rate limit reached for model `openai/gpt-oss-20b` in "
            "organization `org_01m9xc1dvce4gta6f6n70j7q08` service tier `on_demand`)"
        )
        session = FakeSession({"run_abc": row})
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")

        shown = json.dumps(response.json())
        for leak in ("org_01m9xc", "litellm", "RateLimitError", "gpt-oss", "AllModelsFailed"):
            assert leak not in shown, f"{leak!r} reached the answer"

    async def test_the_failure_answer_names_the_model_layer_when_that_is_what_broke(
        self,
    ) -> None:
        """Rebuilt from a stored row, where the exception object is long gone, so the class of
        failure has to survive in the row itself. "Something went wrong" is not an answer the
        brief accepts - it asks specifically what happens when a model is down."""
        row = _run_row(status=RunStatus.FAILED, response=None)
        row.error = "AllModelsFailed: all models failed for step planner"
        session = FakeSession({"run_abc": row})
        async with _client(session) as client:
            response = await client.get("/api/plan/run_abc")

        consequence = response.json()["degradations"][0]["consequence"]
        assert "language model" in consequence
        assert "guessed" in consequence, "it must say nothing was invented in their absence"


class TestEvents:
    async def test_an_unknown_run_is_404_not_an_empty_page(self) -> None:
        """An empty page means "this run has produced no events yet", which is the normal state
        for the first poll. A bad run id has to be distinguishable from it."""
        async with _client(FakeSession()) as client:
            response = await client.get("/api/plan/run_missing/events")
        assert response.status_code == 404

    async def test_since_must_not_be_negative(self) -> None:
        async with _client(FakeSession()) as client:
            response = await client.get("/api/plan/run_abc/events", params={"since": -1})
        assert response.status_code == 422

    async def test_the_stream_404s_before_opening_the_connection(self) -> None:
        """An error raised inside a streaming body arrives after the 200 header and cannot
        become a 404, so a bad run id would present as an empty but healthy stream."""
        async with _client(FakeSession()) as client:
            response = await client.get("/api/plan/run_missing/stream")
        assert response.status_code == 404


class TestOperational:
    async def test_health_reports_degraded_rather_than_failing(self) -> None:
        """A health check that 500s tells the platform to restart a container whose problem is
        a database somewhere else. The process is up; it should say what is wrong."""
        async with _client(FakeSession()) as client:
            response = await client.get("/api/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "degraded"
        assert body["kb_restaurant_count"] == 0

    async def test_every_response_carries_a_request_id(self) -> None:
        """It is the only thing a user can quote from an error, and it is what joins a report
        to the server logs."""
        async with _client(FakeSession()) as client:
            response = await client.get("/")
        assert response.headers["X-Request-ID"].startswith("req_")

    async def test_a_supplied_request_id_is_preserved(self) -> None:
        async with _client(FakeSession()) as client:
            response = await client.get("/", headers={"X-Request-ID": "req_from_caller"})
        assert response.headers["X-Request-ID"] == "req_from_caller"

    async def test_the_openapi_document_describes_every_route(self) -> None:
        """The schema is part of the deliverable: a reviewer reads `/docs` before running
        anything."""
        async with _client(FakeSession()) as client:
            response = await client.get("/openapi.json")
        paths = response.json()["paths"]
        assert {
            "/api/plan",
            "/api/plan/{run_id}",
            "/api/plan/{run_id}/events",
            "/api/plan/{run_id}/stream",
            "/api/kb/stats",
            "/api/health",
        } <= set(paths)


class TestTheRoutingConfigIsCheckedAtBoot:
    """A server whose code and `config/models.yaml` have drifted apart must not start.

    It used to start cleanly, pass its health check, accept requests and then fail *every*
    run on `ValidationError: RoutingConfig - provider_timeout_floor_s: Extra inputs are not
    permitted`, because the config was parsed inside the first model call rather than at boot.
    A real user hit exactly that. `extra="forbid"` was doing its job; it was doing it once per
    request, in the one place nobody was looking.
    """

    async def test_a_config_the_code_cannot_parse_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise ValueError("provider_timeout_floor_s: Extra inputs are not permitted")

        monkeypatch.setattr("dinewise.api.main.load_routing_config", _boom)
        # The lifespan directly: `httpx.ASGITransport` does not run startup events, so a test
        # driven through the client would pass whether or not the check exists.
        with pytest.raises(ValueError, match="Extra inputs are not permitted"):
            async with lifespan(create_app()):
                pass  # pragma: no cover - reaching here is the failure

    async def test_a_config_the_code_can_parse_starts_normally(self) -> None:
        """The control. A boot check that refused everything would also pass the test above."""
        async with lifespan(create_app()):
            pass


class TestTheFailureAnswerItself:
    """`failure_response` and `_record_failure` directly.

    Added because mutation testing found two paths the route-level tests do not reach: the
    live path, where the exception object is in hand rather than reconstructed from a stored
    row, and the storing itself. A mutant that deleted the store and one that stopped
    recognising the model layer both survived the suite before these.
    """

    async def test_a_model_layer_failure_is_named_as_one(self) -> None:
        row = _run_row(status=RunStatus.FAILED, response=None)
        built = failure_response(row, AllModelsFailed(Step.PLANNER, []))
        assert built.status is RunStatus.FAILED
        assert built.picks == ()
        assert "language model" in built.degradations[0].consequence

    async def test_a_failure_from_anywhere_else_does_not_blame_the_models(self) -> None:
        """The stale-config failure that prompted all of this was not a model failure, and
        telling a user "every language model refused" would have been a confident falsehood
        about a system that was fine."""
        row = _run_row(status=RunStatus.FAILED, response=None)
        built = failure_response(row, ValueError("provider_timeout_floor_s: not permitted"))
        assert "language model" not in built.degradations[0].consequence
        assert built.summary, "it still has to say something"
        assert "provider_timeout_floor_s" not in json.dumps(built.model_dump(mode="json"))

    async def test_a_subclass_the_names_list_never_heard_of_is_still_the_model_layer(
        self,
    ) -> None:
        """`isinstance` has to be the live path's answer, not a names list. A mutant that
        replaced it with the list survived until this test, because the list happened to
        contain every name that existed on the day it was written."""

        class ProviderRefused(ModelUnavailable):
            pass

        row = _run_row(status=RunStatus.FAILED, response=None)
        built = failure_response(row, ProviderRefused("quota"))
        assert "language model" in built.degradations[0].consequence

    async def test_recording_a_failure_stores_an_answer_as_well_as_the_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The store is what keeps the rebuild path in the route a belt-and-braces guard
        rather than the only thing standing between a failed run and an HTTP 500."""
        row = _run_row(status=RunStatus.RUNNING, response=None)
        session = FakeSession({"run_abc": row})

        @contextlib.asynccontextmanager
        async def _scope() -> Any:
            yield session

        monkeypatch.setattr("dinewise.api.runs.session_scope", _scope)
        await _record_failure("run_abc", AllModelsFailed(Step.PLANNER, []))

        assert row.status == RunStatus.FAILED.value
        assert row.error and "AllModelsFailed" in row.error, "operators still get the raw text"
        assert row.response is not None, "and the API gets something honest to serve"
        assert row.response["status"] == "failed"
        assert "AllModelsFailed" not in json.dumps(row.response), "which is not the raw text"
