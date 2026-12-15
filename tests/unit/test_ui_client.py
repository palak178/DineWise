"""The UI's HTTP client, against a mocked API.

What these assert is the *contract*, not httpx: that a `PlanRequest` goes out as the API
expects it, that `since` really makes the trace poll incremental, that a run in progress is
reported as "not ready" rather than as a failure, and that a dead backend surfaces as a
typed error instead of a blank pane. The fixture replay is tested here too, because in
fixture mode it stands in for the API and a replay that hands the whole trace over at once
would quietly bypass the polling path it exists to exercise.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from dinewise.schemas import (
    ANYWHERE,
    ConstraintStatus,
    DietaryNeed,
    DietKind,
    HealthResponse,
    PlanAccepted,
    PlanRequest,
    PlanResponse,
    RunStatus,
    Severity,
    TraceEventPage,
)
from ui.api_client import ApiError, PlanClient, PlanSource
from ui.fixture_source import FixtureSource
from ui.fixtures import CLEAN, DEGRADED, HARD_CASE, SCENARIOS, events_path, plan_path

BASE_URL = "http://api.test"
PACIFIC = ZoneInfo("America/Los_Angeles")


@pytest.fixture
def client() -> PlanClient:
    # No backoff: the retry behaviour is what is under test, not how long it waits.
    return PlanClient(BASE_URL, retries=1, retry_backoff_s=0.0)


@pytest.fixture
def request_with_an_allergy() -> PlanRequest:
    return PlanRequest(
        neighborhoods=("Bayview-Hunters Point",),
        party_size=8,
        dietary_needs=(
            DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),
            DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.ALLERGY),
        ),
        when=dt.datetime(2026, 12, 25, 18, 30, tzinfo=PACIFIC),
    )


def _accepted(run_id: str = "run_1") -> dict[str, str]:
    return PlanAccepted(
        run_id=run_id,
        trace_id="tr_1",
        events_url=f"/api/plan/{run_id}/events",
        result_url=f"/api/plan/{run_id}",
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# POST /api/plan
# ---------------------------------------------------------------------------


@respx.mock
def test_submit_plan_posts_the_request_as_json_and_returns_plan_accepted(
    client: PlanClient, request_with_an_allergy: PlanRequest
) -> None:
    route = respx.post(f"{BASE_URL}/api/plan").mock(
        return_value=httpx.Response(202, json=_accepted())
    )

    accepted = client.submit_plan(request_with_an_allergy)

    assert accepted.run_id == "run_1"
    body = route.calls[0].request.content.decode()
    sent = PlanRequest.model_validate_json(body)
    assert sent == request_with_an_allergy


@respx.mock
def test_submitted_when_keeps_its_timezone_through_serialisation(
    client: PlanClient, request_with_an_allergy: PlanRequest
) -> None:
    """A naive datetime on the wire would be rejected by the API's own validator, so the
    offset surviving `model_dump(mode="json")` is part of the contract, not cosmetics."""
    route = respx.post(f"{BASE_URL}/api/plan").mock(
        return_value=httpx.Response(202, json=_accepted())
    )

    client.submit_plan(request_with_an_allergy)

    sent = PlanRequest.model_validate_json(route.calls[0].request.content.decode())
    assert sent.when.tzinfo is not None
    assert sent.when.utcoffset() == request_with_an_allergy.when.utcoffset()


@respx.mock
def test_submit_plan_is_not_retried_because_a_run_costs_money(
    client: PlanClient, request_with_an_allergy: PlanRequest
) -> None:
    route = respx.post(f"{BASE_URL}/api/plan").mock(return_value=httpx.Response(503))

    with pytest.raises(ApiError) as exc:
        client.submit_plan(request_with_an_allergy)

    assert exc.value.status_code == 503
    assert route.call_count == 1


@respx.mock
def test_submit_plan_reports_a_rejected_request_with_its_status(
    client: PlanClient, request_with_an_allergy: PlanRequest
) -> None:
    respx.post(f"{BASE_URL}/api/plan").mock(
        return_value=httpx.Response(422, json={"detail": "party_size too large"})
    )

    with pytest.raises(ApiError) as exc:
        client.submit_plan(request_with_an_allergy)

    assert exc.value.status_code == 422
    assert "party_size" in str(exc.value)


# ---------------------------------------------------------------------------
# GET /api/plan/{run_id}/events
# ---------------------------------------------------------------------------


@respx.mock
def test_fetch_events_sends_since_and_parses_the_discriminated_union(
    client: PlanClient,
) -> None:
    recorded = TraceEventPage.model_validate_json(events_path(HARD_CASE).read_text())
    page = TraceEventPage(
        trace_id=recorded.trace_id,
        events=recorded.events[5:9],
        next_since=9,
        run_complete=False,
    )
    route = respx.get(f"{BASE_URL}/api/plan/run_1/events").mock(
        return_value=httpx.Response(200, json=page.model_dump(mode="json"))
    )

    got = client.fetch_events("run_1", since=5)

    assert route.calls[0].request.url.params["since"] == "5"
    assert [e.seq for e in got.events] == [5, 6, 7, 8]
    assert got.next_since == 9
    assert got.run_complete is False


@respx.mock
def test_fetch_events_rejects_a_body_that_does_not_match_the_contract(
    client: PlanClient,
) -> None:
    respx.get(f"{BASE_URL}/api/plan/run_1/events").mock(
        return_value=httpx.Response(200, json={"trace_id": "tr_1", "events": [{"kind": "wat"}]})
    )

    with pytest.raises(ApiError, match="did not match TraceEventPage"):
        client.fetch_events("run_1")


# ---------------------------------------------------------------------------
# GET /api/plan/{run_id}
# ---------------------------------------------------------------------------


@respx.mock
def test_fetch_result_returns_none_while_the_run_is_still_going(client: PlanClient) -> None:
    respx.get(f"{BASE_URL}/api/plan/run_1").mock(return_value=httpx.Response(202))

    assert client.fetch_result("run_1") is None


@respx.mock
def test_fetch_result_parses_a_finished_plan_response(client: PlanClient) -> None:
    recorded = plan_path(HARD_CASE).read_text()
    respx.get(f"{BASE_URL}/api/plan/run_1").mock(
        return_value=httpx.Response(
            200, content=recorded, headers={"content-type": "application/json"}
        )
    )

    result = client.fetch_result("run_1")

    assert result is not None
    assert result.status is RunStatus.COMPLETE
    assert len(result.picks) == 4


# ---------------------------------------------------------------------------
# Transport failures and the bounded retry
# ---------------------------------------------------------------------------


@respx.mock
def test_a_read_is_retried_once_on_a_server_error_then_raises(client: PlanClient) -> None:
    route = respx.get(f"{BASE_URL}/api/plan/run_1/events").mock(return_value=httpx.Response(500))

    with pytest.raises(ApiError):
        client.fetch_events("run_1")

    assert route.call_count == 2


@respx.mock
def test_a_read_that_succeeds_on_the_retry_is_not_an_error(client: PlanClient) -> None:
    page = TraceEventPage(trace_id="tr_1", events=(), next_since=0, run_complete=False)
    route = respx.get(f"{BASE_URL}/api/plan/run_1/events")
    route.side_effect = [
        httpx.Response(503),
        httpx.Response(200, json=page.model_dump(mode="json")),
    ]

    assert client.fetch_events("run_1").trace_id == "tr_1"
    assert route.call_count == 2


@respx.mock
def test_an_unreachable_api_raises_a_typed_error_naming_the_url(client: PlanClient) -> None:
    respx.get(f"{BASE_URL}/api/health").mock(side_effect=httpx.ConnectError("refused"))

    with pytest.raises(ApiError, match="could not reach the API"):
        client.health()


@respx.mock
def test_a_read_timeout_is_reported_rather_than_hanging(client: PlanClient) -> None:
    respx.get(f"{BASE_URL}/api/plan/run_1/events").mock(side_effect=httpx.ReadTimeout("too slow"))

    with pytest.raises(ApiError):
        client.fetch_events("run_1")


# ---------------------------------------------------------------------------
# GET /api/health
# ---------------------------------------------------------------------------


@respx.mock
def test_health_is_parsed_into_the_contract_model(client: PlanClient) -> None:
    health = HealthResponse(
        status="ok",
        kb_snapshot_at=dt.datetime(2026, 12, 14, tzinfo=dt.UTC),
        kb_restaurant_count=137,
        llm_configured=True,
        web_search_configured=False,
        version="0.1.0",
    )
    respx.get(f"{BASE_URL}/api/health").mock(
        return_value=httpx.Response(200, json=health.model_dump(mode="json"))
    )

    assert client.health() == health


# ---------------------------------------------------------------------------
# The fixture replay, which stands in for the API in fixture mode
# ---------------------------------------------------------------------------


def test_plan_client_and_fixture_source_both_satisfy_the_plan_source_protocol() -> None:
    assert isinstance(PlanClient(BASE_URL), PlanSource)
    assert isinstance(FixtureSource(CLEAN), PlanSource)


def test_fixture_source_rejects_an_unknown_scenario() -> None:
    with pytest.raises(ValueError, match="unknown fixture scenario"):
        FixtureSource("not_a_scenario")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_replay_is_paged_so_the_polling_path_is_exercised(scenario: str) -> None:
    source = FixtureSource(scenario, page_size=3)

    since = 0
    pages = 0
    collected: list[int] = []
    while True:
        page = source.fetch_events(source.run_id, since=since)
        pages += 1
        collected.extend(e.seq for e in page.events)
        since = page.next_since
        if page.run_complete:
            break
        assert pages < 100, "replay did not terminate"

    assert pages > 1, "a single-page replay would bypass the polling loop entirely"
    assert collected == list(range(source.total_events))


def test_fixture_replay_reports_run_complete_only_on_the_last_page() -> None:
    source = FixtureSource(HARD_CASE, page_size=5)
    assert source.fetch_events(source.run_id, since=0).run_complete is False
    assert source.fetch_events(source.run_id, since=source.total_events - 1).run_complete is True


def test_fixture_submit_returns_the_recorded_run_identifiers() -> None:
    source = FixtureSource(DEGRADED)
    accepted = source.submit_plan(
        PlanRequest(party_size=2, when=dt.datetime(2026, 12, 20, 18, tzinfo=PACIFIC))
    )
    assert accepted.run_id == source.run_id
    assert accepted.run_id in accepted.events_url


# ---------------------------------------------------------------------------
# The fixtures themselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_every_fixture_validates_against_the_frozen_schemas(scenario: str) -> None:
    """The fixtures are generated from the Pydantic models; this is the guard that they were
    regenerated after a contract change rather than hand-edited into something that no longer
    matches."""
    response = PlanResponse.model_validate_json(plan_path(scenario).read_text())
    page = TraceEventPage.model_validate_json(events_path(scenario).read_text())
    assert response.trace_id == page.trace_id
    assert [e.seq for e in page.events] == list(range(len(page.events)))
    assert response.request.when.tzinfo is not None


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_no_fixture_contains_anything_that_could_pass_for_real_restaurant_data(
    scenario: str,
) -> None:
    """Hard rule 6: a fixture is exactly the kind of file that leaks into a database, so every
    contact detail in one has to be unmistakably fake."""
    response = PlanResponse.model_validate_json(plan_path(scenario).read_text())
    for pick in response.picks:
        assert pick.name.startswith("Example"), pick.name
        assert pick.website.startswith("https://example.com/"), pick.website
        assert pick.phone.startswith("+1555555"), pick.phone
        if pick.address:
            assert pick.address.startswith("000 "), pick.address
    for citation in response.citations:
        assert citation.url.startswith("https://example.com/"), citation.url


def test_the_clean_fixture_is_a_kb_only_run_with_no_degradation() -> None:
    response = PlanResponse.model_validate_json(plan_path(CLEAN).read_text())
    assert response.status is RunStatus.COMPLETE
    assert response.degradations == ()
    assert response.disclaimer is None
    assert len(response.picks) == 4
    assert sum(1 for p in response.picks if p.is_fallback) == 1


def test_the_hard_case_fixture_has_an_unverifiable_allergy_handled_honestly() -> None:
    """The canonical case the product exists for: a declared allergy that cannot be verified
    must come back as call-to-confirm, with a question, a disclaimer and an unverified item —
    never as a quiet pass."""
    response = PlanResponse.model_validate_json(plan_path(HARD_CASE).read_text())
    request = response.request

    assert request.party_size == 8
    assert {n.kind for n in request.allergies} == {DietKind.GLUTEN_FREE}
    assert {n.kind for n in request.preferences} == {DietKind.HALAL}
    assert request.when.month == 12 and request.when.day == 25

    allergy_cells = [
        cell
        for pick in response.picks
        for cell in pick.constraints
        if cell.severity is Severity.ALLERGY
    ]
    assert allergy_cells
    assert all(cell.status is not ConstraintStatus.VERIFIED for cell in allergy_cells)
    call_cells = [c for c in allergy_cells if c.status is ConstraintStatus.CALL_TO_CONFIRM]
    assert call_cells
    assert all(c.question_to_ask for c in call_cells)
    assert response.disclaimer
    assert response.could_not_verify


def test_the_hard_case_trace_shows_live_web_calls_and_a_model_fallback() -> None:
    page = TraceEventPage.model_validate_json(events_path(HARD_CASE).read_text())
    tools = [e for e in page.events if e.kind == "tool_call"]
    assert any(getattr(e, "tool", "") == "web_search" for e in tools)
    assert any(getattr(e, "tool", "") == "web_fetch" for e in tools)
    assert any(getattr(e, "fallback_from", None) for e in page.events)
    assert any(getattr(e, "decision", "") == "escalate_to_web" for e in page.events)


def test_the_degraded_fixture_says_so_in_the_status_the_response_and_the_trace() -> None:
    response = PlanResponse.model_validate_json(plan_path(DEGRADED).read_text())
    page = TraceEventPage.model_validate_json(events_path(DEGRADED).read_text())

    assert response.status is RunStatus.DEGRADED
    assert response.degradations
    assert response.could_not_verify
    assert any(e.kind == "degradation" for e in page.events)
    assert any(e.kind == "error" for e in page.events)
    # KB-only: no web evidence was gathered, so no tool call succeeded against the web.
    assert not any(
        getattr(e, "tool", "").startswith("web_") and getattr(e, "ok", False) for e in page.events
    )


def test_a_fixture_request_can_be_citywide_or_neighborhood_scoped() -> None:
    """`ANYWHERE` is a sentinel in the same field as real neighborhood names; this pins that
    the fixtures use real names rather than the sentinel by accident."""
    for scenario in SCENARIOS:
        response = PlanResponse.model_validate_json(plan_path(scenario).read_text())
        assert ANYWHERE not in response.request.neighborhoods
        assert response.request.is_citywide is False
