"""DineWise — Streamlit entrypoint.

Run it with `make ui`, or directly:

    .venv/bin/streamlit run ui/app.py                     # live, expects the API on :8000
    .venv/bin/streamlit run ui/app.py -- --fixtures       # recorded fixtures, no backend

Layout: the questionnaire in the sidebar, the agent's trace on the left, the picks on the
right. The brief requires the trace to sit *alongside* the final picks rather than behind a
tab, because being able to follow why the agent did what it did is part of the product, not
an afterthought for debugging.

**Polling, not SSE, and here is how.** The trace pane lives inside a Streamlit *fragment*
created with `st.fragment(run_every=...)`, so only the left column re-executes on each tick;
the questionnaire keeps its state and the picks pane is not redrawn. The decorator is applied
programmatically rather than with `@`, for one specific reason: `run_every` has to become
`None` the moment the run finishes, otherwise the browser keeps polling a finished run
forever. When the last page of events arrives, the fragment triggers one app-scoped rerun so
the picks pane renders, and the fragment is then rebuilt with polling off.

This file contains no agent logic, no retrieval, no safety rules. Everything it shows arrives
over HTTP as a `PlanResponse` or a `TraceEventPage`.
"""

from __future__ import annotations

from typing import Any, cast

import streamlit as st
from pydantic import TypeAdapter

from dinewise.schemas import PlanRequest, PlanResponse, TraceEvent
from ui.api_client import ApiError, PlanClient, PlanSource
from ui.components.picks_pane import render_picks_pane
from ui.components.questionnaire import render_questionnaire
from ui.components.trace_pane import render_trace
from ui.config import UiConfig, load_config
from ui.fixture_source import FixtureSource
from ui.fixtures import SCENARIO_LABELS, SCENARIOS
from ui.theme import (
    LAYOUT_SIDE_BY_SIDE,
    LAYOUTS,
    inject_theme,
    pane_heading,
)

#: Built once at import. Re-validating the stored events on every rerun is what keeps
#: `isinstance` dispatch in the renderers sound across Streamlit module reloads.
_EVENTS_ADAPTER: TypeAdapter[list[TraceEvent]] = TypeAdapter(list[TraceEvent])

st.set_page_config(page_title="DineWise", page_icon="🍜", layout="wide")

CONFIG = load_config()


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


def _init_state() -> None:
    defaults: dict[str, object] = {
        "ui_run_id": None,
        "ui_trace_id": None,
        "ui_events": (),
        "ui_since": 0,
        "ui_run_complete": False,
        "ui_result": None,
        "ui_error": None,
        "ui_request": None,
        "ui_scenario": SCENARIOS[0],
        "ui_layout": LAYOUTS[0],
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def _reset_run() -> None:
    st.session_state.ui_run_id = None
    st.session_state.ui_trace_id = None
    st.session_state.ui_events = ()
    st.session_state.ui_since = 0
    st.session_state.ui_run_complete = False
    st.session_state.ui_result = None
    st.session_state.ui_error = None


def _events() -> tuple[TraceEvent, ...]:
    """Parse the accumulated trace events out of session state, every rerun.

    Session state holds plain JSON-able data rather than parsed models, and it is worth being
    precise about what that does and does not buy, because the first version of this comment
    claimed it fixed a crash and a reproduction showed it did not.

    The crash was `AttributeError: 'RunStartEvent' object has no attribute 'where'` in the
    trace pane: `streamlit run` reloads changed modules, a reloaded module defines new class
    objects, and `isinstance` across two generations of the same class is False. Re-validating
    here does not help with that, and can make it worse - it guarantees the events are built
    from the *newest* classes, which is precisely the failing direction when the renderer is
    the stale side. The actual fix is in `ui/components/trace_pane.py`, which now dispatches on
    the union's `kind` discriminator instead of on class identity.

    What this storage form is still right for: `st.session_state` is the one place in this app
    where objects outlive the code that made them, so keeping it to data keeps it inspectable,
    keeps it free of pickled models from an older schema, and means a schema change shows up
    here as a validation error on the next rerun rather than as an attribute that quietly is
    not there any more.
    """
    raw = cast("tuple[dict[str, Any], ...]", st.session_state.ui_events)
    return tuple(_EVENTS_ADAPTER.validate_python(raw))


def _result() -> PlanResponse | None:
    return cast(PlanResponse | None, st.session_state.ui_result)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


@st.cache_resource
def _http_client(base_url: str) -> PlanClient:
    """One client per base URL, reused across reruns so connections are not rebuilt 2x/s."""
    return PlanClient(base_url)


def plan_source(config: UiConfig = CONFIG) -> PlanSource:
    """The live API, or the fixture replay. Same interface either way."""
    if config.fixture_mode:
        return FixtureSource(str(st.session_state.ui_scenario))
    return _http_client(config.api_base_url)


def _start_run(request: PlanRequest) -> None:
    _reset_run()
    st.session_state.ui_request = request
    try:
        accepted = plan_source().submit_plan(request)
    except ApiError as exc:
        st.session_state.ui_error = str(exc)
        return
    st.session_state.ui_run_id = accepted.run_id
    st.session_state.ui_trace_id = accepted.trace_id


def _poll_once() -> None:
    """Fetch the next page of trace events, and the result when the run is done."""
    run_id = st.session_state.ui_run_id
    if run_id is None or st.session_state.ui_run_complete:
        return
    source = plan_source()
    try:
        page = source.fetch_events(str(run_id), since=int(st.session_state.ui_since))
    except ApiError as exc:
        st.session_state.ui_error = str(exc)
        st.session_state.ui_run_complete = True
        return

    if page.events:
        # Appended as plain data, for the reason `_events` documents at length: a parsed model
        # put into session state outlives the class it was parsed with.
        st.session_state.ui_events = (
            *cast("tuple[dict[str, Any], ...]", st.session_state.ui_events),
            *(event.model_dump(mode="json") for event in page.events),
        )
    st.session_state.ui_since = page.next_since

    if page.run_complete:
        try:
            st.session_state.ui_result = source.fetch_result(str(run_id))
        except ApiError as exc:
            st.session_state.ui_error = str(exc)
        st.session_state.ui_run_complete = True


# ---------------------------------------------------------------------------
# Panes
# ---------------------------------------------------------------------------


def _render_mode_banner(config: UiConfig) -> None:
    if config.fixture_mode:
        st.error(
            "**FIXTURE MODE — this is recorded data, not a live run.** Nothing on this page "
            "came from a model, a live web fetch or the knowledge base; it was replayed from "
            "`ui/fixtures/`. Restaurant names, websites and phone numbers here are "
            "deliberate placeholders and are not real businesses.",
            icon="🎬",
        )
    else:
        st.caption(f"Live mode · API at {config.api_base_url}")


def _render_sidebar(config: UiConfig) -> PlanRequest | None:
    with st.sidebar:
        st.title("🍜 DineWise")
        st.caption("San Francisco restaurant planner")

        if config.fixture_mode:
            st.error("FIXTURE MODE — recorded data", icon="🎬")
            st.selectbox(
                "Recorded scenario",
                options=SCENARIOS,
                format_func=lambda s: SCENARIO_LABELS[s],
                key="ui_scenario",
                on_change=_reset_run,
            )
            st.caption(
                "The questionnaire below still validates your answers, but a recording "
                "cannot answer them — the picks shown are the ones the scenario was recorded "
                "with, and that request is shown with the results."
            )
        else:
            _render_health(config)

        st.divider()
        st.radio(
            "Layout",
            options=LAYOUTS,
            key="ui_layout",
            horizontal=True,
            help="Side by side is the brief's literal arrangement. Results first puts the "
            "answer at the top and folds the trace beneath it, with its totals still on "
            "screen - the same two panes, less scrolling.",
        )

        st.divider()
        request = render_questionnaire()
        if st.session_state.ui_run_id is not None and st.button("Start over", type="secondary"):
            _reset_run()
            st.rerun()
    return request


def _render_health(config: UiConfig) -> None:
    try:
        health = _http_client(config.api_base_url).health()
    except ApiError as exc:
        st.warning(f"API not reachable at {config.api_base_url}.\n\n{exc}", icon="🔌")
        st.caption("Start the API with `make api`, or run the UI with `-- --fixtures`.")
        return
    st.success(f"API {health.status} · v{health.version}", icon="✅")
    bits = [f"{health.kb_restaurant_count} restaurants in the KB"]
    if health.kb_snapshot_at:
        bits.append(f"snapshot {health.kb_snapshot_at:%Y-%m-%d}")
    bits.append("LLM configured" if health.llm_configured else "**no LLM configured**")
    bits.append("web search configured" if health.web_search_configured else "web search degraded")
    st.caption(" · ".join(bits))


def _trace_body(*, collapsible: bool = False) -> None:
    """The polling body of the trace fragment.

    Polls first, then renders, so the newest page is on screen the moment it arrives. The
    app-scoped rerun at the end fires exactly once — on the tick that completes the run — and
    is what hands control back to the picks pane.
    """
    was_complete = bool(st.session_state.ui_run_complete)
    _poll_once()

    if st.session_state.ui_error:
        st.error(st.session_state.ui_error, icon="⛔")

    render_trace(
        _events(),
        run_complete=bool(st.session_state.ui_run_complete),
        collapsible=collapsible,
    )

    if not was_complete and st.session_state.ui_run_complete:
        st.rerun(scope="app")


def _render_trace_pane(config: UiConfig, *, collapsible: bool = False) -> None:
    if st.session_state.ui_run_id is None:
        st.caption(
            "Every step, tool call and model call this run makes will appear below, with its "
            "cost and its reasoning. Answer the questionnaire to start a run."
        )
        return
    interval = None if st.session_state.ui_run_complete else config.poll_interval_s

    def _body() -> None:
        _trace_body(collapsible=collapsible)

    # The expander is created *inside* the fragment, not around it. Its label carries the live
    # event count and spend, and a label rendered outside would only refresh on an app-scoped
    # rerun - so during the run it would sit at whatever the figures were when the page last
    # reloaded, which is the one moment those numbers are worth showing.
    fragment = st.fragment(run_every=interval)(_body)
    fragment()


def _render_picks_pane() -> None:
    result = _result()
    if result is not None:
        render_picks_pane(result)
        return
    st.markdown(pane_heading("Where to eat"), unsafe_allow_html=True)
    if st.session_state.ui_run_id is None:
        st.caption("No run yet.")
    elif st.session_state.ui_error:
        st.error("The run did not produce an answer. The trace on the left shows how far it got.")
    else:
        st.caption("Working on it — the trace on the left is live.")


def main() -> None:
    _init_state()
    # Before anything renders: the stylesheet has to be in the document when the first row
    # arrives, or the trace flashes unstyled on every rerun.
    inject_theme()
    request = _render_sidebar(CONFIG)
    _render_mode_banner(CONFIG)

    if request is not None:
        _start_run(request)

    if st.session_state.ui_run_id is None and st.session_state.ui_error:
        # A submission that never started a run has no trace pane to report into, so the
        # failure is shown here. Silently discarding it would look exactly like a hung
        # backend, which is the one thing an honest failure must never look like.
        st.error(
            f"The run could not be started. {st.session_state.ui_error}",
            icon="⛔",
        )

    shown_request = st.session_state.ui_request
    result = _result()
    if result is not None:
        shown_request = result.request
    if shown_request is not None:
        with st.expander("The answers this run was given", expanded=False):
            st.json(cast(PlanRequest, shown_request).model_dump(mode="json"))

    if st.session_state.ui_layout == LAYOUT_SIDE_BY_SIDE:
        trace_col, picks_col = st.columns([5, 6], gap="large")
        with trace_col:
            _render_trace_pane(CONFIG)
        with picks_col:
            _render_picks_pane()
    else:
        _render_picks_pane()
        st.divider()
        _render_trace_pane(CONFIG, collapsible=True)


main()
