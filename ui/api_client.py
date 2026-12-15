"""The UI's only route to the system: HTTP calls to `dinewise.api`.

Deliberately thin. It serialises a `PlanRequest`, polls for trace events, and parses a
`PlanResponse` — no retrieval, no ranking, no safety logic, no fallbacks that invent an
answer. Everything it returns is a Pydantic model from `dinewise.schemas`, so a field the API
stops sending surfaces here as a validation error rather than as a blank pane.

Three decisions worth recording:

1. **Polling, not SSE.** `GET /events?since=N` is polled at ~500ms. Streamlit re-executes the
   whole script on every interaction, which fights a long-lived stream; the trace pane is one
   of the most heavily weighted parts of the UI and is not worth building on the fragile
   path. `since` makes the poll incremental, so the cost is one small request per tick.
2. **A bounded retry on reads, none on the write.** Hard rule 9 wants a timeout and a bounded
   retry on every external call, but `POST /api/plan` starts a run that spends money, so
   retrying it blind could double-charge. Reads are idempotent and are retried once.
3. **`fetch_result` returns `None` rather than raising while a run is still going.** "Not
   finished yet" is the normal case during polling, not an error, and the caller
   distinguishes it from a real failure by type rather than by inspecting a message.
"""

from __future__ import annotations

import time
from types import TracebackType
from typing import Any, Protocol, runtime_checkable

import httpx
from pydantic import BaseModel

from dinewise.schemas import (
    HealthResponse,
    PlanAccepted,
    PlanRequest,
    PlanResponse,
    TraceEventPage,
)

# Statuses that mean "the run exists but has not produced a final answer yet". The API may
# answer a premature result fetch either way depending on whether the run row is already
# persisted, so both are treated as "keep polling" rather than as failures.
_NOT_READY_STATUSES = frozenset({202, 404, 409, 425})


class ApiError(RuntimeError):
    """The API could not be reached, or answered something unusable.

    Carries the status code when there was one, so `app.py` can tell a backend that is down
    from a backend that rejected the request.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@runtime_checkable
class PlanSource(Protocol):
    """What the UI needs from a backend.

    Exists so fixture mode is a different implementation of the same contract rather than a
    pile of `if fixture_mode:` branches scattered through the render code. `PlanClient` is
    the real one; `ui.fixture_source.FixtureSource` replays recorded JSON.
    """

    def submit_plan(self, request: PlanRequest) -> PlanAccepted: ...

    def fetch_events(self, run_id: str, since: int = 0) -> TraceEventPage: ...

    def fetch_result(self, run_id: str) -> PlanResponse | None: ...


class PlanClient:
    """Synchronous HTTP client for the plan API.

    Synchronous on purpose: Streamlit's execution model is synchronous, and an event loop
    spun up per rerun would buy nothing here — the UI makes one small request per tick.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 30.0,
        retries: int = 1,
        retry_backoff_s: float = 0.25,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._retries = max(0, retries)
        self._retry_backoff_s = retry_backoff_s
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout_s)

    # -- lifecycle ---------------------------------------------------------------

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> PlanClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- endpoints ---------------------------------------------------------------

    def health(self) -> HealthResponse:
        """`GET /api/health`."""
        response = self._get("/api/health")
        self._raise_for_status(response)
        return self._parse(HealthResponse, response)

    def submit_plan(self, request: PlanRequest) -> PlanAccepted:
        """`POST /api/plan` → 202 + `PlanAccepted`.

        Not retried: this starts a run that spends tokens, and a duplicate run is worse than
        a visible error the user can retry deliberately.
        """
        try:
            response = self._client.post(
                f"{self.base_url}/api/plan",
                json=request.model_dump(mode="json"),
                timeout=self._timeout_s,
            )
        except httpx.HTTPError as exc:
            raise ApiError(f"could not reach the API at {self.base_url}: {exc}") from exc
        self._raise_for_status(response)
        return self._parse(PlanAccepted, response)

    def fetch_events(self, run_id: str, since: int = 0) -> TraceEventPage:
        """`GET /api/plan/{run_id}/events?since=N` — the incremental trace feed."""
        response = self._get(f"/api/plan/{run_id}/events", params={"since": since})
        self._raise_for_status(response)
        return self._parse(TraceEventPage, response)

    def fetch_result(self, run_id: str) -> PlanResponse | None:
        """`GET /api/plan/{run_id}`; `None` while the run has not reached a terminal state."""
        response = self._get(f"/api/plan/{run_id}")
        if response.status_code in _NOT_READY_STATUSES:
            return None
        self._raise_for_status(response)
        return self._parse(PlanResponse, response)

    # -- plumbing ------------------------------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        """GET with a timeout and a bounded retry, per hard rule 9.

        Retries transport failures and 5xx only. A 4xx is an answer, and repeating a
        malformed request would just produce the same answer more slowly.
        """
        url = f"{self.base_url}{path}"
        last_error: Exception | None = None
        for attempt in range(self._retries + 1):
            if attempt:
                time.sleep(self._retry_backoff_s)
            try:
                response = self._client.get(url, params=params, timeout=self._timeout_s)
            except httpx.HTTPError as exc:
                last_error = exc
                continue
            if response.status_code >= 500 and attempt < self._retries:
                last_error = ApiError(
                    f"API returned {response.status_code}", status_code=response.status_code
                )
                continue
            return response
        raise ApiError(f"could not reach the API at {url}: {last_error}") from last_error

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code >= 400:
            raise ApiError(
                f"API returned {response.status_code} for {response.request.url.path}: "
                f"{response.text[:300]}",
                status_code=response.status_code,
            )

    @staticmethod
    def _parse[M: BaseModel](model: type[M], response: httpx.Response) -> M:
        """Validate a response body against the shared contract.

        A parse failure is reported as an API error rather than a traceback, because from the
        UI's point of view an unparseable body *is* an unusable backend.
        """
        try:
            return model.model_validate_json(response.content)
        except ValueError as exc:
            raise ApiError(
                f"API response did not match {model.__name__}: {exc}",
                status_code=response.status_code,
            ) from exc
