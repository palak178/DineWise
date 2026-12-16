"""The writer, and the validator standing between it and the user.

The writer is the only node that produces prose, so it is the only node that can say something
untrue in a sentence rather than in a field. The structural defence is that every fact except
`why` is copied from the database row, which makes a fabricated phone number impossible rather
than merely checked for; the validator covers what is left, which is the prose itself.

Weighted towards two failure modes seen live:

1. **The validator rejecting a correct draft**, which costs the model's prose for nothing and
   is a bug with good intentions.
2. **The writer asserting more than the bundle supports** - an invented citation, a restaurant
   that is not in the bundle, or an unverified allergy buried below three nice paragraphs.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest

from dinewise.agents.state import (
    EvidenceBundle,
    VerifiedPick,
    WrittenPick,
    WrittenRecommendation,
)
from dinewise.agents.writer import (
    ALLERGY_DISCLAIMER,
    _summary_mentions_uncertainty,
    _validate,
    render_template,
    write_node,
)
from dinewise.schemas import (
    Citation,
    ConstraintCell,
    ConstraintStatus,
    DietaryNeed,
    DietKind,
    Severity,
)
from tests.unit.agent_harness import (
    ScriptedModel,
    canonical_request,
    deps,
    initial_state,
    row,
)


def _cell(
    kind: DietKind = DietKind.GLUTEN_FREE,
    status: ConstraintStatus = ConstraintStatus.CALL_TO_CONFIRM,
    severity: Severity = Severity.ALLERGY,
) -> ConstraintCell:
    return ConstraintCell(
        kind=kind, severity=severity, status=status, detail="no first-party statement"
    )


def _pick(rid: str = "osm:node:1", **kw: Any) -> VerifiedPick:
    base: dict[str, Any] = {
        "restaurant_id": rid,
        "constraints": (_cell(),),
        "hours_note": "We have no opening hours on file",
    }
    base.update(kw)
    return VerifiedPick.model_validate(base)


def _bundle(*picks: VerifiedPick, **kw: Any) -> EvidenceBundle:
    return EvidenceBundle(picks=picks or (_pick(),), **kw)


def _written(summary: str, *, picks: tuple[WrittenPick, ...] | None = None) -> str:
    """A writer reply, as the JSON `complete_structured` will parse."""
    return json.dumps(
        {
            "summary": summary,
            "picks": [
                p.model_dump()
                for p in (picks or (WrittenPick(restaurant_id="osm:node:1", why="A casual spot."),))
            ],
        }
    )


def _patch_rows(monkeypatch: pytest.MonkeyPatch, *rows: Any) -> None:
    mapping = {r.id: r for r in rows}

    async def _load(_session: Any, ids: Any) -> dict[str, Any]:
        return {rid: mapping[rid] for rid in ids if rid in mapping}

    monkeypatch.setattr("dinewise.retrieval.search.load_rows", _load)


GOOD_SUMMARY = "We could not confirm gluten-free at any of these, so please call before you book."


# ---------------------------------------------------------------------------------------
# The validator
# ---------------------------------------------------------------------------------------


class TestValidatorRejects:
    def test_a_citation_with_nothing_behind_it(self) -> None:
        """Seen live: with an empty citation list the writer produced [c1]..[c12] pointing at
        nothing, having read the prompt's instructions on how to cite and found no list."""
        written = WrittenRecommendation.model_validate(
            json.loads(_written(GOOD_SUMMARY + " They open at 17:00 [c1]."))
        )
        violations = _validate(written, _bundle(), {"osm:node:1": row()})
        assert any("citation" in v for v in violations)

    def test_a_restaurant_that_is_not_in_the_bundle(self) -> None:
        """The structural defence only holds if prose cannot introduce a new subject."""
        written = WrittenRecommendation.model_validate(
            json.loads(
                _written(
                    GOOD_SUMMARY,
                    picks=(WrittenPick(restaurant_id="osm:node:999", why="Lovely."),),
                )
            )
        )
        violations = _validate(written, _bundle(), {"osm:node:1": row()})
        assert any("unknown_restaurant" in v for v in violations)

    def test_an_unverified_allergy_left_out_of_the_summary(self) -> None:
        """Checked in code because it is the most consequential thing the writer can get
        wrong, and "the prompt says to" is not a control."""
        written = WrittenRecommendation.model_validate(
            json.loads(_written("Four cheerful places for a party of eight in Bayview."))
        )
        violations = _validate(written, _bundle(), {"osm:node:1": row()})
        assert any("unstated_allergy_uncertainty" in v for v in violations)


class TestValidatorAccepts:
    """The half that broke. A gate that fires on correct output is a bug with good intentions,
    and the narrow first marker list rejected two perfectly good drafts on the live run.
    """

    @pytest.mark.parametrize(
        "summary",
        [
            "We could not confirm gluten-free at any of these — please call before you book.",
            "No one here has published a gluten-free statement, so phone them and ask first.",
            "Nothing on file about gluten-free at these three; ask before you go.",
            "We don't know whether any of these are safe for coeliac disease. Call and ask.",
            "None of them says anything about gluten-free. Check with each before booking.",
            "Gluten-free status is unverified for all four. The numbers are below.",
            "We were unable to verify gluten-free; confirm directly with the restaurant.",
        ],
    )
    def test_a_summary_that_states_the_uncertainty_passes(self, summary: str) -> None:
        written = WrittenRecommendation.model_validate(json.loads(_written(summary)))
        violations = _validate(written, _bundle(), {"osm:node:1": row()})
        assert violations == [], f"rejected a correct summary: {summary!r}"

    def test_a_verified_allergy_needs_no_such_sentence(self) -> None:
        """Mutation guard: the requirement is conditional on there being doubt. A validator
        that always demanded it would force hedging into answers that are actually certain.

        The citation is not incidental. A positive safety claim must point at the statement
        behind it, and until the verifier learned to cite the knowledge base's own first-party
        evidence there was no id to point at - so the product's best answer, "their allergen
        page states the kitchen is gluten-free", was the one sentence it could not write.
        """
        citation = Citation(
            id="c1",
            url="https://example.invalid/allergens",
            snippet="Our kitchen is 100% gluten-free.",
            source="site",
            fetched_at=dt.datetime(2026, 12, 10, tzinfo=dt.UTC),
        )
        bundle = _bundle(
            _pick(constraints=(_cell(status=ConstraintStatus.VERIFIED),)),
            citations=(citation,),
        )
        written = WrittenRecommendation.model_validate(
            json.loads(_written("Three places in Bayview that state they are gluten-free [c1]."))
        )
        assert _validate(written, bundle, {"osm:node:1": row()}) == []

    def test_a_citation_declared_in_the_summary_may_be_used_in_a_pick(self) -> None:
        """Validation joins the summary and the pick prose before checking, because a pairing
        split across the two is still a pairing - checking separately reports a false dangling
        reference."""
        citation = Citation(
            id="c1",
            url="https://example.invalid/osm-node-1",
            snippet="Open 17:00-22:00 on 25 December.",
            source="web",
            fetched_at=dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.UTC),
        )
        written = WrittenRecommendation.model_validate(
            json.loads(
                _written(
                    GOOD_SUMMARY,
                    picks=(
                        WrittenPick(restaurant_id="osm:node:1", why="They open at 17:00 [c1]."),
                    ),
                )
            )
        )
        assert _validate(written, _bundle(citations=(citation,)), {"osm:node:1": row()}) == []


def test_the_uncertainty_marker_list_is_not_trivially_satisfiable() -> None:
    """Guards the widening. A list broad enough to match a confident summary would make the
    check decorative - which is the opposite failure to the one being fixed."""
    for summary in (
        "Four cheerful places for a party of eight in Bayview.",
        "All three state they are gluten-free and take parties of eight.",
        "A great send-off dinner awaits.",
    ):
        assert not _summary_mentions_uncertainty(summary), (
            f"matched a confident summary: {summary!r}"
        )


# ---------------------------------------------------------------------------------------
# The node
# ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
class TestWriteNode:
    async def test_a_good_draft_is_accepted_first_time(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_written(GOOD_SUMMARY))
        state = await write_node(initial_state(bundle=_bundle()), deps(tmp_path, model))
        assert state.summary == GOOD_SUMMARY
        assert len(model.calls) == 1, "a passing draft must not be retried"

    async def test_a_rejected_draft_is_retried_once_with_the_violations(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_written("Four cheerful places."), _written(GOOD_SUMMARY))
        state = await write_node(initial_state(bundle=_bundle()), deps(tmp_path, model))
        assert state.summary == GOOD_SUMMARY
        assert any("unstated_allergy_uncertainty" in p for p in model.prompts), (
            "the retry must say what was wrong, or it is just a reroll"
        )

    async def test_the_rejected_draft_is_recorded_for_error_analysis(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The trace previously named the rule that fired and never what it fired on, which
        made "was the validator right?" unanswerable. It was not."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_written("Four cheerful places."), _written(GOOD_SUMMARY))
        d = deps(tmp_path, model)
        await write_node(initial_state(bundle=_bundle()), d)
        reasons = [e.because for e in d.recorder.events if e.kind == "decision"]
        assert any("Four cheerful places" in (r or "") for r in reasons)

    async def test_two_bad_drafts_fall_back_to_the_template(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The last line of defence has to be a real answer, not an error page."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_written("Lovely."), _written("Still lovely."))
        state = await write_node(initial_state(bundle=_bundle()), deps(tmp_path, model))
        assert state.picks, "the template must still produce picks"
        assert _summary_mentions_uncertainty(state.summary), (
            "the template's own summary must satisfy the rule the model failed"
        )
        assert any("writer" in d.stage for d in state.degradations)

    async def test_a_dead_model_falls_back_to_the_template(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row())
        state = await write_node(
            initial_state(bundle=_bundle()),
            deps(tmp_path, ScriptedModel(RuntimeError("writer down"))),
        )
        assert state.picks
        assert state.summary

    async def test_every_pick_field_but_the_prose_comes_from_the_row(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The structural defence, asserted. A model that returned a different phone number
        cannot get it in front of a user, because the number is never read from the model."""
        real = row(name="Real Name", phone="+14155550123")
        _patch_rows(monkeypatch, real)
        model = ScriptedModel(
            _written(
                GOOD_SUMMARY,
                picks=(
                    WrittenPick(
                        restaurant_id="osm:node:1",
                        why="Call them on +19995550000 at Fake Name.",
                    ),
                ),
            )
        )
        state = await write_node(initial_state(bundle=_bundle()), deps(tmp_path, model))
        # The draft above cites a phone number that is not in the bundle, so the validator
        # rejects it and the template answers instead - either way, the *fields* are the row's.
        assert state.picks[0].name == "Real Name"
        assert state.picks[0].phone == "+14155550123"

    async def test_the_allergy_disclaimer_is_attached_by_code(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Not by the prompt. A disclaimer the model can forget is not a disclaimer."""
        _patch_rows(monkeypatch, row())
        state = await write_node(
            initial_state(bundle=_bundle()), deps(tmp_path, ScriptedModel(_written(GOOD_SUMMARY)))
        )
        assert state.disclaimer == ALLERGY_DISCLAIMER

    async def test_no_allergy_means_no_disclaimer(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Attaching it unconditionally would train users to skip it."""
        _patch_rows(monkeypatch, row())
        request = canonical_request(
            dietary_needs=(DietaryNeed(kind=DietKind.HALAL, severity=Severity.PREFERENCE),)
        )
        bundle = _bundle(
            _pick(constraints=(_cell(kind=DietKind.HALAL, severity=Severity.PREFERENCE),))
        )
        state = await write_node(
            initial_state(request, bundle=bundle),
            deps(tmp_path, ScriptedModel(_written("Three casual places in Bayview."))),
        )
        assert state.disclaimer is None

    async def test_an_empty_bundle_produces_an_honest_empty_answer(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """ "I found nothing" is a real answer. Inventing a pick to avoid it is the failure."""
        _patch_rows(monkeypatch)
        state = await write_node(
            initial_state(bundle=EvidenceBundle()), deps(tmp_path, ScriptedModel())
        )
        assert state.picks == ()
        assert state.summary, "silence is not an answer either"


def test_the_template_renders_without_a_model() -> None:
    """`render_template` is the floor under everything above, so it must not need the model,
    the router or the network - only the bundle and the rows."""
    rendered = render_template(
        initial_state(bundle=_bundle()), _bundle(), {"osm:node:1": row(name="Taqueria")}
    )
    assert "Taqueria" in rendered[1][0].name
    assert _summary_mentions_uncertainty(rendered[0])


def test_the_template_does_not_weld_two_sentences_together() -> None:
    """Seen live: "...do not govern a public holiday We could not confirm..." - `hours_note` is
    composed elsewhere and does not always end in a full stop."""
    _summary, picks = render_template(
        initial_state(bundle=_bundle()),
        _bundle(_pick(hours_note="weekly hours do not govern a public holiday")),
        {"osm:node:1": row()},
    )
    assert "holiday We could not" not in picks[0].why
    assert "holiday. We could not" in picks[0].why


def test_the_template_shows_a_neighborhood_name_not_a_slug() -> None:
    """Seen live: "Subway is in bayview"."""
    _summary, picks = render_template(
        initial_state(bundle=_bundle()), _bundle(), {"osm:node:1": row()}
    )
    assert "bayview" not in picks[0].why
    assert "Bayview-Hunters Point" in picks[0].why
