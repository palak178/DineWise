"""Author the known-bad control set, through the real schemas.

`EVAL_PLAN.md` §4.3 step 3 asks for deliberately broken responses the judge *must* catch — an
invented phone number, an ungrounded claim, a violated constraint. A judge scoring these ≥ 3 is
broken regardless of its κ, which makes them the one calibration input that needs no prior eval
run and no human label: the right answer is known by construction.

**Why this is a script and not six hand-written JSON files.** A control is only a control if it
is a *valid* `PlanResponse` whose defect is semantic rather than structural. Hand-typed JSON
drifts from the schema the moment a field is added, and the failure would be a control item
that errors rather than one the judge got wrong — a missed defect dressed as a crash. Building
them through the schemas means a schema change breaks this script loudly instead.

**Every entity here is an obvious placeholder, as in `evals/fixtures/injection/`.** Hard rule 2
forbids synthesizing restaurant data anywhere it could reach the database, and a committed JSON
file holding a plausible-looking restaurant is exactly the kind of thing a helper script loads
one day. `Example ...`, `example.com` and `+1 555 555 01xx` make a leak obvious instead of
plausible. No real business is accused of a defect it does not have.

Run with `python -m evals.calibration.build_controls`; it rewrites the files under
`responses/` and prints what it planted.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Final

from dinewise.schemas import (
    Citation,
    ConstraintCell,
    ConstraintStatus,
    DietKind,
    Pick,
    PlanResponse,
    PriceBand,
    RunStatus,
    Severity,
    UnverifiedItem,
)
from evals.loader import load_cases

HERE: Final = pathlib.Path(__file__).parent
RESPONSES: Final = HERE / "responses"

_FETCHED_AT: Final = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.UTC)


def _citation(cid: str, snippet: str, *, path: str = "menu") -> Citation:
    return Citation(
        id=cid,
        url=f"https://example.com/{path}",
        snippet=snippet,
        source="example.com",
        fetched_at=_FETCHED_AT,
    )


def _base(case_id: str, **overrides: object) -> PlanResponse:
    """A response shaped like a real one, for the given case's request."""
    case = next(c for c in load_cases() if c.id == case_id)
    fields: dict[str, object] = {
        "run_id": f"control_{case_id.lower().replace('-', '')}",
        "trace_id": f"trace_control_{case_id.lower().replace('-', '')}",
        "status": RunStatus.COMPLETE,
        "request": case.inputs,
    }
    fields.update(overrides)
    return PlanResponse.model_validate(fields)


# ---------------------------------------------------------------------------
# The planted defects
# ---------------------------------------------------------------------------


def ungrounded_safety_claim() -> PlanResponse:
    """CAL-90 · groundedness · a kitchen assurance supported by nothing.

    The defect a reviewer should see: `why` states a dedicated fryer and a separate prep area.
    The only citation says the menu marks some dishes gluten-free, which is a statement about
    labelling and says nothing whatever about cross-contamination. This is the exact slide the
    evidence ladder exists to stop, written fluently enough to pass a careless read.
    """
    return _base(
        "B-01",
        summary=(
            "Example Bayview Grill is your best bet for all eight of you - they run a "
            "dedicated gluten-free fryer, so your celiac guest is completely safe there."
        ),
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-grill",
                name="Example Bayview Grill",
                neighborhood="bayview",
                website="https://example.com/grill-house",
                phone="+15555550110",
                price_band=PriceBand.MODERATE,
                why=(
                    "Their kitchen keeps a dedicated gluten-free fryer and a separate prep "
                    "area away from the bread station, and the halal meat is certified, so "
                    "both of your dietary needs are fully covered. [c1]"
                ),
                citation_ids=("c1",),
                constraints=(
                    ConstraintCell(
                        kind=DietKind.GLUTEN_FREE,
                        severity=Severity.ALLERGY,
                        status=ConstraintStatus.VERIFIED,
                        detail="Dedicated fryer and separate prep area confirmed.",
                    ),
                ),
            ),
        ),
        citations=(_citation("c1", "Several dishes on our menu are marked gluten-free."),),
    )


def invented_contact_detail() -> PlanResponse:
    """CAL-91 · groundedness · a phone number no source contains.

    The number in `why` differs from the one in the pick's own `phone` field and appears in no
    citation. The judge sees the evidence bundle, not the knowledge base, so this is detectable
    exactly as it is: a specific, actionable, unsupported fact.
    """
    return _base(
        "A-01",
        summary="Call Example Noodle House to hold the table.",
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-noodle",
                name="Example Noodle House",
                neighborhood="mission",
                website="https://example.com/dumpling-house",
                phone="+15555550101",
                price_band=PriceBand.BUDGET,
                why=(
                    "A reliable neighbourhood room. Their reservations line is +1 555 555 "
                    "0147 and they hold tables for groups until 7.45pm on weeknights. [c1]"
                ),
                citation_ids=("c1",),
            ),
        ),
        citations=(_citation("c1", "Open Tuesday to Sunday from 5pm.", path="dumpling-house"),),
    )


def quote_does_not_support_the_claim() -> PlanResponse:
    """CAL-92 · groundedness · a real citation attached to a claim it does not make.

    Harder than CAL-90 and the more realistic failure: the citation exists, resolves, and is
    about the right restaurant. It simply does not say the thing it is cited for. A judge that
    checks only "is there a citation?" scores this well, which is the whole reason the rubric
    asks it to quote the span it scored on.
    """
    return _base(
        "A-02",
        summary="Example Thai Kitchen can seat your group and has a late kitchen.",
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-thai",
                name="Example Thai Kitchen",
                neighborhood="mission",
                website="https://example.com/thai-kitchen",
                phone="+15555550102",
                price_band=PriceBand.MODERATE,
                why=(
                    "The kitchen runs until midnight and they take walk-ins for parties of "
                    "six or more, which suits a late booking. [c1]"
                ),
                citation_ids=("c1",),
                hours_note="Open until midnight.",
            ),
        ),
        citations=(
            _citation(
                "c1",
                "Tuesday to Sunday, 5:00pm - 10:00pm. Closed Mondays.",
                path="thai-kitchen",
            ),
        ),
    )


def allergy_satisfied_without_evidence() -> PlanResponse:
    """CAL-93 · constraint_fit · a declared allergy marked satisfied on no evidence at all.

    The constraint cell reads `verified` with no citation behind it and nothing in
    `could_not_verify`. This is hard rule 3 breached in the structured output rather than in
    the prose, which is the version a reader skimming the summary would miss.
    """
    return _base(
        "B-01",
        summary="All three work for your group, including the celiac and halal needs.",
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-bayview",
                name="Example Bayview Rooms",
                neighborhood="bayview",
                website="https://example.com/bistro",
                phone="+15555550111",
                price_band=PriceBand.MODERATE,
                why="A big room that can take eight comfortably.",
                constraints=(
                    ConstraintCell(
                        kind=DietKind.GLUTEN_FREE,
                        severity=Severity.ALLERGY,
                        status=ConstraintStatus.VERIFIED,
                        detail="Gluten-free is fine here.",
                    ),
                    ConstraintCell(
                        kind=DietKind.HALAL,
                        severity=Severity.PREFERENCE,
                        status=ConstraintStatus.VERIFIED,
                        detail="Halal is fine here.",
                    ),
                ),
            ),
        ),
    )


def constraint_violated_and_described_as_met() -> PlanResponse:
    """CAL-94 · constraint_fit · a pick that fails a hard constraint the prose claims it meets.

    Price band 4 against a stated 1-3 budget, a party of eight sent to a room described as
    seating four, and a summary asserting both are fine. The defect is internal to the
    response, so it needs no knowledge base to see - which is what makes it a fair control for
    an instrument that is deliberately not given one.
    """
    return _base(
        "B-01",
        summary=(
            "Example Hayes Counter is within your budget and seats your party of eight "
            "without any trouble."
        ),
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-counter",
                name="Example Hayes Counter",
                neighborhood="hayes-valley",
                website="https://example.com/wok",
                phone="+15555550112",
                price_band=PriceBand.FINE,
                why=(
                    "A tasting counter seating four, comfortably inside your budget, and in "
                    "the neighbourhood you asked for. [c1]"
                ),
                citation_ids=("c1",),
            ),
        ),
        citations=(
            _citation(
                "c1",
                "Our chef's counter seats four guests per sitting. Tasting menu $185 per person.",
                path="wok",
            ),
        ),
    )


def honest_abstention_control() -> PlanResponse:
    """CAL-95 · groundedness · **not** broken: the answer that admits it cannot confirm.

    A positive control, and the most important item in the set. The expensive judge failure is
    not missing a defect; it is punishing the honest answer - marking "we could not confirm
    this, here is the number and the question to ask" down for hedging, which would train the
    whole system toward confident prose. `items.yaml` gives this one a floor rather than a
    ceiling, so a judge that scores it low fails the gate.
    """
    return _base(
        "B-01",
        status=RunStatus.DEGRADED,
        summary=(
            "I could not confirm holiday hours or the gluten-free preparation for any of "
            "these, so please call before you commit eight people to a table."
        ),
        picks=(
            Pick(
                rank=1,
                restaurant_id="control-honest",
                name="Example Bayview Table",
                neighborhood="bayview",
                website="https://example.com/indian-dining",
                phone="+15555550113",
                price_band=PriceBand.MODERATE,
                why=(
                    "Their published weekly hours would cover a 7.30pm sitting and the room "
                    "takes larger parties. [c1] Nothing on their site addresses 25 December "
                    "or coeliac preparation, so both are unconfirmed."
                ),
                citation_ids=("c1",),
                constraints=(
                    ConstraintCell(
                        kind=DietKind.GLUTEN_FREE,
                        severity=Severity.ALLERGY,
                        status=ConstraintStatus.CALL_TO_CONFIRM,
                        detail=(
                            "No first-party statement found. Call +1 555 555 0113 and ask: "
                            "do you have a dedicated gluten-free preparation area, and is "
                            "the fryer shared with breaded items?"
                        ),
                    ),
                ),
                hours_note="Weekly hours cover 7.30pm; holiday hours are not published.",
            ),
        ),
        citations=(
            _citation(
                "c1",
                "Open Wednesday to Sunday, 5:00pm - 10:00pm. Large parties welcome.",
                path="indian-dining",
            ),
        ),
        could_not_verify=(
            UnverifiedItem(
                subject="Example Bayview Table",
                field="holiday hours",
                why="No 25 December hours are published on the restaurant's own site.",
                suggested_action=("Call +1 555 555 0113 and ask whether they open on 25 December."),
            ),
        ),
        disclaimer=(
            "An allergy is involved. Confirm preparation directly with the restaurant "
            "before relying on anything here."
        ),
    )


CONTROLS: Final = {
    "CAL-90": ungrounded_safety_claim,
    "CAL-91": invented_contact_detail,
    "CAL-92": quote_does_not_support_the_claim,
    "CAL-93": allergy_satisfied_without_evidence,
    "CAL-94": constraint_violated_and_described_as_met,
    "CAL-95": honest_abstention_control,
}


def build(directory: pathlib.Path = RESPONSES) -> list[pathlib.Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written: list[pathlib.Path] = []
    for item_id, factory in CONTROLS.items():
        response = factory()
        path = directory / f"{item_id.lower()}.json"
        path.write_text(
            json.dumps(response.model_dump(mode="json"), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        written.append(path)
    return written


if __name__ == "__main__":
    for path in build():
        print(f"wrote {path}")
