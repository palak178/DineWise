"""Replay recorded fixtures through the same interface as the live API.

Fixture mode exists so the UI can be demonstrated, screenshotted and render-tested with no
backend, no database and no API key — none of which are reachable in this environment. It
implements `PlanSource`, so `app.py` renders fixture data through exactly the same code path
as live data; the only difference is a standing banner that says so.

Two deliberate properties:

- **The replay is paged, not dumped.** `fetch_events` hands back a few events per call and
  only reports `run_complete` once the recording is exhausted, so the trace pane's polling
  loop is exercised rather than bypassed. A trace pane that only ever renders a finished
  trace has not been tested at all.
- **The submitted request is ignored, visibly.** A recording cannot answer an arbitrary
  questionnaire, and quietly re-labelling a recording with the user's answers would be a
  fabricated result. The scenario is chosen explicitly in the sidebar and the response
  carries the request it was recorded with.
"""

from __future__ import annotations

from dinewise.schemas import PlanAccepted, PlanRequest, PlanResponse, TraceEventPage
from ui.fixtures import SCENARIOS, events_path, plan_path

DEFAULT_PAGE_SIZE = 3
"""Events per poll. Chosen so a ~20-event recording takes a few seconds to play out at the
500ms poll interval, which is roughly how a real run reads."""


class FixtureSource:
    """A `PlanSource` backed by the JSON under `ui/fixtures/`."""

    def __init__(self, scenario: str, *, page_size: int = DEFAULT_PAGE_SIZE) -> None:
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown fixture scenario {scenario!r}; expected one of {SCENARIOS}")
        self.scenario = scenario
        self._page_size = max(1, page_size)
        self._response = PlanResponse.model_validate_json(plan_path(scenario).read_text())
        self._recording = TraceEventPage.model_validate_json(events_path(scenario).read_text())

    @property
    def run_id(self) -> str:
        return self._response.run_id

    @property
    def total_events(self) -> int:
        return len(self._recording.events)

    def submit_plan(self, request: PlanRequest) -> PlanAccepted:
        """Return the recorded run's identifiers. `request` is accepted and not used."""
        return PlanAccepted(
            run_id=self._response.run_id,
            trace_id=self._response.trace_id,
            events_url=f"/api/plan/{self._response.run_id}/events",
            result_url=f"/api/plan/{self._response.run_id}",
        )

    def fetch_events(self, run_id: str, since: int = 0) -> TraceEventPage:
        events = self._recording.events[since : since + self._page_size]
        next_since = since + len(events)
        return TraceEventPage(
            trace_id=self._recording.trace_id,
            events=events,
            next_since=next_since,
            run_complete=next_since >= len(self._recording.events),
        )

    def fetch_result(self, run_id: str) -> PlanResponse | None:
        """The recorded response.

        Never `None`: the "not finished yet" case is expressed by `fetch_events` withholding
        `run_complete`, and `app.py` only asks for a result once a page reports it — which is
        the same order it uses against the live API.
        """
        return self._response
