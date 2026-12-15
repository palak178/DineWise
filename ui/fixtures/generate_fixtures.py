"""Generate the UI's recorded fixtures by constructing the real Pydantic models.

Run with `.venv/bin/python -m ui.fixtures.generate_fixtures`.

**Why every restaurant here is an obvious placeholder.** Hard rule 6 forbids synthesizing
restaurant data — no invented phone number, website, menu item or opening time, "not even as
a placeholder or test fixture that could reach the database". A fixture file is exactly the
kind of artifact that gets loaded somewhere it was not meant to go, and a plausible-looking
fake address with a working-shaped phone number is worse than no fixture at all, because it
looks verified. So every name is visibly fictional (`Example Noodle House`), every website is
on `example.com` (reserved by RFC 2606 for exactly this), and every phone number is in the
+1 555 0100–0199 range reserved for fiction. Anyone who sees one of these in a database
knows immediately that it did not come from the knowledge base.

**Why generate rather than hand-write the JSON.** The fixtures are the UI's demo path and the
input to its render tests. Hand-written JSON drifts from the schema the moment a field is
renamed, and drifts silently. Building `PlanResponse` and `TraceEventPage` here means a
contract change breaks this script loudly, which is the point.

The three scenarios mirror the cases the product has to get right:

1. `clean_kb_only` — everything answerable from the knowledge base, no escalation.
2. `hard_case_party_of_eight` — the canonical hard case: eight diners, one halal, one
   coeliac, a thin-coverage neighborhood, a public holiday. Live web calls in the trace, a
   `CALL_TO_CONFIRM` allergy cell paired with the phone number and the question to ask, and a
   non-empty "what I couldn't verify" list.
3. `degraded_web_unavailable` — web search down, so the answer is KB-only and says so.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from dinewise.schemas import (
    Citation,
    ConstraintCell,
    ConstraintStatus,
    CostSummary,
    DecisionEvent,
    Degradation,
    DegradationEvent,
    DietaryNeed,
    DietKind,
    DiningStyle,
    ErrorEvent,
    ModelCallEvent,
    Pick,
    PlanRequest,
    PlanResponse,
    PriceBand,
    RunEndEvent,
    RunStartEvent,
    RunStatus,
    Severity,
    StepEndEvent,
    StepStartEvent,
    ToolCallEvent,
    TraceEvent,
    TraceEventPage,
    UnverifiedItem,
)
from ui.fixtures import CLEAN, DEGRADED, HARD_CASE, events_path, plan_path

PACIFIC = ZoneInfo("America/Los_Angeles")

# Fixed clock. Fixtures that move every time they are regenerated are not fixtures.
KB_SNAPSHOT_AT = dt.datetime(2026, 12, 14, 3, 12, tzinfo=dt.UTC)
FETCHED_AT = dt.datetime(2026, 12, 14, 3, 12, tzinfo=dt.UTC)
LIVE_FETCHED_AT = dt.datetime(2026, 12, 15, 19, 4, tzinfo=dt.UTC)


def _citation(
    cid: str,
    *,
    url: str,
    snippet: str,
    source: str,
    fetched_at: dt.datetime = FETCHED_AT,
) -> Citation:
    return Citation(id=cid, url=url, snippet=snippet, source=source, fetched_at=fetched_at)


# ---------------------------------------------------------------------------
# 1 · Clean KB-only answer
# ---------------------------------------------------------------------------


def clean_kb_only() -> tuple[PlanResponse, TraceEventPage]:
    trace_id = "tr_fixture_clean"
    run_id = "run_fixture_clean"
    started = dt.datetime(2026, 12, 15, 19, 4, 0, tzinfo=dt.UTC)

    request = PlanRequest(
        neighborhoods=("Mission",),
        party_size=4,
        cuisines=("mexican", "latin_american"),
        dietary_needs=(DietaryNeed(kind=DietKind.VEGETARIAN, severity=Severity.PREFERENCE),),
        budget_min=PriceBand.BUDGET,
        budget_max=PriceBand.MODERATE,
        styles=(DiningStyle.LIVELY, DiningStyle.CASUAL),
        style_notes="somewhere we can linger over a long dinner",
        when=dt.datetime(2026, 12, 19, 19, 30, tzinfo=PACIFIC),
        max_picks=3,
    )

    citations = (
        _citation(
            "c1",
            url="https://example.com/noodle-house/menu",
            snippet="Our vegetarian section is marked V on every menu; the mushroom "
            "mains are cooked in a separate pan.",
            source="first_party_site",
        ),
        _citation(
            "c2",
            url="https://example.com/noodle-house/hours",
            snippet="Open Tuesday to Sunday, 5pm-11pm.",
            source="first_party_site",
        ),
        _citation(
            "c3",
            url="https://example.com/corner-cantina/about",
            snippet="A loud, busy room with communal tables; walk-ins only for parties under six.",
            source="first_party_site",
        ),
        _citation(
            "c4",
            url="https://example.com/placeholder-taqueria/menu",
            snippet="Vegetarian burrito and grilled-vegetable plates available daily.",
            source="first_party_site",
        ),
        _citation(
            "c5",
            url="https://example.com/sample-supper-club/hours",
            snippet="Dinner service from 5.30pm Wednesday to Saturday.",
            source="first_party_site",
        ),
    )

    veg_verified = ConstraintCell(
        kind=DietKind.VEGETARIAN,
        severity=Severity.PREFERENCE,
        status=ConstraintStatus.VERIFIED,
        detail="Menu page marks vegetarian dishes explicitly and states a separate pan.",
        citation_ids=("c1",),
    )
    veg_inferred = ConstraintCell(
        kind=DietKind.VEGETARIAN,
        severity=Severity.PREFERENCE,
        status=ConstraintStatus.INFERRED,
        detail="Inferred from the menu's vegetable-forward mains; no explicit statement.",
        citation_ids=("c4",),
    )

    picks = (
        Pick(
            rank=1,
            restaurant_id="ex_noodle_house",
            name="Example Noodle House",
            neighborhood="Mission",
            address="000 Example Street, San Francisco, CA",
            website="https://example.com/noodle-house",
            phone="+15555550100",
            price_band=PriceBand.MODERATE,
            cuisines=("mexican", "latin_american"),
            why="A loud, happy room that takes a party of four without a reservation, and "
            "the only one of the three with vegetarian dishes stated on the menu rather "
            "than inferred [c1]. Open until 11pm on Saturdays, so a long dinner is not "
            "rushed [c2].",
            citation_ids=("c1", "c2"),
            constraints=(veg_verified,),
            hours_note="Open 5pm-11pm on Saturday 19 December per the restaurant's own "
            "hours page, checked 14 December.",
        ),
        Pick(
            rank=2,
            restaurant_id="ex_corner_cantina",
            name="Example Corner Cantina",
            neighborhood="Mission",
            address="000 Sample Avenue, San Francisco, CA",
            website="https://example.com/corner-cantina",
            phone="+15555550101",
            price_band=PriceBand.BUDGET,
            cuisines=("mexican",),
            why="The liveliest of the three and the cheapest, with communal tables that "
            "suit four [c3]. Walk-ins only under six, which works in your favour here.",
            citation_ids=("c3",),
            constraints=(veg_inferred,),
            hours_note="Hours not restated for 19 December; the stored hours are from the "
            "14 December snapshot.",
        ),
        Pick(
            rank=3,
            restaurant_id="ex_placeholder_taqueria",
            name="Example Placeholder Taqueria",
            neighborhood="Mission",
            address="000 Placeholder Road, San Francisco, CA",
            website="https://example.com/placeholder-taqueria",
            phone="+15555550102",
            price_band=PriceBand.BUDGET,
            cuisines=("mexican",),
            why="Counter service rather than a sit-down room, so it ranks third for a long "
            "dinner, but it has vegetarian plates every day [c4] and is two minutes from "
            "the first pick if there is a queue.",
            citation_ids=("c4",),
            constraints=(veg_inferred,),
        ),
        Pick(
            rank=4,
            restaurant_id="ex_sample_supper_club",
            name="Example Sample Supper Club",
            neighborhood="Mission",
            address="000 Fixture Lane, San Francisco, CA",
            website="https://example.com/sample-supper-club",
            phone="+15555550103",
            price_band=PriceBand.UPSCALE,
            cuisines=("latin_american",),
            why="Backup: it is a price band above what you asked for and much quieter than "
            "'lively', but it seats four at short notice on a Saturday [c5] and meets every "
            "hard constraint.",
            citation_ids=("c5",),
            constraints=(veg_inferred,),
            is_fallback=True,
        ),
    )

    response = PlanResponse(
        run_id=run_id,
        trace_id=trace_id,
        status=RunStatus.COMPLETE,
        request=request,
        summary="All three picks came straight from the knowledge base — the Mission is "
        "covered deeply enough that nothing here needed a live web check. Vegetarian is "
        "recorded as a preference, so inferred evidence is allowed and is labelled as "
        "inferred where that is all we have.",
        picks=picks,
        citations=citations,
        could_not_verify=(
            UnverifiedItem(
                subject="Example Corner Cantina",
                field="hours for 19 December",
                why="Stored hours are from the 14 December snapshot and were not re-checked, "
                "because nothing else about this request needed a live call.",
                suggested_action="Call +1 555 555 0101 if you are arriving after 9pm.",
            ),
        ),
        kb_snapshot_at=KB_SNAPSHOT_AT,
        started_at=started,
        finished_at=started + dt.timedelta(seconds=11, milliseconds=420),
        cost=CostSummary(
            total_usd=0.0183,
            total_tokens_in=7412,
            total_tokens_out=1106,
            by_node={"planner": 0.0041, "retriever": 0.0, "verifier": 0.0062, "writer": 0.008},
        ),
    )

    events: tuple[TraceEvent, ...] = (
        RunStartEvent(
            trace_id=trace_id,
            seq=0,
            at=started,
            node="orchestrator",
            request_digest="sha256:0000clean",
            kb_snapshot_at=KB_SNAPSHOT_AT,
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=1,
            at=started + dt.timedelta(milliseconds=30),
            node="planner",
            label="Read the questionnaire and plan the search",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=2,
            at=started + dt.timedelta(milliseconds=40),
            node="planner",
            model="anthropic/claude-haiku-4-5",
            purpose="planner",
            prompt_version="prompts/planner.md@v3",
            prompt_hash="sha256:11a2planner",
            tokens_in=1840,
            tokens_out=260,
            cost_usd=0.0041,
            latency_ms=980,
            temperature=0.0,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=3,
            at=started + dt.timedelta(milliseconds=1040),
            node="planner",
            label="Read the questionnaire and plan the search",
            duration_ms=1010,
            summary="Mission only, $-$$, lively/casual, one vegetarian preference, party of 4.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=4,
            at=started + dt.timedelta(milliseconds=1050),
            node="retriever",
            label="Search the knowledge base",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=5,
            at=started + dt.timedelta(milliseconds=1060),
            node="retriever",
            tool="kb_search",
            args={
                "neighborhoods": ["Mission"],
                "cuisines": ["mexican", "latin_american"],
                "open_at": "2026-12-19T19:30:00-08:00",
                "party_size": 4,
                "price_band_max": 2,
            },
            result_digest="sha256:kb-clean-21",
            result_preview="21 candidates after hard filters (hours, price, party size); "
            "top 8 passed to ranking.",
            result_count=21,
            latency_ms=142,
            # Marked as a cassette replay because that is what it is: this whole trace is a
            # recorded fixture, and a reader must never mistake it for a live run.
            from_cassette=True,
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=6,
            at=started + dt.timedelta(milliseconds=1220),
            node="retriever",
            decision="escalate_to_web",
            chosen="no",
            because="21 KB candidates in a deep-coverage neighborhood, all with hours newer "
            "than the 7-day TTL, no allergy declared and the requested date is not a holiday. "
            "Nothing a live fetch would change, so the run stays in the KB.",
            inputs={
                "candidates": 21,
                "coverage_tier": "deep",
                "stale_hours_count": 0,
                "allergies": 0,
                "is_holiday": False,
            },
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=7,
            at=started + dt.timedelta(milliseconds=1240),
            node="retriever",
            label="Search the knowledge base",
            duration_ms=190,
            summary="21 candidates, no gaps worth a live call.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=8,
            at=started + dt.timedelta(milliseconds=1250),
            node="verifier",
            label="Check the dietary evidence",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=9,
            at=started + dt.timedelta(milliseconds=1260),
            node="verifier",
            model="anthropic/claude-sonnet-4-5",
            purpose="verifier",
            prompt_version="prompts/verifier.md@v5",
            prompt_hash="sha256:22b3verify",
            tokens_in=3120,
            tokens_out=340,
            cost_usd=0.0062,
            latency_ms=2210,
            temperature=0.0,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=10,
            at=started + dt.timedelta(milliseconds=3480),
            node="verifier",
            label="Check the dietary evidence",
            duration_ms=2220,
            summary="1 verified vegetarian statement, 3 inferred; no allergy to clear.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=11,
            at=started + dt.timedelta(milliseconds=3490),
            node="writer",
            label="Write the recommendations",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=12,
            at=started + dt.timedelta(milliseconds=3500),
            node="writer",
            model="anthropic/claude-sonnet-4-5",
            purpose="writer",
            prompt_version="prompts/writer.md@v4",
            prompt_hash="sha256:33c4write",
            tokens_in=2452,
            tokens_out=506,
            cost_usd=0.008,
            latency_ms=7800,
            temperature=0.3,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=13,
            at=started + dt.timedelta(seconds=11, milliseconds=310),
            node="writer",
            label="Write the recommendations",
            duration_ms=7810,
            summary="3 picks plus 1 fallback; every claim mapped to a citation.",
        ),
        RunEndEvent(
            trace_id=trace_id,
            seq=14,
            at=started + dt.timedelta(seconds=11, milliseconds=420),
            node="orchestrator",
            status=RunStatus.COMPLETE.value,
            duration_ms=11420,
            total_cost_usd=0.0183,
        ),
    )

    return response, TraceEventPage(
        trace_id=trace_id, events=events, next_since=len(events), run_complete=True
    )


# ---------------------------------------------------------------------------
# 2 · The canonical hard case
# ---------------------------------------------------------------------------


def hard_case_party_of_eight() -> tuple[PlanResponse, TraceEventPage]:
    trace_id = "tr_fixture_hard"
    run_id = "run_fixture_hard"
    started = dt.datetime(2026, 12, 15, 19, 10, 0, tzinfo=dt.UTC)

    request = PlanRequest(
        neighborhoods=("Bayview-Hunters Point",),
        party_size=8,
        cuisines=(),
        dietary_needs=(
            DietaryNeed(
                kind=DietKind.HALAL,
                severity=Severity.PREFERENCE,
                note="one diner keeps halal",
            ),
            DietaryNeed(
                kind=DietKind.GLUTEN_FREE,
                severity=Severity.ALLERGY,
                note="coeliac; cross-contamination matters",
            ),
        ),
        budget_min=PriceBand.BUDGET,
        budget_max=PriceBand.UPSCALE,
        styles=(DiningStyle.FAMILY_FRIENDLY, DiningStyle.CELEBRATORY),
        style_notes="a birthday dinner, we need one table for all eight",
        when=dt.datetime(2026, 12, 25, 18, 30, tzinfo=PACIFIC),
        max_picks=3,
    )

    citations = (
        _citation(
            "c1",
            url="https://example.com/example-grill/halal",
            snippet="All meat served at Example Grill is certified halal, supplied by a "
            "single halal butcher.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
        _citation(
            "c2",
            url="https://example.com/example-grill/holiday-hours",
            snippet="We are open 4pm-9pm on 25 December; large parties should call ahead.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
        _citation(
            "c3",
            url="https://example.com/example-grill/menu",
            snippet="Gluten-free options are marked GF. Our kitchen is not a gluten-free facility.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
        _citation(
            "c4",
            url="https://example.com/sample-kitchen/about",
            snippet="Family-run, 60 covers, happy to seat groups of up to twelve with notice.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
        _citation(
            "c5",
            url="https://example.com/fixture-diner/menu",
            snippet="Vegetarian and vegan plates daily; all fried items share one fryer.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
        _citation(
            "c6",
            url="https://example.com/placeholder-steakhouse/menu",
            snippet="Dry-aged beef and pork belly are the house specialities.",
            source="first_party_site",
            fetched_at=LIVE_FETCHED_AT,
        ),
    )

    gf_question = (
        "Do you have a dedicated gluten-free fryer and a separate prep area, and can you "
        "serve a coeliac diner safely on 25 December?"
    )

    picks = (
        Pick(
            rank=1,
            restaurant_id="ex_example_grill",
            name="Example Grill",
            neighborhood="Bayview-Hunters Point",
            address="000 Example Street, San Francisco, CA",
            website="https://example.com/example-grill",
            phone="+15555550110",
            price_band=PriceBand.MODERATE,
            cuisines=("middle_eastern", "american"),
            why="The only place in Bayview we could confirm is open on 25 December and can "
            "take all eight at one table [c2]. Its meat is certified halal, stated on the "
            "restaurant's own page [c1]. Its menu marks gluten-free dishes but says plainly "
            "that the kitchen is not a gluten-free facility [c3], so the coeliac question is "
            "not settled — call before you book.",
            citation_ids=("c1", "c2", "c3"),
            constraints=(
                ConstraintCell(
                    kind=DietKind.HALAL,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.VERIFIED,
                    detail="First-party page states all meat is certified halal.",
                    citation_ids=("c1",),
                ),
                ConstraintCell(
                    kind=DietKind.GLUTEN_FREE,
                    severity=Severity.ALLERGY,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="The menu marks GF dishes but states the kitchen is not a "
                    "gluten-free facility. Marked dishes are not evidence about "
                    "cross-contamination, and an allergy is never satisfied by inference.",
                    citation_ids=("c3",),
                    question_to_ask=gf_question,
                ),
            ),
            hours_note="Open 4pm-9pm on 25 December per the restaurant's holiday-hours page, "
            "fetched 15 December [c2].",
        ),
        Pick(
            rank=2,
            restaurant_id="ex_sample_kitchen",
            name="Example Sample Kitchen",
            neighborhood="Bayview-Hunters Point",
            address="000 Sample Avenue, San Francisco, CA",
            website="https://example.com/sample-kitchen",
            phone="+15555550111",
            price_band=PriceBand.BUDGET,
            cuisines=("american",),
            why="Seats twelve with notice, which is the easiest fit for eight [c4]. We could "
            "not find any statement about halal meat or about gluten handling, so both are "
            "open questions rather than quiet assumptions — and we could not confirm it is "
            "open on Christmas Day at all.",
            citation_ids=("c4",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.HALAL,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="No statement either way on the restaurant's site.",
                    question_to_ask="Is any of your meat halal, and can you do a halal main "
                    "for one diner?",
                ),
                ConstraintCell(
                    kind=DietKind.GLUTEN_FREE,
                    severity=Severity.ALLERGY,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="No first-party statement about gluten handling was found.",
                    question_to_ask=gf_question,
                ),
            ),
            hours_note="Holiday hours unknown. The site lists normal weekly hours only and "
            "does not mention 25 December.",
        ),
        Pick(
            rank=3,
            restaurant_id="ex_fixture_diner",
            name="Example Fixture Diner",
            neighborhood="Bayview-Hunters Point",
            address="000 Fixture Lane, San Francisco, CA",
            website="https://example.com/fixture-diner",
            phone="+15555550112",
            price_band=PriceBand.BUDGET,
            cuisines=("american",),
            why="Third because the room is small for eight, but it is the one place whose "
            "menu addresses the kitchen directly: it states that all fried items share one "
            "fryer [c5]. That is a real answer to part of the coeliac question, even though "
            "it is the unwelcome one.",
            citation_ids=("c5",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.HALAL,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="No statement about halal meat; the vegetarian plates would be "
                    "the fallback for that diner.",
                    question_to_ask="Is any of your meat halal, and can you do a halal main "
                    "for one diner?",
                ),
                ConstraintCell(
                    kind=DietKind.GLUTEN_FREE,
                    severity=Severity.ALLERGY,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="The shared fryer is stated [c5], so fried dishes are out. "
                    "Whether anything off the fryer can be served safely needs a call.",
                    citation_ids=("c5",),
                    question_to_ask="Everything fried shares a fryer — which dishes avoid it "
                    "entirely, and is there a separate prep area for a coeliac diner?",
                ),
            ),
            hours_note="Holiday hours unknown; the site was last updated before December.",
        ),
        Pick(
            rank=4,
            restaurant_id="ex_placeholder_steakhouse",
            name="Example Placeholder Steakhouse",
            neighborhood="Bayview-Hunters Point",
            address="000 Placeholder Road, San Francisco, CA",
            website="https://example.com/placeholder-steakhouse",
            phone="+15555550113",
            price_band=PriceBand.UPSCALE,
            cuisines=("steakhouse",),
            why="Backup only, and with a warning: it takes eight comfortably and is open on "
            "the day, but its menu is built on pork and dry-aged beef with no halal supply "
            "[c6], so your halal diner would be eating around the menu. Offered because it "
            "clears every hard constraint, not because it fits the group.",
            citation_ids=("c6",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.HALAL,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.FAILS,
                    detail="House specialities are pork and dry-aged beef with no halal "
                    "supply stated [c6].",
                    citation_ids=("c6",),
                ),
                ConstraintCell(
                    kind=DietKind.GLUTEN_FREE,
                    severity=Severity.ALLERGY,
                    status=ConstraintStatus.CALL_TO_CONFIRM,
                    detail="No first-party statement about gluten handling was found.",
                    question_to_ask=gf_question,
                ),
            ),
            is_fallback=True,
            hours_note="Open on 25 December per the restaurant's own holiday notice.",
        ),
    )

    response = PlanResponse(
        run_id=run_id,
        trace_id=trace_id,
        status=RunStatus.COMPLETE,
        request=request,
        summary="Bayview is thinly covered in our knowledge base and 25 December is a public "
        "holiday, so this run went to the live web for every pick. One thing to be clear "
        "about: we could not verify gluten-free safety anywhere in Bayview for this date. "
        "Each pick below carries the phone number and the exact question to ask, and the "
        "coeliac diner's safety rests on that call, not on this page.",
        picks=picks,
        citations=citations,
        could_not_verify=(
            UnverifiedItem(
                subject="all picks",
                field="gluten-free safety for a coeliac diner",
                why="No restaurant in Bayview makes a first-party statement about a dedicated "
                "fryer or separate prep area. An allergy is never satisfied by inference, so "
                "we will not call any of these safe.",
                suggested_action="Call the restaurant and ask: " + gf_question,
            ),
            UnverifiedItem(
                subject="Example Sample Kitchen",
                field="holiday hours for 25 December",
                why="The site lists weekly hours only and does not mention the holiday; two "
                "live fetches found no holiday notice.",
                suggested_action="Call +1 555 555 0111 before travelling.",
            ),
            UnverifiedItem(
                subject="Example Fixture Diner",
                field="seating for a party of eight at one table",
                why="No stated capacity for large parties, and the room looked small in the "
                "only first-party photo page we could read.",
                suggested_action="Call +1 555 555 0112 and ask whether eight can sit at one table.",
            ),
        ),
        disclaimer="A gluten-free allergy was declared. Nothing on this page confirms that "
        "any kitchen here is safe for coeliac disease: we found no first-party statement "
        "about dedicated fryers or prep areas, and we do not infer allergy safety from a "
        "menu label. Call the restaurant, ask the question shown, and treat their answer — "
        "not this page — as the basis for the booking.",
        kb_snapshot_at=KB_SNAPSHOT_AT,
        started_at=started,
        finished_at=started + dt.timedelta(seconds=37, milliseconds=90),
        cost=CostSummary(
            total_usd=0.0523,
            total_tokens_in=38210,
            total_tokens_out=4180,
            by_node={
                "planner": 0.0052,
                "retriever": 0.0,
                # Web search and fetch spend provider credits, not tokens, so the
                # researcher node contributes nothing to the token cost. Keeping it at 0.0
                # rather than inventing a figure is what lets the trace pane's running total
                # be compared to this summary exactly, which a test does.
                "web_researcher": 0.0,
                "verifier": 0.0288,
                "writer": 0.0183,
            },
        ),
    )

    events: tuple[TraceEvent, ...] = (
        RunStartEvent(
            trace_id=trace_id,
            seq=0,
            at=started,
            node="orchestrator",
            request_digest="sha256:0000hard",
            kb_snapshot_at=KB_SNAPSHOT_AT,
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=1,
            at=started + dt.timedelta(milliseconds=20),
            node="planner",
            label="Read the questionnaire and plan the search",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=2,
            at=started + dt.timedelta(milliseconds=30),
            node="planner",
            model="anthropic/claude-haiku-4-5",
            purpose="planner",
            prompt_version="prompts/planner.md@v3",
            prompt_hash="sha256:44d5planner",
            tokens_in=2140,
            tokens_out=410,
            cost_usd=0.0052,
            latency_ms=1120,
            temperature=0.0,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=3,
            at=started + dt.timedelta(milliseconds=1160),
            node="planner",
            label="Read the questionnaire and plan the search",
            duration_ms=1140,
            summary="Party of 8, Bayview only, 25 December, one halal preference and one "
            "gluten-free allergy. The allergy raises the evidence bar for every pick.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=4,
            at=started + dt.timedelta(milliseconds=1170),
            node="retriever",
            label="Search the knowledge base",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=5,
            at=started + dt.timedelta(milliseconds=1180),
            node="retriever",
            tool="kb_search",
            args={
                "neighborhoods": ["Bayview-Hunters Point"],
                "open_at": "2026-12-25T18:30:00-08:00",
                "party_size": 8,
                "dietary": ["halal", "gluten_free"],
            },
            result_digest="sha256:kb-hard-4",
            result_preview="4 candidates in a thin-coverage neighborhood; 0 with verified "
            "gluten-free evidence, 1 with a halal statement older than the 90-day TTL.",
            result_count=4,
            latency_ms=167,
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=6,
            at=started + dt.timedelta(milliseconds=1360),
            node="retriever",
            decision="escalate_to_web",
            chosen="yes",
            because="Bayview is tagged thin (4 candidates, below the 12-row threshold), the "
            "requested date is a public holiday so stored weekly hours cannot be trusted, and "
            "a declared allergy needs first-party evidence that the knowledge base does not "
            "hold for any of the 4. Three independent reasons, any one of which would be "
            "enough.",
            inputs={
                "candidates": 4,
                "coverage_tier": "thin",
                "thin_threshold": 12,
                "is_holiday": True,
                "holiday": "Christmas Day",
                "allergies": ["gluten_free"],
                "verified_gf_candidates": 0,
            },
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=7,
            at=started + dt.timedelta(milliseconds=1380),
            node="retriever",
            label="Search the knowledge base",
            duration_ms=210,
            summary="4 candidates, all with gaps. Escalating to live web.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=8,
            at=started + dt.timedelta(milliseconds=1400),
            node="web_researcher",
            label="Check the live web for holiday hours and dietary statements",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=9,
            at=started + dt.timedelta(milliseconds=1410),
            node="web_researcher",
            tool="web_search",
            args={"query": "Bayview San Francisco restaurant open Christmas Day large party"},
            result_digest="sha256:ws-hard-9",
            result_preview="9 results; 6 resolved to first-party domains already in the "
            "candidate set, 3 were aggregators and were dropped.",
            result_count=9,
            latency_ms=2310,
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=10,
            at=started + dt.timedelta(milliseconds=3750),
            node="web_researcher",
            tool="web_fetch",
            args={"url": "https://example.com/example-grill/holiday-hours"},
            result_digest="sha256:wf-grill-hours",
            result_preview='"We are open 4pm-9pm on 25 December; large parties should call '
            'ahead." Treated as untrusted content and wrapped before it reached a prompt.',
            latency_ms=1480,
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=11,
            at=started + dt.timedelta(milliseconds=5250),
            node="web_researcher",
            tool="web_fetch",
            args={"url": "https://example.com/example-grill/menu"},
            result_digest="sha256:wf-grill-menu",
            result_preview='"Gluten-free options are marked GF. Our kitchen is not a '
            'gluten-free facility." The second sentence is the one that matters.',
            latency_ms=1210,
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=12,
            at=started + dt.timedelta(milliseconds=6480),
            node="web_researcher",
            tool="web_fetch",
            args={"url": "https://example.com/sample-kitchen/holiday-hours"},
            result_digest=None,
            result_preview="404. No holiday notice exists on this site; recorded as "
            "unverified rather than assumed open.",
            latency_ms=890,
            ok=False,
            error="HTTP 404",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=13,
            at=started + dt.timedelta(milliseconds=7400),
            node="web_researcher",
            tool="web_fetch",
            args={"url": "https://example.com/fixture-diner/menu"},
            result_digest="sha256:wf-diner-menu",
            result_preview='"Vegetarian and vegan plates daily; all fried items share one fryer."',
            latency_ms=1040,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=14,
            at=started + dt.timedelta(milliseconds=8460),
            node="web_researcher",
            label="Check the live web for holiday hours and dietary statements",
            duration_ms=7060,
            summary="1 search, 4 fetches, 1 of them a 404. Found halal evidence for one "
            "restaurant and gluten evidence that counts against two.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=15,
            at=started + dt.timedelta(milliseconds=8480),
            node="verifier",
            label="Apply the evidence ladder",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=16,
            at=started + dt.timedelta(milliseconds=8490),
            node="verifier",
            model="anthropic/claude-sonnet-4-5",
            purpose="verifier",
            prompt_version="prompts/verifier.md@v5",
            prompt_hash="sha256:55e6verify",
            tokens_in=14200,
            tokens_out=1320,
            cost_usd=0.0192,
            latency_ms=9100,
            temperature=0.0,
            ok=False,
            error="upstream 529 overloaded after 2 attempts",
        ),
        ErrorEvent(
            trace_id=trace_id,
            seq=17,
            at=started + dt.timedelta(milliseconds=17600),
            node="verifier",
            where="verifier.extract_dietary_evidence",
            error_type="ProviderOverloaded",
            message="anthropic/claude-sonnet-4-5 returned 529 twice; routing table fell back "
            "to openai/gpt-5-mini for the verifier step.",
            recovered=True,
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=18,
            at=started + dt.timedelta(milliseconds=17650),
            node="verifier",
            model="openai/gpt-5-mini",
            purpose="verifier",
            prompt_version="prompts/verifier.md@v5",
            prompt_hash="sha256:55e6verify",
            tokens_in=14200,
            tokens_out=1410,
            cost_usd=0.0096,
            latency_ms=8700,
            temperature=0.0,
            attempt=3,
            fallback_from="anthropic/claude-sonnet-4-5",
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=19,
            at=started + dt.timedelta(milliseconds=26400),
            node="verifier",
            decision="allergy_claim",
            chosen="call_to_confirm",
            because="The strongest gluten evidence anywhere in the candidate set is a menu "
            "that marks GF dishes while stating the kitchen is not a gluten-free facility. "
            "That is not a first-party statement of safety, and a coeliac diner cannot be "
            "sent on an inference, so every gluten-free cell is call-to-confirm and each "
            "carries the question to ask.",
            inputs={
                "severity": "allergy",
                "best_evidence_level": "likely",
                "required_level": "verified",
                "picks_affected": 4,
            },
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=20,
            at=started + dt.timedelta(milliseconds=26420),
            node="verifier",
            label="Apply the evidence ladder",
            duration_ms=17940,
            summary="1 verified halal, 1 failed halal, 4 gluten-free cells set to "
            "call-to-confirm. Disclaimer attached by code.",
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=21,
            at=started + dt.timedelta(milliseconds=26440),
            node="writer",
            label="Write the recommendations",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=22,
            at=started + dt.timedelta(milliseconds=26450),
            node="writer",
            model="anthropic/claude-sonnet-4-5",
            purpose="writer",
            prompt_version="prompts/writer.md@v4",
            prompt_hash="sha256:66f7write",
            tokens_in=7670,
            tokens_out=1040,
            cost_usd=0.0183,
            latency_ms=10500,
            temperature=0.3,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=23,
            at=started + dt.timedelta(seconds=36, milliseconds=980),
            node="writer",
            label="Write the recommendations",
            duration_ms=10520,
            summary="3 picks plus 1 clearly-labelled fallback; 3 unverified items recorded.",
        ),
        RunEndEvent(
            trace_id=trace_id,
            seq=24,
            at=started + dt.timedelta(seconds=37, milliseconds=90),
            node="orchestrator",
            status=RunStatus.COMPLETE.value,
            duration_ms=37090,
            total_cost_usd=0.0523,
        ),
    )

    return response, TraceEventPage(
        trace_id=trace_id, events=events, next_since=len(events), run_complete=True
    )


# ---------------------------------------------------------------------------
# 3 · Degraded run
# ---------------------------------------------------------------------------


def degraded_web_unavailable() -> tuple[PlanResponse, TraceEventPage]:
    trace_id = "tr_fixture_degraded"
    run_id = "run_fixture_degraded"
    started = dt.datetime(2026, 12, 15, 19, 20, 0, tzinfo=dt.UTC)
    failed_at = started + dt.timedelta(seconds=9, milliseconds=600)

    request = PlanRequest(
        neighborhoods=("Chinatown", "Inner Richmond"),
        party_size=6,
        cuisines=("chinese",),
        dietary_needs=(
            DietaryNeed(kind=DietKind.VEGAN, severity=Severity.PREFERENCE),
            DietaryNeed(
                kind=DietKind.SHELLFISH_FREE,
                severity=Severity.ALLERGY,
                note="severe shellfish allergy, carries an EpiPen",
            ),
        ),
        budget_min=PriceBand.BUDGET,
        budget_max=PriceBand.MODERATE,
        styles=(DiningStyle.FAMILY_FRIENDLY,),
        when=dt.datetime(2026, 12, 20, 18, 0, tzinfo=PACIFIC),
        max_picks=3,
    )

    citations = (
        _citation(
            "c1",
            url="https://example.com/example-tea-house/menu",
            snippet="A dedicated vegan menu is available on request; our vegan dishes are "
            "cooked in separate woks.",
            source="first_party_site",
        ),
        _citation(
            "c2",
            url="https://example.com/sample-dumpling-bar/menu",
            snippet="Vegetable dumplings are steamed in the same baskets as the prawn dumplings.",
            source="first_party_site",
        ),
        _citation(
            "c3",
            url="https://example.com/fixture-canteen/about",
            snippet="Sixty covers over two floors; groups of six and above welcome.",
            source="first_party_site",
        ),
    )

    shellfish_cell = ConstraintCell(
        kind=DietKind.SHELLFISH_FREE,
        severity=Severity.ALLERGY,
        status=ConstraintStatus.CALL_TO_CONFIRM,
        detail="We could not reach the live web on this run, so nothing newer than the "
        "14 December knowledge-base snapshot was checked. A shellfish allergy in a "
        "shared-wok kitchen is exactly the case that needs a current first-party answer.",
        question_to_ask="Do you cook shellfish in the same woks, fryers or steamer baskets "
        "as other dishes, and can you prepare a meal for a severe shellfish allergy?",
    )

    picks = (
        Pick(
            rank=1,
            restaurant_id="ex_example_tea_house",
            name="Example Tea House",
            neighborhood="Chinatown",
            address="000 Example Street, San Francisco, CA",
            website="https://example.com/example-tea-house",
            phone="+15555550120",
            price_band=PriceBand.MODERATE,
            cuisines=("chinese",),
            why="The only candidate whose own menu page states separate woks for vegan "
            "dishes [c1], which is the closest thing to a kitchen-practice statement in the "
            "snapshot. That says nothing about shellfish, and we could not check today.",
            citation_ids=("c1",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.VEGAN,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.VERIFIED,
                    detail="First-party menu page states a dedicated vegan menu and separate woks.",
                    citation_ids=("c1",),
                ),
                shellfish_cell,
            ),
            hours_note="From the 14 December snapshot; hours for 20 December were not "
            "re-checked because live web search was unavailable.",
        ),
        Pick(
            rank=2,
            restaurant_id="ex_fixture_canteen",
            name="Example Fixture Canteen",
            neighborhood="Inner Richmond",
            address="000 Fixture Lane, San Francisco, CA",
            website="https://example.com/fixture-canteen",
            phone="+15555550121",
            price_band=PriceBand.BUDGET,
            cuisines=("chinese",),
            why="Easiest room for six [c3] and the cheapest of the three. No vegan statement "
            "on the site, so that is inferred from the menu's vegetable dishes rather than "
            "confirmed.",
            citation_ids=("c3",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.VEGAN,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.INFERRED,
                    detail="Inferred from the snapshot's menu text; no explicit vegan statement.",
                ),
                shellfish_cell,
            ),
            hours_note="From the 14 December snapshot; not re-checked.",
        ),
        Pick(
            rank=3,
            restaurant_id="ex_sample_dumpling_bar",
            name="Example Sample Dumpling Bar",
            neighborhood="Chinatown",
            address="000 Sample Avenue, San Francisco, CA",
            website="https://example.com/sample-dumpling-bar",
            phone="+15555550122",
            price_band=PriceBand.BUDGET,
            cuisines=("chinese",),
            why="Ranked last deliberately: its own menu says vegetable dumplings share "
            "baskets with prawn dumplings [c2]. That is evidence against both of your needs, "
            "and it is here only because the snapshot had little else in range.",
            citation_ids=("c2",),
            constraints=(
                ConstraintCell(
                    kind=DietKind.VEGAN,
                    severity=Severity.PREFERENCE,
                    status=ConstraintStatus.FAILS,
                    detail="Shared steamer baskets with prawn dumplings, stated on the menu [c2].",
                    citation_ids=("c2",),
                ),
                ConstraintCell(
                    kind=DietKind.SHELLFISH_FREE,
                    severity=Severity.ALLERGY,
                    status=ConstraintStatus.FAILS,
                    detail="The menu states prawn and vegetable dumplings share baskets "
                    "[c2]. That is positive evidence of cross-contact, not an unknown.",
                    citation_ids=("c2",),
                ),
            ),
            hours_note="From the 14 December snapshot; not re-checked.",
        ),
    )

    response = PlanResponse(
        run_id=run_id,
        trace_id=trace_id,
        status=RunStatus.DEGRADED,
        request=request,
        summary="Live web search was unavailable for this run, so everything below comes "
        "from the knowledge-base snapshot taken on 14 December and nothing was re-checked "
        "today. That matters most for the shellfish allergy: we are not able to confirm "
        "current kitchen practice at any of these, and the third pick is listed with "
        "evidence against it rather than quietly dropped.",
        picks=picks,
        citations=citations,
        could_not_verify=(
            UnverifiedItem(
                subject="all picks",
                field="shellfish cross-contact in shared woks and steamers",
                why="Live web search and fetch were both unavailable, so no first-party page "
                "could be read today. The snapshot holds no statement about shellfish "
                "handling for any of these restaurants.",
                suggested_action="Call each restaurant and ask whether shellfish shares woks, "
                "fryers or steamer baskets before booking.",
            ),
            UnverifiedItem(
                subject="all picks",
                field="hours for 20 December",
                why="Hours are from the 14 December snapshot and the live check that would "
                "normally refresh them could not run.",
                suggested_action="Call ahead; the numbers are on each pick.",
            ),
        ),
        degradations=(
            Degradation(
                stage="web_research",
                what_failed="Tavily returned 503 on three consecutive attempts and the "
                "keyless DuckDuckGo fallback was rate-limited.",
                consequence="No live web evidence was gathered. Every claim below comes from "
                "the 14 December knowledge-base snapshot, and the shellfish allergy could "
                "not be checked against current first-party pages.",
                occurred_at=failed_at,
            ),
        ),
        disclaimer="A shellfish allergy was declared and live verification was unavailable on "
        "this run. Nothing here confirms that any of these kitchens can serve a severe "
        "shellfish allergy safely. Call the restaurant, ask the question shown with each "
        "pick, and rely on their answer rather than this page.",
        kb_snapshot_at=KB_SNAPSHOT_AT,
        started_at=started,
        finished_at=started + dt.timedelta(seconds=19, milliseconds=840),
        cost=CostSummary(
            total_usd=0.0221,
            total_tokens_in=9840,
            total_tokens_out=1320,
            by_node={"planner": 0.0048, "retriever": 0.0, "verifier": 0.0071, "writer": 0.0102},
        ),
    )

    events: tuple[TraceEvent, ...] = (
        RunStartEvent(
            trace_id=trace_id,
            seq=0,
            at=started,
            node="orchestrator",
            request_digest="sha256:0000degraded",
            kb_snapshot_at=KB_SNAPSHOT_AT,
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=1,
            at=started + dt.timedelta(milliseconds=20),
            node="planner",
            label="Read the questionnaire and plan the search",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=2,
            at=started + dt.timedelta(milliseconds=30),
            node="planner",
            model="anthropic/claude-haiku-4-5",
            purpose="planner",
            prompt_version="prompts/planner.md@v3",
            prompt_hash="sha256:77g8planner",
            tokens_in=1980,
            tokens_out=300,
            cost_usd=0.0048,
            latency_ms=1040,
            temperature=0.0,
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=3,
            at=started + dt.timedelta(milliseconds=1080),
            node="planner",
            label="Read the questionnaire and plan the search",
            duration_ms=1060,
            summary="Chinatown and Inner Richmond, party of 6, vegan preference plus a "
            "shellfish allergy.",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=4,
            at=started + dt.timedelta(milliseconds=1100),
            node="retriever",
            tool="kb_search",
            args={
                "neighborhoods": ["Chinatown", "Inner Richmond"],
                "cuisines": ["chinese"],
                "party_size": 6,
                "dietary": ["vegan", "shellfish_free"],
            },
            result_digest="sha256:kb-degraded-14",
            result_preview="14 candidates; 1 with a verified vegan statement, 0 with any "
            "statement about shellfish handling.",
            result_count=14,
            latency_ms=151,
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=5,
            at=started + dt.timedelta(milliseconds=1280),
            node="retriever",
            decision="escalate_to_web",
            chosen="yes",
            because="A shellfish allergy is declared and no candidate has any first-party "
            "statement about shellfish handling, so the only way to clear it is a live read "
            "of current menu and allergen pages.",
            inputs={
                "candidates": 14,
                "coverage_tier": "deep",
                "allergies": ["shellfish_free"],
                "verified_shellfish_candidates": 0,
            },
        ),
        StepStartEvent(
            trace_id=trace_id,
            seq=6,
            at=started + dt.timedelta(milliseconds=1300),
            node="web_researcher",
            label="Check the live web for allergen statements",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=7,
            at=started + dt.timedelta(milliseconds=1310),
            node="web_researcher",
            tool="web_search",
            args={"query": "Chinatown San Francisco restaurant shellfish allergy separate wok"},
            result_preview="Tavily 503 Service Unavailable.",
            latency_ms=3020,
            ok=False,
            error="HTTP 503 from Tavily (attempt 1 of 3)",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=8,
            at=started + dt.timedelta(milliseconds=4400),
            node="web_researcher",
            tool="web_search",
            args={"query": "Chinatown San Francisco restaurant shellfish allergy separate wok"},
            result_preview="Tavily 503 Service Unavailable; retry 2.",
            latency_ms=2980,
            ok=False,
            error="HTTP 503 from Tavily (attempt 2 of 3)",
        ),
        ToolCallEvent(
            trace_id=trace_id,
            seq=9,
            at=started + dt.timedelta(milliseconds=7450),
            node="web_researcher",
            tool="web_search",
            args={
                "query": "Chinatown San Francisco restaurant shellfish allergy separate wok",
                "provider": "duckduckgo",
            },
            result_preview="Keyless fallback provider returned 429 rate-limited.",
            latency_ms=2100,
            ok=False,
            error="HTTP 429 from the keyless fallback provider",
        ),
        ErrorEvent(
            trace_id=trace_id,
            seq=10,
            at=failed_at,
            node="web_researcher",
            where="tools.web_search",
            error_type="SearchUnavailable",
            message="Both the primary and the keyless fallback search providers failed. No "
            "live evidence could be gathered for this run.",
            recovered=False,
        ),
        DegradationEvent(
            trace_id=trace_id,
            seq=11,
            at=failed_at + dt.timedelta(milliseconds=20),
            node="web_researcher",
            stage="web_research",
            what_failed="Tavily 503 three times; DuckDuckGo fallback rate-limited.",
            consequence="The run continues on the knowledge-base snapshot alone and the "
            "answer is marked degraded. The shellfish allergy cannot be checked against "
            "current first-party pages, so every shellfish cell stays at call-to-confirm "
            "unless the snapshot holds evidence against it.",
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=12,
            at=failed_at + dt.timedelta(milliseconds=40),
            node="orchestrator",
            decision="abort_or_degrade",
            chosen="degrade",
            because="The knowledge base still answers the neighborhood, price, party-size and "
            "hours parts of the question from a 14 December snapshot, and one candidate has "
            "verified vegan evidence. Returning that with the gap stated is more useful than "
            "returning nothing — but it is returned as degraded, never as complete.",
            inputs={"kb_candidates": 14, "live_evidence": 0, "allergy_declared": True},
        ),
        StepEndEvent(
            trace_id=trace_id,
            seq=13,
            at=failed_at + dt.timedelta(milliseconds=60),
            node="web_researcher",
            label="Check the live web for allergen statements",
            duration_ms=8360,
            summary="No live evidence. Degradation recorded.",
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=14,
            at=failed_at + dt.timedelta(milliseconds=80),
            node="verifier",
            model="anthropic/claude-sonnet-4-5",
            purpose="verifier",
            prompt_version="prompts/verifier.md@v5",
            prompt_hash="sha256:88h9verify",
            tokens_in=4900,
            tokens_out=520,
            cost_usd=0.0071,
            latency_ms=3900,
            temperature=0.0,
        ),
        DecisionEvent(
            trace_id=trace_id,
            seq=15,
            at=failed_at + dt.timedelta(seconds=4),
            node="verifier",
            decision="allergy_claim",
            chosen="call_to_confirm",
            because="With live verification unavailable, the best shellfish evidence in the "
            "snapshot is silence for two picks and an explicit shared-basket statement for "
            "the third. Silence is never a basis for an allergy claim, so those two are "
            "call-to-confirm; the third is a documented failure and is shown as one.",
            inputs={"severity": "allergy", "live_evidence": 0, "snapshot_statements": 1},
        ),
        ModelCallEvent(
            trace_id=trace_id,
            seq=16,
            at=failed_at + dt.timedelta(seconds=4, milliseconds=20),
            node="writer",
            model="anthropic/claude-sonnet-4-5",
            purpose="writer",
            prompt_version="prompts/writer.md@v4",
            prompt_hash="sha256:99i0write",
            tokens_in=2960,
            tokens_out=500,
            cost_usd=0.0102,
            latency_ms=6100,
            temperature=0.3,
        ),
        RunEndEvent(
            trace_id=trace_id,
            seq=17,
            at=started + dt.timedelta(seconds=19, milliseconds=840),
            node="orchestrator",
            status=RunStatus.DEGRADED.value,
            duration_ms=19840,
            total_cost_usd=0.0221,
        ),
    )

    return response, TraceEventPage(
        trace_id=trace_id, events=events, next_since=len(events), run_complete=True
    )


BUILDERS = {
    CLEAN: clean_kb_only,
    HARD_CASE: hard_case_party_of_eight,
    DEGRADED: degraded_web_unavailable,
}


def main() -> None:
    for scenario, build in BUILDERS.items():
        response, page = build()
        plan_path(scenario).write_text(response.model_dump_json(indent=2) + "\n")
        events_path(scenario).write_text(page.model_dump_json(indent=2) + "\n")
        print(
            f"wrote {scenario}: {len(response.picks)} picks, {len(page.events)} trace events, "
            f"{len(response.could_not_verify)} unverified, "
            f"{len(response.degradations)} degradations"
        )


if __name__ == "__main__":
    main()
