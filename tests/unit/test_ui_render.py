"""The UI's layering rule and its render logic.

Three groups of tests:

1. **The layering proof.** A static `ast` scan of the whole `ui/` tree asserting that it
   imports nothing from `dinewise.agents`, `.retrieval`, `.kb`, `.llm` or `.db`. Static
   rather than a `sys.modules` check after an import, because the scan cannot be fooled by
   import order, by a lazy import inside a function, or by whatever a previous test happened
   to pull in — and because importing `ui/app.py` outside a Streamlit script run is not a
   thing the app is built to survive.

2. **The display logic**, as pure functions: which kinds may be declared as an allergy, how
   the two dietary controls merge, what a `ConstraintCell` looks like on screen, what the
   running cost adds up to.

3. **Actual rendering**, via `streamlit.testing.v1.AppTest`, which executes `ui/app.py`
   headlessly — no browser and no port binding, which the sandbox denies anyway. This is how
   far automated verification can go: it proves the script runs, the widgets exist with the
   right options, the polling loop advances, and the safety-critical text reaches the page.
   It does not prove anything about what the page *looks* like.
"""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from streamlit.testing.v1 import AppTest

from dinewise.schemas import (
    ANYWHERE,
    PREFERENCE_ONLY_KINDS,
    Citation,
    ConstraintCell,
    ConstraintStatus,
    DecisionEvent,
    DegradationEvent,
    DietKind,
    DiningStyle,
    ErrorEvent,
    EventKind,
    ModelCallEvent,
    Pick,
    PlanRequest,
    PlanResponse,
    PriceBand,
    RunEndEvent,
    RunStartEvent,
    Severity,
    StepEndEvent,
    StepStartEvent,
    ToolCallEvent,
    TraceEvent,
    TraceEventPage,
)
from ui import theme
from ui.components import picks_pane, questionnaire, trace_pane
from ui.config import ENV_API_BASE_URL, ENV_FIXTURE_MODE, load_config
from ui.fixtures import CLEAN, DEGRADED, HARD_CASE, events_path, plan_path
from ui.theme import LAYOUT_SIDE_BY_SIDE

REPO_ROOT = Path(__file__).resolve().parents[2]
UI_ROOT = REPO_ROOT / "ui"
APP_PATH = UI_ROOT / "app.py"
PACIFIC = ZoneInfo("America/Los_Angeles")

FORBIDDEN_MODULES = (
    "dinewise.agents",
    "dinewise.retrieval",
    "dinewise.kb",
    "dinewise.llm",
    "dinewise.db",
    "dinewise.safety",
    "dinewise.tools",
    "dinewise.trace",
    "dinewise.api",
)
"""Everything below the wire contract. The brief requires the questionnaire's answers to pass
"through a backend you build", so the UI reaching into any of these in-process would bypass
the backend it is supposed to be exercising."""


# ---------------------------------------------------------------------------
# 1 · The layering rule
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set[str]:
    """Every module name imported by one file, including inside functions."""
    tree = ast.parse(path.read_text(), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _ui_python_files() -> list[Path]:
    return sorted(p for p in UI_ROOT.rglob("*.py") if "__pycache__" not in p.parts)


def test_the_scan_actually_covers_the_ui_tree() -> None:
    """A scan over an empty file list would pass vacuously, which is the way this kind of
    test usually rots."""
    files = _ui_python_files()
    assert APP_PATH in files
    assert len(files) >= 8


@pytest.mark.parametrize("path", _ui_python_files(), ids=lambda p: str(p.relative_to(UI_ROOT)))
def test_the_ui_imports_nothing_below_the_wire_contract(path: Path) -> None:
    imported = _imported_modules(path)
    offenders = sorted(
        name
        for name in imported
        for forbidden in FORBIDDEN_MODULES
        if name == forbidden or name.startswith(f"{forbidden}.")
    )
    assert not offenders, f"{path.relative_to(REPO_ROOT)} imports {offenders}"


@pytest.mark.parametrize("path", _ui_python_files(), ids=lambda p: str(p.relative_to(UI_ROOT)))
def test_the_only_dinewise_package_the_ui_touches_is_schemas(path: Path) -> None:
    """Stronger than the deny-list above and the rule as actually intended: the shared
    contract is the whole of the UI's dependency on the backend's code."""
    dinewise_imports = {name for name in _imported_modules(path) if name.startswith("dinewise")}
    assert all(
        name == "dinewise.schemas" or name.startswith("dinewise.schemas.")
        for name in dinewise_imports
    ), f"{path.relative_to(REPO_ROOT)} imports {sorted(dinewise_imports)}"


def test_only_the_ui_config_module_reads_the_environment() -> None:
    """Hard rule 4, applied per process: one reader of `os.environ` and `sys.argv`, so the
    rest of the UI is a pure function of a `UiConfig`."""
    readers = {
        path.relative_to(UI_ROOT).as_posix()
        for path in _ui_python_files()
        if {"os", "os.environ", "sys"} & _imported_modules(path)
    }
    assert readers == {"config.py"}


# ---------------------------------------------------------------------------
# 2a · Questionnaire logic — the safety-critical part
# ---------------------------------------------------------------------------


def test_no_dietary_practice_is_offered_as_an_allergy() -> None:
    """Halal, kosher, vegan, vegetarian and pescatarian are practices, not allergens.
    `DietaryNeed` refuses `severity=allergy` for them, so a UI that offered them would be
    building a form whose submission the schema rejects."""
    offered = set(questionnaire.allergy_kinds())
    assert offered.isdisjoint(PREFERENCE_ONLY_KINDS)
    assert offered == set(DietKind) - PREFERENCE_ONLY_KINDS


def test_every_offered_allergy_kind_can_really_be_declared_as_an_allergy() -> None:
    for kind in questionnaire.allergy_kinds():
        need = questionnaire.build_dietary_needs(preferences=(), allergies=(kind,))[0]
        assert need.severity is Severity.ALLERGY
        assert need.requires_verified_evidence is True


def test_the_allergy_options_are_derived_so_a_schema_change_propagates() -> None:
    """If a kind is added to `PREFERENCE_ONLY_KINDS`, it must leave the allergy picker on the
    next run with no edit here. This asserts the derivation rather than a frozen list."""
    assert questionnaire.allergy_kinds() == tuple(
        k for k in DietKind if k not in PREFERENCE_ONLY_KINDS
    )


def test_every_kind_may_be_declared_as_a_preference() -> None:
    """Gluten-free as a taste preference is a different answer from coeliac disease; the
    severity raises the evidence bar, not the kind."""
    assert set(questionnaire.preference_kinds()) == set(DietKind)


def test_a_kind_declared_both_ways_is_kept_at_the_stricter_severity() -> None:
    """The opposite direction would silently downgrade a medical constraint to a taste, which
    is the exact failure the two separate controls exist to prevent."""
    needs = questionnaire.build_dietary_needs(
        preferences=(DietKind.GLUTEN_FREE, DietKind.VEGAN),
        allergies=(DietKind.GLUTEN_FREE,),
    )
    by_kind = {n.kind: n for n in needs}
    assert by_kind[DietKind.GLUTEN_FREE].severity is Severity.ALLERGY
    assert by_kind[DietKind.VEGAN].severity is Severity.PREFERENCE
    assert len(needs) == 2, "PlanRequest forbids a kind appearing twice"


def test_the_allergy_note_is_attached_to_the_allergy_not_to_preferences() -> None:
    needs = questionnaire.build_dietary_needs(
        preferences=(DietKind.HALAL,),
        allergies=(DietKind.PEANUT_FREE,),
        allergy_note="  anaphylaxis, carries an EpiPen  ",
    )
    by_kind = {n.kind: n for n in needs}
    assert by_kind[DietKind.PEANUT_FREE].note == "anaphylaxis, carries an EpiPen"
    assert by_kind[DietKind.HALAL].note is None


def test_an_empty_or_anywhere_neighborhood_selection_maps_to_the_sentinel() -> None:
    assert questionnaire.resolve_neighborhoods(()) == (ANYWHERE,)
    assert questionnaire.resolve_neighborhoods((questionnaire.ANYWHERE_LABEL,)) == (ANYWHERE,)
    assert questionnaire.resolve_neighborhoods((questionnaire.ANYWHERE_LABEL, "Mission")) == (
        ANYWHERE,
    )


class TestNeighborhoodLabelsBecomeSlugs:
    """The multiselect shows names; the knowledge base is indexed by slugs.

    This test previously asserted that labels were passed through verbatim, which is what the
    code did and was wrong: the retrieval filter matched no row, the planner dropped every
    unrecognised entry, and its `or config.slugs` fallback widened the search to the whole
    city. A user asking for Hayes Valley got five neighborhoods and was told nothing.
    """

    def test_a_label_that_differs_from_its_slug_is_translated(self) -> None:
        """The two that actually differ. "Mission" lowercases to its own slug by luck, which
        is why the bug survived: the easy case looked fine."""
        assert questionnaire.resolve_neighborhoods(("Hayes Valley",)) == ("hayes-valley",)
        assert questionnaire.resolve_neighborhoods(("Bayview-Hunters Point",)) == ("bayview",)

    def test_several_labels_keep_their_order(self) -> None:
        assert questionnaire.resolve_neighborhoods(("Mission", "Chinatown")) == (
            "mission",
            "chinatown",
        )

    def test_every_offered_label_resolves_to_a_real_slug(self) -> None:
        """Guards the pair of readers against drift. Every option the multiselect offers must
        map to a slug the KB actually holds, or the UI offers coverage that does not exist."""
        labels, _cuisines = questionnaire.load_vocabulary()
        mapping = questionnaire.neighborhood_slugs()
        assert labels, "the config should have been found"
        for label in labels:
            assert label in mapping, f"{label!r} is offered but has no slug"

    def test_an_unknown_label_passes_through_rather_than_vanishing(self) -> None:
        """So the backend can report it as uncovered. Silently dropping it here would recreate
        the original bug one layer up."""
        assert questionnaire.resolve_neighborhoods(("Outer Sunset",)) == ("Outer Sunset",)

    def test_the_label_lookup_inverts_the_slug_lookup(self) -> None:
        """`picks_pane` renders a response with this; a one-way mapping would show the slug."""
        for label, slug in questionnaire.neighborhood_slugs().items():
            assert questionnaire.neighborhood_label(slug) == label


def test_the_request_carries_a_pacific_timezone_aware_datetime() -> None:
    """`PlanRequest` rejects a naive datetime, and the zone must be San Francisco's rather
    than whatever the machine running the UI happens to be set to."""
    request = _build_request()
    assert request.when.tzinfo is not None
    assert request.when.utcoffset() == dt.timedelta(hours=-8)
    assert request.when.hour == 19


def test_the_questionnaire_builds_a_request_the_contract_accepts() -> None:
    request = _build_request()
    assert request.party_size == 8
    assert {n.kind for n in request.allergies} == {DietKind.GLUTEN_FREE}
    assert {n.kind for n in request.preferences} == {DietKind.HALAL}
    assert request.budget_min is PriceBand.BUDGET
    assert request.budget_max is PriceBand.UPSCALE


def test_a_blank_free_text_answer_becomes_none_rather_than_an_empty_string() -> None:
    request = _build_request(style_notes="   ")
    assert request.style_notes is None


def _build_request(style_notes: str | None = "quiet enough to talk") -> PlanRequest:
    return questionnaire.build_request(
        neighborhood_labels=("Bayview-Hunters Point",),
        party_size=8,
        cuisines=("middle_eastern",),
        preferences=(DietKind.HALAL,),
        allergies=(DietKind.GLUTEN_FREE,),
        allergy_note="coeliac",
        budget_min=PriceBand.BUDGET,
        budget_max=PriceBand.UPSCALE,
        styles=(DiningStyle.FAMILY_FRIENDLY,),
        style_notes=style_notes,
        date=dt.date(2026, 12, 25),
        time=dt.time(19, 0),
    )


def test_the_questionnaire_vocabulary_comes_from_the_knowledge_bases_own_config() -> None:
    hoods, cuisines = questionnaire.load_vocabulary()
    assert "Bayview-Hunters Point" in hoods
    assert "mexican" in cuisines


def test_a_missing_config_file_offers_nothing_rather_than_a_hardcoded_fallback(
    tmp_path: Path,
) -> None:
    """Offering neighborhoods the KB has no vocabulary for would be a quiet way of claiming
    coverage we do not have."""
    assert questionnaire.load_vocabulary(tmp_path / "absent.yaml") == ((), ())


# ---------------------------------------------------------------------------
# 2b · Trace pane display logic
# ---------------------------------------------------------------------------


def _all_event_kinds_sample() -> tuple[TraceEvent, ...]:
    at = dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC)
    return (
        RunStartEvent(trace_id="t", seq=0, at=at, request_digest="sha256:x"),
        StepStartEvent(trace_id="t", seq=1, at=at, label="Plan"),
        ModelCallEvent(trace_id="t", seq=2, at=at, model="m", purpose="planner"),
        ToolCallEvent(trace_id="t", seq=3, at=at, tool="kb_search"),
        DecisionEvent(trace_id="t", seq=4, at=at, decision="d", chosen="c", because="why"),
        DegradationEvent(trace_id="t", seq=5, at=at, stage="s", what_failed="f", consequence="c"),
        ErrorEvent(trace_id="t", seq=6, at=at, where="w", error_type="E", message="m"),
        StepEndEvent(trace_id="t", seq=7, at=at, label="Plan", duration_ms=10),
        RunEndEvent(trace_id="t", seq=8, at=at, status="complete", duration_ms=20),
    )


def test_every_event_kind_has_a_badge_and_a_headline() -> None:
    """A kind added to the contract with no badge would otherwise surface as a `KeyError` in
    front of the user, in the pane the brief weights most heavily."""
    assert set(trace_pane.BADGE_TEXT) == set(EventKind)
    assert set(trace_pane.BADGE_COLOR) == set(EventKind)
    for event in _all_event_kinds_sample():
        assert trace_pane.badge(event.kind)
        assert trace_pane.headline(event)
    assert {e.kind for e in _all_event_kinds_sample()} == set(EventKind)


def test_degradation_and_error_are_the_kinds_singled_out_for_a_callout() -> None:
    assert {EventKind.DEGRADATION, EventKind.ERROR} == trace_pane.ALARMING_KINDS


# ---------------------------------------------------------------------------
# 2c · The presentation layer
# ---------------------------------------------------------------------------
#
# `ui/theme.py` renders raw HTML, which is a liability this project otherwise spends real
# effort avoiding - so the escaping is tested at every point untrusted text can enter, not
# assumed from reading the builders. The trace re-renders content this system does not control:
# a tool's `result_preview` is text lifted off a restaurant's page, a model `error` is a
# provider's message, and a pick's name and website come from the knowledge base.


def _pick_with(**overrides: object) -> Pick:
    """A minimal valid pick. Every field the presentation tests vary is an override, so a test
    names only the thing it is about."""
    base: dict[str, object] = {
        "rank": 1,
        "restaurant_id": "ex_1",
        "name": "Example Grill",
        "neighborhood": "Bayview-Hunters Point",
        "website": "https://example.com/example-grill",
        "phone": "+15555550110",
        "why": "Placeholder reasoning.",
    }
    base.update(overrides)
    return Pick.model_validate(base)


def test_every_event_kind_has_a_rail_colour() -> None:
    """A kind with no entry would render with the fallback grey and lose its grouping, which is
    the one thing making a forty-event trace scannable."""
    assert set(theme.ACCENT) == set(EventKind)


def test_a_rows_headline_and_metadata_are_escaped() -> None:
    row = theme.event_row_html(
        kind=EventKind.TOOL_CALL,
        badge="TOOL",
        headline="<script>alert(1)</script>",
        meta="+1ms",
        node="retriever",
    )
    assert "<script>" not in row
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in row


def test_a_tool_result_preview_from_a_web_page_is_rendered_as_text() -> None:
    """The specific case: a restaurant publishes a page, we fetch it, the digest reaches the
    trace. `safety/injection.py` keeps that content out of the model's instructions; this keeps
    it out of our own DOM."""
    event = ToolCallEvent(
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC),
        tool="web_fetch",
        result_digest="<img src=x onerror=alert(1)>",
    )
    detail = trace_pane.detail_html(event)
    assert "<img" not in detail
    assert "&lt;img src=x onerror=alert(1)&gt;" in detail


def test_a_failed_model_calls_provider_message_is_escaped() -> None:
    event = ModelCallEvent(
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC),
        model="m",
        purpose="writer",
        ok=False,
        error="<b>503</b>",
    )
    assert "<b>" not in trace_pane.detail_html(event)


def test_a_link_escapes_its_href_as_well_as_its_text() -> None:
    """An unescaped quote in a URL ends the attribute and puts whatever follows into the tag,
    and these URLs come from the knowledge base and from pages fetched off the live web."""
    link = theme.link_html('https://evil.test/" onmouseover="alert(1)', "evil.test")
    assert ' onmouseover="alert(1)"' not in link
    assert "&quot;" in link


def test_a_replayed_tool_call_keeps_a_loud_flag_rather_than_a_dim_clause() -> None:
    """Conventions: a replayed run must never be mistakable for a live one. A grey clause
    between a result count and a digest would make it exactly that."""
    event = ToolCallEvent(
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC),
        tool="web_search",
        from_cassette=True,
        result_count=5,
    )
    detail = trace_pane.detail_html(event)
    assert "dw-flag-replay" in detail
    assert "REPLAYED FROM CASSETTE" in detail


def test_a_decisions_reasoning_keeps_its_own_block() -> None:
    event = DecisionEvent(
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 15, 19, 0, tzinfo=dt.UTC),
        decision="escalate",
        chosen="yes",
        because="Bayview is tagged thin",
    )
    detail = trace_pane.detail_html(event)
    assert "dw-because" in detail
    assert "Bayview is tagged thin" in detail


def test_a_url_is_shortened_for_reading_and_never_for_linking() -> None:
    assert theme.short_url("https://www.sushirrito.com/") == "www.sushirrito.com"
    long_url = "https://example.com/" + "a" * 80
    assert len(theme.short_url(long_url)) <= 38
    assert theme.short_url(long_url).endswith("…")


def test_a_pick_name_and_address_from_the_knowledge_base_are_escaped() -> None:
    pick = _pick_with(name="<script>x</script>", address="<i>226 Kearny</i>")
    header = picks_pane.pick_header_html(pick)
    assert "<script>" not in header
    assert "<i>226 Kearny</i>" not in header
    assert "&lt;script&gt;x&lt;/script&gt;" in header


def test_a_picks_contact_details_stay_clickable_with_the_full_url_in_the_href() -> None:
    pick = _pick_with(website="https://www.sushirrito.com/menu/lunch", phone="+14155449868")
    contact = picks_pane.contact_html(pick)
    assert 'href="https://www.sushirrito.com/menu/lunch"' in contact
    assert 'href="tel:+14155449868"' in contact
    assert "https://www.sushirrito.com/menu/lunch</a>" not in contact, (
        "the full URL as link text is what wrapped across two lines"
    )


def test_a_fallback_pick_is_chipped_as_a_backup_rather_than_ranked() -> None:
    assert ">BACKUP</span>" in picks_pane.pick_header_html(_pick_with(is_fallback=True, rank=4))
    assert ">#2</span>" in picks_pane.pick_header_html(_pick_with(rank=2))


def test_elapsed_time_is_measured_from_the_first_event() -> None:
    page = TraceEventPage.model_validate_json(events_path(HARD_CASE).read_text())
    origin = trace_pane.trace_origin(page.events)
    assert trace_pane.elapsed_ms(page.events[0], origin) == 0
    assert trace_pane.elapsed_ms(page.events[-1], origin) == 37090


def test_an_events_own_duration_comes_from_whichever_field_the_schema_records_it_in() -> None:
    events = {e.kind: e for e in _all_event_kinds_sample()}
    assert trace_pane.duration_ms(events[EventKind.STEP_END]) == 10
    assert trace_pane.duration_ms(events[EventKind.RUN_END]) == 20
    assert trace_pane.duration_ms(events[EventKind.MODEL_CALL]) == 0
    assert trace_pane.duration_ms(events[EventKind.DECISION]) is None


def test_the_running_cost_matches_the_final_cost_the_api_reports() -> None:
    """The trace's running total and `PlanResponse.cost` are two accounts of the same money;
    if they disagree, one of them is wrong and the user cannot tell which."""
    for scenario in (CLEAN, HARD_CASE, DEGRADED):
        page = TraceEventPage.model_validate_json(events_path(scenario).read_text())
        response = PlanResponse.model_validate_json(plan_path(scenario).read_text())
        running = trace_pane.running_cost(page.events)
        assert running.total_usd == pytest.approx(response.cost.total_usd, abs=1e-6)
        assert running.total_tokens_in == response.cost.total_tokens_in
        assert running.total_tokens_out == response.cost.total_tokens_out


def test_the_running_cost_of_an_empty_trace_is_zero_not_an_error() -> None:
    cost = trace_pane.running_cost(())
    assert cost.total_usd == 0.0
    assert cost.by_node == {}


def test_a_model_fallback_is_attributed_to_the_node_that_made_the_call() -> None:
    page = TraceEventPage.model_validate_json(events_path(HARD_CASE).read_text())
    cost = trace_pane.running_cost(page.events)
    assert "verifier" in cost.by_node
    assert cost.by_node["verifier"] > 0


def test_the_tool_call_digest_shows_the_result_without_the_payload() -> None:
    event = ToolCallEvent(
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 15, tzinfo=dt.UTC),
        tool="web_fetch",
        args={"url": "https://example.com/menu"},
        result_digest="sha256:abc",
        result_preview="dedicated gluten-free fryer",
        result_count=1,
        error="HTTP 404",
    )
    lines = "\n".join(trace_pane.digest_lines(event))
    assert "https://example.com/menu" in lines
    assert "sha256:abc" in lines
    assert "results: 1" in lines
    assert "HTTP 404" in lines


# ---------------------------------------------------------------------------
# 2c · Picks pane display logic
# ---------------------------------------------------------------------------


def test_every_constraint_status_has_a_distinct_glyph() -> None:
    """Four states, four glyphs: 'we don't know' and 'no' must not collapse into one mark."""
    assert set(picks_pane.STATUS_GLYPH) == set(ConstraintStatus)
    assert set(picks_pane.STATUS_LABEL) == set(ConstraintStatus)
    assert set(picks_pane.STATUS_COLOR) == set(ConstraintStatus)
    assert len(set(picks_pane.STATUS_GLYPH.values())) == len(ConstraintStatus)
    assert picks_pane.STATUS_GLYPH[ConstraintStatus.VERIFIED] == "✓"
    assert picks_pane.STATUS_GLYPH[ConstraintStatus.CALL_TO_CONFIRM] == "?"
    assert picks_pane.STATUS_GLYPH[ConstraintStatus.FAILS] == "✗"


def test_a_phone_number_becomes_a_dialable_tel_link() -> None:
    assert picks_pane.tel_href("+15555550100") == "tel:+15555550100"
    assert picks_pane.tel_href("+1 (555) 555-0100") == "tel:+15555550100"
    assert picks_pane.tel_href("555 555 0100") == "tel:5555550100"


def test_the_constraint_matrix_names_the_severity_of_each_row() -> None:
    """A row that does not say whether it is an allergy or a preference invites the reader to
    treat them as the same thing, which is the failure the whole design is arranged around."""
    pick = _pick_with_cells()
    table = picks_pane.constraint_table_markdown(pick)
    assert "gluten-free (allergy)" in table
    assert "halal (preference)" in table
    assert "✓" in table and "?" in table


def test_a_cell_needing_a_call_is_identified_so_it_can_be_paired_with_the_phone() -> None:
    pick = _pick_with_cells()
    needing = picks_pane.cells_needing_a_call(pick)
    assert [c.kind for c in needing] == [DietKind.GLUTEN_FREE]
    assert needing[0].question_to_ask


def test_evidence_chips_carry_source_fetched_at_and_a_link() -> None:
    citation = Citation(
        id="c1",
        url="https://example.com/menu",
        snippet="dedicated gluten-free fryer",
        source="first_party_site",
        fetched_at=dt.datetime(2026, 12, 14, tzinfo=dt.UTC),
    )
    chip = picks_pane.citation_chip(citation)
    assert "first_party_site" in chip
    assert "2026-12-14" in chip
    assert "(https://example.com/menu)" in chip


def test_citations_are_resolved_in_the_order_the_pick_refers_to_them() -> None:
    response = PlanResponse.model_validate_json(plan_path(HARD_CASE).read_text())
    pick = response.picks[0]
    assert [c.id for c in picks_pane.citations_for(pick, response)] == list(pick.citation_ids)


def test_a_dangling_citation_id_is_skipped_rather_than_crashing_the_pane() -> None:
    response = PlanResponse.model_validate_json(plan_path(HARD_CASE).read_text())
    pick = response.picks[0].model_copy(update={"citation_ids": ("c1", "c99")})
    assert [c.id for c in picks_pane.citations_for(pick, response)] == ["c1"]


def _pick_with_cells() -> Pick:
    return Pick(
        rank=1,
        restaurant_id="ex_1",
        name="Example Grill",
        neighborhood="Bayview-Hunters Point",
        website="https://example.com/example-grill",
        phone="+15555550110",
        why="Placeholder reasoning.",
        constraints=(
            ConstraintCell(
                kind=DietKind.HALAL,
                severity=Severity.PREFERENCE,
                status=ConstraintStatus.VERIFIED,
                detail="States certified halal | with a pipe in the text",
            ),
            ConstraintCell(
                kind=DietKind.GLUTEN_FREE,
                severity=Severity.ALLERGY,
                status=ConstraintStatus.CALL_TO_CONFIRM,
                question_to_ask="Do you have a dedicated gluten-free fryer?",
            ),
        ),
    )


def test_a_pipe_in_a_detail_does_not_break_the_markdown_table() -> None:
    table = picks_pane.constraint_table_markdown(_pick_with_cells())
    halal_row = next(line for line in table.splitlines() if "halal" in line)
    unescaped_pipes = halal_row.count("|") - halal_row.count("\\|")
    assert unescaped_pipes == 4, halal_row


# ---------------------------------------------------------------------------
# 2d · Config
# ---------------------------------------------------------------------------


def test_fixture_mode_is_opt_in_from_the_cli_or_the_environment() -> None:
    assert load_config(argv=[], environ={}).fixture_mode is False
    assert load_config(argv=["--fixtures"], environ={}).fixture_mode is True
    assert load_config(argv=[], environ={ENV_FIXTURE_MODE: "1"}).fixture_mode is True
    assert load_config(argv=[], environ={ENV_FIXTURE_MODE: "no"}).fixture_mode is False


def test_the_api_base_url_can_be_overridden_and_is_normalised() -> None:
    config = load_config(argv=["--api-base-url=http://api.example:9000/"], environ={})
    assert config.api_base_url == "http://api.example:9000"
    assert config.poll_interval_s == 0.5


# ---------------------------------------------------------------------------
# 3 · Actual rendering, headless
# ---------------------------------------------------------------------------


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> AppTest:
    """`ui/app.py` executed headlessly in fixture mode."""
    monkeypatch.setenv(ENV_FIXTURE_MODE, "1")
    at = AppTest.from_file(str(APP_PATH), default_timeout=60)
    at.run()
    return at


def _play_to_completion(at: AppTest, scenario: str) -> AppTest:
    """Submit the questionnaire and poll until the recorded trace has played out."""
    at.selectbox(key="ui_scenario").set_value(scenario).run()
    at.button[0].click().run()
    for _ in range(60):
        if at.session_state["ui_run_complete"]:
            break
        at.run()
    assert at.session_state["ui_run_complete"], "the replay never finished"
    assert not at.exception
    return at


def test_the_app_runs_and_announces_fixture_mode_before_anything_else(app: AppTest) -> None:
    """A screenshot of recorded data must never be mistakable for a live run."""
    assert not app.exception
    banners = " ".join(e.value for e in app.error)
    assert "FIXTURE MODE" in banners
    assert "not a live run" in banners
    body = " ".join(m.value for m in app.markdown)
    assert "Where to eat" in body
    assert "will appear below" in " ".join(c.value for c in app.caption), (
        "the trace pane must say what it is going to show before a run exists"
    )


def test_the_rendered_allergy_control_offers_no_dietary_practice(app: AppTest) -> None:
    """The derivation, as it actually reaches the screen."""
    allergy_options = set(app.multiselect(key="q_allergies").options)
    for kind in PREFERENCE_ONLY_KINDS:
        assert questionnaire.kind_label(kind) not in allergy_options
    assert questionnaire.kind_label(DietKind.PEANUT_FREE) in allergy_options
    preference_options = set(app.multiselect(key="q_preferences").options)
    assert questionnaire.kind_label(DietKind.HALAL) in preference_options


def test_allergies_and_preferences_are_two_separate_controls(app: AppTest) -> None:
    keys = {m.key for m in app.multiselect}
    assert {"q_allergies", "q_preferences"} <= keys
    assert app.multiselect(key="q_allergies").label != app.multiselect(key="q_preferences").label


def test_the_allergy_control_carries_the_hard_constraint_warning(app: AppTest) -> None:
    warnings = " ".join(w.value for w in app.warning)
    assert "hard constraint" in warnings
    assert "verified first-party statement" in warnings
    assert "never infer" in warnings


def test_the_trace_pane_polls_incrementally_rather_than_dumping_the_whole_run(
    app: AppTest,
) -> None:
    app.selectbox(key="ui_scenario").set_value(HARD_CASE).run()
    app.button[0].click().run()
    first = len(app.session_state["ui_events"])
    assert 0 < first < 25, "the first poll should bring back one page, not the whole trace"
    app.run()
    assert len(app.session_state["ui_events"]) > first


def test_the_finished_hard_case_renders_the_trace_and_the_picks_side_by_side(
    app: AppTest,
) -> None:
    """The brief's literal arrangement, which is now one click rather than the default. Selected
    explicitly here: a test named "side by side" that silently measured whatever the default
    happened to be would stop testing the thing in its own name the next time it changed."""
    app.radio(key="ui_layout").set_value(LAYOUT_SIDE_BY_SIDE).run()
    at = _play_to_completion(app, HARD_CASE)
    assert len(at.session_state["ui_events"]) == 25

    body = " ".join(m.value for m in at.markdown)
    # Trace: the decision's `because` text, and the model substitution, both visible. `because`
    # is why the trace explains rather than merely lists, so it keeps its own tinted block in
    # the row instead of being folded into the dim sub-line beside the timings.
    assert "Bayview is tagged thin" in body
    assert "dw-because" in body, "the reasoning must keep its own block, not the dim run"
    assert "Model substituted" in " ".join(e.value for e in at.error)
    assert "anthropic/claude-sonnet-4-5" in " ".join(e.value for e in at.error)
    # Picks: contact details as clickable links. The href carries the whole URL; the link
    # text is shortened, because printing the full URL wrapped it across two lines in a column
    # that also has to hold a phone number.
    assert 'href="https://example.com/example-grill"' in body
    assert "example.com/example-grill" in body, "the link text must still name the site"
    assert 'href="tel:+15555550110"' in body
    # Running totals.
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Events"] == "25"
    assert metrics["Cost so far"] == "$0.0523"


def test_an_unverifiable_allergy_shows_the_question_and_the_phone_number_together(
    app: AppTest,
) -> None:
    """The product's entire answer for an allergy it cannot verify. Half an answer is a phone
    number with no question attached, so the two must appear in the same block."""
    at = _play_to_completion(app, HARD_CASE)
    pairings = [
        w.value
        for w in at.warning
        if "gluten-free (allergy)" in w.value and "could not verify" in w.value
    ]
    assert pairings, "no call-to-confirm pairing was rendered"
    for pairing in pairings:
        assert "tel:+1555555" in pairing
        assert "dedicated gluten-free fryer" in pairing or "shares a fryer" in pairing


def test_the_what_i_could_not_verify_panel_is_rendered_and_not_collapsed(
    app: AppTest,
) -> None:
    at = _play_to_completion(app, HARD_CASE)
    body = " ".join(m.value for m in at.markdown)
    assert "What I couldn&#x27;t verify" in body or "What I couldn't verify" in body
    assert "gluten-free safety for a coeliac diner" in body
    # An honesty surface behind a closed expander is decoration.
    labels = " ".join(e.label for e in at.expander).lower()
    assert "verify" not in labels
    assert "degrad" not in labels


def test_the_allergy_disclaimer_is_shown_whenever_an_allergy_was_declared(
    app: AppTest,
) -> None:
    at = _play_to_completion(app, HARD_CASE)
    errors = " ".join(e.value for e in at.error)
    assert "Nothing on this page confirms" in errors


def test_a_degraded_run_says_what_was_lost_in_both_panes(app: AppTest) -> None:
    at = _play_to_completion(app, DEGRADED)
    warnings = " ".join(w.value for w in at.warning)
    assert "reduced capability" in warnings.lower()
    assert "Tavily returned 503" in warnings
    assert "Degraded — web_research" in warnings
    assert "Reduced capability on this run" in " ".join(m.value for m in at.markdown)


def test_a_clean_run_shows_no_degradation_panel_and_marks_the_replayed_tool_call(
    app: AppTest,
) -> None:
    at = _play_to_completion(app, CLEAN)
    body = " ".join(m.value for m in at.markdown)
    assert "Reduced capability on this run" not in body
    assert "REPLAYED FROM CASSETTE" in body, "a replayed tool call must be badged as replayed"
    assert "Everything claimed above is backed by a cited first-party source" not in body


def test_the_fallback_pick_is_labelled_as_a_fallback_not_ranked_with_the_others(
    app: AppTest,
) -> None:
    at = _play_to_completion(app, CLEAN)
    body = " ".join(m.value for m in at.markdown)
    assert ">#1</span>" in body and "Example Noodle House" in body
    assert ">BACKUP</span>" in body and "Example Sample Supper Club" in body
    assert "If none of those work" in body


# ---------------------------------------------------------------------------
# 3b · Live mode with no backend — the state a reviewer will hit first
# ---------------------------------------------------------------------------


@pytest.fixture
def live_app_with_no_backend(monkeypatch: pytest.MonkeyPatch) -> AppTest:
    """Live mode pointed at a port nothing is listening on."""
    monkeypatch.delenv(ENV_FIXTURE_MODE, raising=False)
    monkeypatch.setenv(ENV_API_BASE_URL, "http://127.0.0.1:9")
    at = AppTest.from_file(str(APP_PATH), default_timeout=60)
    at.run()
    return at


def test_an_unreachable_api_is_reported_without_crashing_the_page(
    live_app_with_no_backend: AppTest,
) -> None:
    at = live_app_with_no_backend
    assert not at.exception
    warnings = " ".join(w.value for w in at.warning)
    assert "API not reachable" in warnings
    assert "FIXTURE MODE" not in " ".join(e.value for e in at.error)
    assert "Live mode" in " ".join(c.value for c in at.caption)


def test_a_submission_that_never_starts_a_run_says_so_rather_than_looking_hung(
    live_app_with_no_backend: AppTest,
) -> None:
    """A failed POST has no trace pane to report into, so the failure has to surface in the
    main body — otherwise it is indistinguishable from a backend that is simply slow."""
    at = live_app_with_no_backend
    at.button[0].click().run()

    assert not at.exception
    assert at.session_state["ui_run_id"] is None
    assert "The run could not be started" in " ".join(e.value for e in at.error)


# ---- the trace pane must not depend on class identity ---------------------------------
#
# FOUND IN THE BROWSER, not here. The pane went down with
# `AttributeError: 'RunStartEvent' object has no attribute 'where'`: every `isinstance` branch
# in `headline` missed, dispatch fell through to the `ErrorEvent` case, and it read a field the
# event does not have. The same cause zeroed the cost readout in the same screenshot, because
# `running_cost` could not recognise a `ModelCallEvent` either - 45 events listed, `$0.0000`
# next to them.
#
# `streamlit run` reloads changed modules and a reloaded module defines NEW class objects. With
# `src/dinewise/schemas/trace.py` being edited, events arrived built from the reloaded classes
# while this renderer - untouched, so never reloaded - still held the originals. `isinstance`
# across two generations of one class is False, and no amount of correct schema or correct
# rendering code prevents it.
#
# The first attempted fix was wrong and these tests are written the way they are because of it:
# re-validating the stored events makes them come from the *newest* classes, which is the
# failing direction when the renderer is the stale side. Only dropping class identity from the
# dispatch fixes both directions, which is what `kind`-based `TypeGuard`s do.


def _reloaded_trace_module() -> object:
    """A second generation of `dinewise.schemas.trace`, as Streamlit's watcher produces."""
    import importlib

    import dinewise.schemas.trace as original

    return importlib.reload(original)


def test_an_event_from_a_reloaded_schema_module_still_renders() -> None:
    """The exact crash. The event is a `RunStartEvent` by every name you can print, and is
    not an instance of the `RunStartEvent` this module imported."""
    reloaded = _reloaded_trace_module()
    event = reloaded.RunStartEvent(  # type: ignore[attr-defined]
        trace_id="t",
        seq=0,
        at=dt.datetime(2026, 12, 16, 19, 0, tzinfo=dt.UTC),
        request_digest="sha256:abc",
    )
    assert not isinstance(event, RunStartEvent), (
        "this test asserts nothing unless the two class generations really differ"
    )
    assert trace_pane.headline(event) == "Run started"


def test_cost_is_counted_for_a_model_call_from_a_reloaded_module() -> None:
    """The silent half of the same defect: a wrong headline is visible, a wrong cost is not."""
    reloaded = _reloaded_trace_module()
    event = reloaded.ModelCallEvent(  # type: ignore[attr-defined]
        trace_id="t",
        seq=1,
        at=dt.datetime(2026, 12, 16, 19, 0, tzinfo=dt.UTC),
        purpose="planner",
        model="bedrock/us.anthropic.claude-haiku-5-5",
        tokens_in=1000,
        tokens_out=100,
        cost_usd=0.25,
        latency_ms=900,
    )
    summary = trace_pane.running_cost([event])
    assert summary.total_usd == pytest.approx(0.25)
    assert (summary.total_tokens_in, summary.total_tokens_out) == (1000, 100)


def test_the_dispatch_carries_no_isinstance_on_an_event() -> None:
    """Pins the mechanism rather than the symptom.

    The symptom tests above only fire when a reload has happened. This one holds always: the
    union declares `kind` as its discriminator, so dispatching on the class as well is a second
    encoding of the same fact, and it is the fragile one.
    """
    source = (Path(__file__).resolve().parents[2] / "ui/components/trace_pane.py").read_text()
    assert "isinstance(event" not in source


def test_the_default_layout_leads_with_the_answer_and_folds_the_trace(app: AppTest) -> None:
    """Three picks with their constraint matrices, evidence and unverified panel make the right
    column far taller than a screen, so side-by-side meant reading the answer and the trace by
    scrolling past each other. The default now leads with the answer.

    What it must not do is hide the trace: the brief requires it alongside the picks. So the
    expander is open while the run is in flight, and its label carries the event count, the spend
    and the token total, which therefore stay on screen whatever the expander is doing."""
    at = _play_to_completion(app, HARD_CASE)
    labels = [e.label for e in at.expander]
    trace_labels = [label for label in labels if label.startswith("Agent trace")]
    assert len(trace_labels) == 1, f"expected one folded trace, got {labels}"
    assert "25 event(s)" in trace_labels[0]
    assert "$0.0523" in trace_labels[0], "the spend must stay visible when the trace is folded"
    assert "tokens" in trace_labels[0]


def test_the_folded_trace_is_open_while_the_run_is_still_going(app: AppTest) -> None:
    """Watching the agent work is the part of this that is a feature rather than a log, so it
    folds only once the answer has arrived."""
    app.selectbox(key="ui_scenario").set_value(HARD_CASE).run()
    app.button[0].click().run()
    assert not app.session_state["ui_run_complete"], "this test needs a run in flight"
    trace = next(e for e in app.expander if e.label.startswith("Agent trace"))
    assert trace.proto.expanded, "the trace must be open while the agent is still working"
