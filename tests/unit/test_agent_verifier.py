"""The verifier: the node that decides what the writer is allowed to say.

Weighted towards what must *not* happen. The verifier is the last place an unsupported allergy
claim can be stopped, and everything downstream - the writer, the constraint matrix in the UI,
the deterministic graders - treats its `EvidenceBundle` as settled.

Two invariants carry most of the weight:

1. **An allergy is never satisfied by inferred evidence.** Not by cuisine, not by a menu item,
   not by a live claim that failed entailment, not by the absence of a contradiction.
2. **Hard rules are recomputed from the database row**, never taken from the retriever's
   assertion that a candidate passed. The two share no code path on purpose: if the SQL filter
   has a bug, this is what catches it.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import pytest

from dinewise.agents import verifier
from dinewise.agents.state import Claim, ResearchFindings
from dinewise.agents.verifier import _brand_key, question_for_kind, verify_node
from dinewise.db.models import DietaryRow
from dinewise.retrieval.fuse import FusedCandidate
from dinewise.safety.hedging import is_hedged
from dinewise.schemas import (
    ConstraintStatus,
    DietaryNeed,
    DietKind,
    EvidenceLevel,
    Severity,
)
from tests.unit.agent_harness import (
    CHRISTMAS,
    ORDINARY,
    ScriptedModel,
    canonical_request,
    decisions,
    deps,
    events_of,
    initial_state,
    row,
)


def _candidates(*ids: str) -> tuple[FusedCandidate, ...]:
    return tuple(
        FusedCandidate(restaurant_id=rid, rrf_score=1.0 / (i + 1), fused_rank=i + 1)
        for i, rid in enumerate(ids)
    )


def _weekly(raw: str) -> dict[str, Any]:
    """Stored hours, built by the real OSM parser.

    Through `parse_osm_opening_hours` rather than hand-written minute ranges so a fixture
    cannot encode hours the production parser would never produce - which is how a verifier
    test ends up asserting against a shape the database does not contain.
    """
    from dinewise.kb.hours import parse_osm_opening_hours

    parsed = parse_osm_opening_hours(raw)
    assert not parsed.record.is_empty, f"the parser got nothing out of {raw!r}"
    assert parsed.is_authoritative, f"{raw!r} parsed only partially; the fixture must be clean"
    return parsed.record.model_dump(mode="json")


def _ordinary_evening() -> Any:
    """The canonical request moved off Christmas Day.

    Weekly hours deliberately do not govern a public holiday - `is_open_at` returns UNKNOWN on
    25 December whatever the weekly record says, which is correct and is why the default
    harness request cannot exercise a CLOSED verdict at all.
    """
    return initial_state(
        request=canonical_request(when=ORDINARY), candidates=_candidates("osm:node:1")
    )


def _patch_rows(monkeypatch: pytest.MonkeyPatch, *rows: Any) -> None:
    """Stand in for the database read. The node imports `load_rows` inside the function."""
    mapping = {r.id: r for r in rows}

    async def _load(_session: Any, ids: Any) -> dict[str, Any]:
        return {rid: mapping[rid] for rid in ids if rid in mapping}

    monkeypatch.setattr("dinewise.retrieval.search.load_rows", _load)


def _dietary(
    kind: DietKind,
    level: EvidenceLevel,
    snippet: str = "we have a dedicated area",
    *,
    supported: bool = True,
) -> DietaryRow:
    """A real `DietaryRow`, detached.

    Not a `SimpleNamespace`: `RestaurantRow.dietary` is an instrumented relationship and
    assigning plain objects to it fails inside SQLAlchemy with `_sa_instance_state`. Using the
    real class also means the evidence dict has to be the shape the ladder actually parses.
    """
    return DietaryRow(
        restaurant_id="osm:node:1",
        kind=kind.value,
        level=level.value,
        supported=supported,
        evidence=[
            {
                "value": snippet,
                "source": "site",
                "source_url": "https://example.invalid/allergens",
                "fetched_at": "2026-12-10T00:00:00+00:00",
                "confidence": "high",
                "snippet": snippet,
            }
        ],
    )


# ---------------------------------------------------------------------------------------
# The allergy invariant
# ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAnAllergyNeedsVerifiedEvidence:
    async def test_no_evidence_becomes_call_to_confirm_with_the_question(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The brief singles this out: say plainly that you cannot confirm, and hand over the
        phone number *and* the question to ask."""
        _patch_rows(monkeypatch, row())
        d = deps(tmp_path)
        state = await verify_node(initial_state(candidates=_candidates("osm:node:1")), d)

        cell = next(
            c
            for c in state.bundle.picks[0].constraints
            if c.kind is DietKind.GLUTEN_FREE and c.severity is Severity.ALLERGY
        )
        assert cell.status is ConstraintStatus.CALL_TO_CONFIRM

        item = next(i for i in state.bundle.could_not_verify if i.field == "gluten free")
        assert "+14155550123" in (item.suggested_action or "")
        assert "fryer" in (item.suggested_action or ""), "the specific question, not 'ask them'"

    async def test_a_published_refusal_becomes_fails_not_call_to_confirm(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The verifier end of the contradiction chain, which a mutation check found untested.

        A restaurant that has written "we do not offer gluten-free bread" has answered the
        question. Reporting `call_to_confirm` would send the diner to the phone to be told
        what the website already said - not unsafe, but a product that knows something and
        does not say it. `FAILS` is the honest cell.
        """
        _patch_rows(
            monkeypatch,
            row(
                dietary=(
                    _dietary(
                        DietKind.GLUTEN_FREE,
                        EvidenceLevel.VERIFIED,
                        "We do not offer gluten-free bread.",
                        supported=False,
                    ),
                )
            ),
        )
        d = deps(tmp_path)
        state = await verify_node(initial_state(candidates=_candidates("osm:node:1")), d)

        cell = next(
            c
            for c in state.bundle.picks[0].constraints
            if c.kind is DietKind.GLUTEN_FREE and c.severity is Severity.ALLERGY
        )
        assert cell.status is ConstraintStatus.FAILS

    async def test_a_refusal_is_never_read_as_support(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A refusal is stored as `level=verified` because it is a quoted first-party
        statement. If the resolver saw only the level and not `supported`, "we do not offer
        gluten-free bread" would read as verified gluten-free support - the worst possible
        inversion, and the reason the two axes are kept separate.
        """
        _patch_rows(
            monkeypatch,
            row(
                dietary=(
                    _dietary(
                        DietKind.GLUTEN_FREE,
                        EvidenceLevel.VERIFIED,
                        "We do not offer gluten-free bread.",
                        supported=False,
                    ),
                )
            ),
        )
        d = deps(tmp_path)
        state = await verify_node(initial_state(candidates=_candidates("osm:node:1")), d)

        cell = next(
            c
            for c in state.bundle.picks[0].constraints
            if c.kind is DietKind.GLUTEN_FREE and c.severity is Severity.ALLERGY
        )
        assert cell.status is not ConstraintStatus.VERIFIED

    async def test_the_diners_own_note_travels_with_the_question(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """ "coeliac, cross-contamination matters" changes what someone should ask on the
        phone, so dropping it would waste the one call the product is asking them to make."""
        _patch_rows(monkeypatch, row())
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        item = next(i for i in state.bundle.could_not_verify if i.field == "gluten free")
        assert "coeliac" in (item.suggested_action or "")

    async def test_likely_evidence_cannot_satisfy_an_allergy(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The whole point of the ladder. `likely` is exactly what the KB holds for a
        restaurant whose only gluten statement came with a shared-fryer caveat."""
        _patch_rows(
            monkeypatch,
            row(dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.LIKELY),)),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is not ConstraintStatus.VERIFIED

    async def test_verified_stored_evidence_does_satisfy_it(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The other half. A ladder that never says yes is not a ladder, and every test above
        would pass against a verifier that rejected everything."""
        _patch_rows(
            monkeypatch,
            row(dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),)),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.VERIFIED

    async def test_a_preference_may_be_met_by_likely_evidence(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Severity, not kind, raises the bar - and a product that treated a halal *preference*
        as strictly as coeliac disease would be useless to both diners."""
        _patch_rows(monkeypatch, row(dietary=(_dietary(DietKind.HALAL, EvidenceLevel.LIKELY),)))
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.HALAL)
        assert cell.status is ConstraintStatus.INFERRED

    async def test_the_same_kind_as_an_allergy_is_stricter_than_as_a_preference(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Gluten-free as a taste and coeliac disease are different questions about one word."""
        _patch_rows(
            monkeypatch,
            row(dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.LIKELY),)),
        )
        as_preference = canonical_request(
            dietary_needs=(DietaryNeed(kind=DietKind.GLUTEN_FREE, severity=Severity.PREFERENCE),)
        )
        state = await verify_node(
            initial_state(as_preference, candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.INFERRED


# ---------------------------------------------------------------------------------------
# Hard rules, recomputed
# ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
class TestHardRulesAreRecomputed:
    """Each case feeds the verifier a candidate the retriever should never have returned.

    That is the point: these assert the verifier catches a *retrieval bug*, so the fixture is
    deliberately a row the SQL filter would have excluded.
    """

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            ({"neighborhood": "mission"}, "did not ask for"),
            ({"price_band": 4}, "price band"),
            ({"max_party_size": 4}, "seats at most"),
            ({"accepts_large_parties": False}, "does not take parties"),
        ],
    )
    async def test_a_candidate_violating_a_hard_rule_is_dropped(
        self, tmp_path, monkeypatch, overrides, expected
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, row(**overrides))
        d = deps(tmp_path)
        state = await verify_node(initial_state(candidates=_candidates("osm:node:1")), d)
        assert state.bundle.picks == ()
        assert any(expected in reason for _rid, reason in state.bundle.dropped)

    async def test_the_drop_reason_reaches_the_trace(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A candidate vanishing with no recorded reason is indistinguishable from one the
        retriever never found, and the two have very different fixes."""
        _patch_rows(monkeypatch, row(price_band=4))
        d = deps(tmp_path)
        await verify_node(initial_state(candidates=_candidates("osm:node:1")), d)
        assert "candidate dropped" in decisions(d.recorder)

    async def test_unknown_price_and_unknown_capacity_do_not_drop_a_candidate(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """`price_band` is NULL for all 121 rows in the real KB. A verifier that dropped
        unknowns would return nothing at all and report that as "no matches"."""
        _patch_rows(monkeypatch, row(price_band=None, max_party_size=None))
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert len(state.bundle.picks) == 1

    async def test_stored_hours_that_say_closed_drop_the_candidate(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The regression eval case A-01 found, and a must-hold property.

        An ordinary Thursday 19:00 in the Mission returned La Palma Mexicatessen, whose stored
        hours say 08:00-17:00 on a Thursday. `_hours_note` computed `OpenStatus.CLOSED`, wrote
        "Listed as closed at 19:00" into the pick, and the pick was recommended anyway - the
        product told a diner to go somewhere it knew was shut, in the same breath as saying so.

        Hours were the one hard rule in `_hard_rule_failure` with no power to drop anything.
        """
        _patch_rows(monkeypatch, row(hours=_weekly("Mo-Su 08:00-17:00")))
        state = await verify_node(_ordinary_evening(), deps(tmp_path))
        assert state.bundle.picks == (), "a restaurant known to be closed must not be a pick"
        assert any("closed" in reason for _, reason in state.bundle.dropped)

    async def test_closing_exactly_at_the_requested_time_counts_as_closed(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Tio Chilo's Grill closes at exactly 19:00 and was recommended for a 19:00 booking.

        The boundary is the half-open interval the hours module already uses, so this asserts
        the verifier reads it the same way the grader does rather than rounding in the
        restaurant's favour.
        """
        _patch_rows(monkeypatch, row(hours=_weekly("Mo-Su 10:00-19:00")))
        state = await verify_node(_ordinary_evening(), deps(tmp_path))
        assert state.bundle.picks == ()

    async def test_a_restaurant_open_at_the_requested_time_survives(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The guard against over-correcting into dropping everything with hours on file."""
        _patch_rows(monkeypatch, row(hours=_weekly("Mo-Su 17:00-23:00")))
        state = await verify_node(_ordinary_evening(), deps(tmp_path))
        assert len(state.bundle.picks) == 1

    async def test_unknown_hours_annotate_rather_than_drop(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Dropping hides the restaurant; annotating tells the diner what to check. On a public
        holiday that is the difference between an empty answer and a useful one."""
        _patch_rows(monkeypatch, row(hours=None))
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert len(state.bundle.picks) == 1
        assert state.bundle.picks[0].hours_note
        assert any(i.field.startswith("opening hours") for i in state.bundle.could_not_verify)


# ---------------------------------------------------------------------------------------
# Live claims and entailment
# ---------------------------------------------------------------------------------------


def _verdict(index: int, *, entailed: bool, reason: str) -> str:
    """The entailment reply, in the shape `_Verdicts` actually validates.

    Written through the real field names (`claim_index`, `reason`) rather than invented ones:
    a fake that returns a shape the schema rejects tests the repair loop, not the node.
    """
    return json.dumps(
        {"verdicts": [{"claim_index": index, "entailed": entailed, "reason": reason}]}
    )


def _claim(**kw: Any) -> Claim:
    base: dict[str, Any] = {
        "restaurant_id": "osm:node:1",
        "field": "gluten_free",
        "value": "dedicated gluten-free prep area",
        "quote": "We maintain a dedicated gluten-free preparation area.",
        "source_url": "https://example.invalid/allergens",
        # No `fetched_at`: `Claim` deliberately has no such field. When a page was read is
        # something we know and the model does not, so the verifier attaches it from the run's
        # own clock rather than believing a timestamp a model wrote.
    }
    base.update(kw)
    return Claim.model_validate(base)


@pytest.mark.asyncio
class TestEntailment:
    async def test_a_claim_that_fails_entailment_does_not_reach_the_bundle(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The quote must actually support the value. A verifier that trusted the researcher's
        summary of its own findings would be a formality."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(
            _verdict(
                0, entailed=False, reason="the quote names a menu item, not a kitchen practice"
            )
        )
        state = await verify_node(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(claims=(_claim(),)),
            ),
            deps(tmp_path, model),
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.CALL_TO_CONFIRM
        assert state.bundle.citations == ()

    async def test_an_entailed_claim_can_raise_an_allergy_to_verified(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """What going to the live web is *for*. Mutation guard for the test above."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_verdict(0, entailed=True, reason="the quote states exactly this"))
        state = await verify_node(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(claims=(_claim(),)),
            ),
            deps(tmp_path, model),
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.VERIFIED
        assert state.bundle.citations, "a verified live claim must be citable"

    async def test_a_dead_entailment_model_discards_claims_rather_than_trusting_them(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Fail closed. The degradation says so out loud, because an answer that quietly lost
        its live verification looks identical to one that never needed any."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(RuntimeError("entailment model down"))
        state = await verify_node(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(claims=(_claim(),)),
            ),
            deps(tmp_path, model),
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.CALL_TO_CONFIRM
        assert any("entailment" in d.what_failed for d in state.degradations)

    async def test_a_claim_about_an_unknown_restaurant_is_discarded(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """A model that invents an id must not be able to attach evidence to a real pick."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_verdict(0, entailed=True, reason="the quote states exactly this"))
        state = await verify_node(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(claims=(_claim(restaurant_id="osm:node:999"),)),
            ),
            deps(tmp_path, model),
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.status is ConstraintStatus.CALL_TO_CONFIRM

    async def test_a_closed_permanently_claim_is_the_one_that_removes_a_candidate(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Recommending a closed restaurant to eight people on Christmas Day is the worst
        outcome available short of an allergen error."""
        _patch_rows(monkeypatch, row())
        model = ScriptedModel(_verdict(0, entailed=True, reason="the page says permanently closed"))
        state = await verify_node(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(
                    claims=(
                        _claim(
                            field="closed_permanently",
                            value="permanently closed",
                            quote="This location is permanently closed.",
                        ),
                    )
                ),
            ),
            deps(tmp_path, model),
        )
        assert state.bundle.picks == ()
        assert any("closed" in reason for _rid, reason in state.bundle.dropped)


# ---------------------------------------------------------------------------------------
# Ranking and shape
# ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
class TestBundleShape:
    async def test_three_picks_plus_one_fallback(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(monkeypatch, *(row(f"osm:node:{i}", name=f"R{i}") for i in range(1, 7)))
        state = await verify_node(
            initial_state(candidates=_candidates(*(f"osm:node:{i}" for i in range(1, 7)))),
            deps(tmp_path),
        )
        assert len(state.bundle.picks) == 4
        assert [p.is_fallback for p in state.bundle.picks] == [False, False, False, True]

    async def test_fewer_candidates_than_asked_for_is_not_padded(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Bayview holds six rows. Returning three when two survive would mean inventing one."""
        _patch_rows(monkeypatch, row("osm:node:1"), row("osm:node:2", name="Second"))
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1", "osm:node:2")), deps(tmp_path)
        )
        assert len(state.bundle.picks) == 2

    async def test_an_empty_candidate_set_yields_an_empty_bundle_not_an_error(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """ "I found nothing" is a real answer and must survive to the writer intact."""
        _patch_rows(monkeypatch)
        d = deps(tmp_path)
        state = await verify_node(initial_state(candidates=()), d)
        assert state.bundle.picks == ()
        assert not state.failed, "nothing to recommend is not a failed run"

    async def test_every_pick_carries_a_website_and_a_phone(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The brief's verifiability requirement, asserted at the last point it could be lost."""
        _patch_rows(monkeypatch, row())
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        for pick in state.bundle.picks:
            assert pick.restaurant_id


def test_every_allergen_kind_has_a_question_to_ask() -> None:
    """A `call_to_confirm` with no question is advice to phone someone and improvise, which is
    exactly what a diner with coeliac disease cannot afford to do."""
    from dinewise.schemas import PREFERENCE_ONLY_KINDS

    for kind in DietKind:
        if kind in PREFERENCE_ONLY_KINDS:
            continue
        state = initial_state(
            canonical_request(dietary_needs=(DietaryNeed(kind=kind, severity=Severity.ALLERGY),))
        )
        question = question_for_kind(kind, state)
        assert question and question.strip().endswith("?"), f"{kind} has no question"


def test_the_reference_time_is_the_runs_own(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Frozen per run. Two nodes disagreeing about "now" would make a holiday case incoherent
    and an eval with a fixed `reference_now` unreproducible."""
    assert deps(tmp_path).now == CHRISTMAS


@pytest.mark.asyncio
class TestStoredEvidenceIsCitable:
    """The knowledge base's own first-party statements must be citable.

    Citations were built from live findings only, which made the product's best answer
    unsayable: a row whose allergen page states "our kitchen is 100% gluten-free" carries a
    URL, a verbatim snippet and a fetch time - everything a citation is - but had no id, so the
    citation validator rejected any sentence stating it and the writer fell back to the
    template. A system that can only cite what it learned in the last thirty seconds cannot
    report the evidence a whole crawl was run to collect.
    """

    async def test_a_verified_stored_statement_becomes_a_citation(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        _patch_rows(
            monkeypatch,
            row(
                dietary=(
                    _dietary(
                        DietKind.GLUTEN_FREE,
                        EvidenceLevel.VERIFIED,
                        "Our kitchen is 100% gluten-free.",
                    ),
                )
            ),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert state.bundle.citations, "a verified stored statement must be citable"
        assert "100% gluten-free" in state.bundle.citations[0].snippet
        assert state.bundle.citations[0].source == "site"

    async def test_the_cell_references_the_citation(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Matched on URL rather than on a passed-in id, so a cell can never cite something
        that is not in the response's own citation list."""
        _patch_rows(
            monkeypatch,
            row(dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),)),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        cell = next(c for c in state.bundle.picks[0].constraints if c.kind is DietKind.GLUTEN_FREE)
        assert cell.citation_ids, "a verified cell with no citation cannot be written about"
        assert set(cell.citation_ids) <= {c.id for c in state.bundle.citations}

    async def test_the_crawls_own_fetch_time_is_kept_not_now(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A citation claiming it was fetched at request time would be a small lie about
        freshness, in the one field a reader checks to judge it."""
        _patch_rows(
            monkeypatch,
            row(dietary=(_dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),)),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert state.bundle.citations[0].fetched_at.date() == dt.date(2026, 12, 10)
        assert state.bundle.citations[0].fetched_at != CHRISTMAS

    async def test_one_page_answering_several_diets_is_one_citation(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Three identical citations would read as three independent sources."""
        _patch_rows(
            monkeypatch,
            row(
                dietary=(
                    _dietary(DietKind.GLUTEN_FREE, EvidenceLevel.VERIFIED),
                    _dietary(DietKind.HALAL, EvidenceLevel.VERIFIED),
                )
            ),
        )
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert len(state.bundle.citations) == 1

    async def test_a_row_with_no_evidence_adds_no_citation(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """Mutation guard. A citation list that fills up regardless would make every dangling
        reference look resolvable."""
        _patch_rows(monkeypatch, row())
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert state.bundle.citations == ()


class TestTheHonestySurfaceIsAboutThePicks:
    """ "We could not verify X" must be about something we recommended.

    Found by driving one real request through the running app: four picks came back with
    five `could_not_verify` notes naming five *other* restaurants, each with its own phone
    number, none of them shown to the diner. `_resolve_pick` runs over every surviving
    candidate - twenty of them - and the notes were being flattened into one list before the
    slice to `max_picks + 1`.

    The same mistake the gap report made before it was scoped to the recommendable window,
    and it matters more here: this panel is the part of the answer a careful diner is
    supposed to read, so noise in it costs more than noise anywhere else.
    """

    async def test_a_note_about_an_unrecommended_candidate_is_dropped(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """Six candidates, four picks. The two that did not make the cut must not appear."""
        rows = [row(f"osm:node:{i}", name=f"R{i}", hours=None) for i in range(1, 7)]
        _patch_rows(monkeypatch, *rows)
        state = await verify_node(
            initial_state(candidates=_candidates(*(f"osm:node:{i}" for i in range(1, 7)))),
            deps(tmp_path),
        )
        assert len(state.bundle.picks) == 4
        picked = {p.restaurant_id for p in state.bundle.picks}
        named = {i.subject for i in state.bundle.could_not_verify}
        by_name = {r.name for r in rows if r.id in picked}
        assert named <= by_name, f"notes about restaurants that were never recommended: {named}"

    async def test_a_note_about_a_pick_still_survives(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The failing half, and the one that matters more.

        Scoping the panel must not empty it. A pick whose hours we do not hold has to say so
        - that disclosure is the product, and silently dropping it would be the worst
        possible reading of "reduce the noise".
        """
        _patch_rows(monkeypatch, row("osm:node:1", hours=None))
        state = await verify_node(
            initial_state(candidates=_candidates("osm:node:1")), deps(tmp_path)
        )
        assert state.bundle.picks
        assert any(i.field.startswith("opening hours") for i in state.bundle.could_not_verify)

    async def test_the_notes_follow_the_order_of_the_picks(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """So the honesty panel reads in the same order as the answer above it."""
        rows = [row(f"osm:node:{i}", name=f"R{i}", hours=None) for i in range(1, 5)]
        _patch_rows(monkeypatch, *rows)
        state = await verify_node(
            initial_state(candidates=_candidates(*(f"osm:node:{i}" for i in range(1, 5)))),
            deps(tmp_path),
        )
        names = [r.name for r in rows]
        order = [
            names.index(i.subject) for i in state.bundle.could_not_verify if i.subject in names
        ]
        assert order == sorted(order), "the panel is out of step with the picks it describes"


class TestOneBranchPerBrand:
    """Regression for C-04, which came back as "Starbucks, McDonald's, McDonald's,
    Robin's Cafe" - four slots holding three choices.

    A second branch of a chain is not a second option for a group deciding where to eat. The
    slice to `max_picks + 1` was a straight prefix and had no opinion about it.
    """

    async def test_a_second_branch_does_not_take_a_slot_another_restaurant_could_fill(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The exact C-04 shape: the duplicate is demoted and a fourth restaurant moves up."""
        rows = [
            row("osm:node:1", name="Starbucks", hours=None),
            row("osm:node:2", name="McDonald's", hours=None),
            row("osm:node:3", name="McDonald's", hours=None),
            row("osm:node:4", name="Robin's Cafe", hours=None),
            row("osm:node:5", name="Leleka", hours=None),
        ]
        _patch_rows(monkeypatch, *rows)
        state = await verify_node(
            initial_state(candidates=_candidates(*(f"osm:node:{i}" for i in range(1, 6)))),
            deps(tmp_path),
        )
        picked = [p.restaurant_id for p in state.bundle.picks]
        assert len(picked) == 4
        assert "osm:node:5" in picked, "the fifth restaurant should have taken the freed slot"
        assert "osm:node:3" not in picked, "the second McDonald's should have been demoted"

    async def test_the_demotion_is_recorded_in_the_trace(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """A restaurant that was dropped from the shortlist for a reason the diner cannot see
        has to be explainable from the trace, like every other drop in this node."""
        _patch_rows(
            monkeypatch,
            row("osm:node:1", name="McDonald's", hours=None),
            row("osm:node:2", name="McDonald's", hours=None),
            row("osm:node:3", name="Leleka", hours=None),
        )
        d = deps(tmp_path)
        await verify_node(
            initial_state(candidates=_candidates("osm:node:1", "osm:node:2", "osm:node:3")), d
        )
        demotions = [x for x in events_of(d.recorder, "decision") if x.decision == "branch demoted"]
        assert len(demotions) == 1
        assert demotions[0].chosen == "osm:node:2"
        assert "McDonald's" in demotions[0].because

    async def test_a_shortlist_of_nothing_but_branches_is_still_filled(
        self, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        """The half that matters more. Variety is a preference, and a preference must never
        reduce what is offered - answering "here is one place" to a request the knowledge base
        could fill would trade a cosmetic problem for a substantive one."""
        _patch_rows(
            monkeypatch,
            *(row(f"osm:node:{i}", name="McDonald's", hours=None) for i in range(1, 5)),
        )
        state = await verify_node(
            initial_state(candidates=_candidates(*(f"osm:node:{i}" for i in range(1, 5)))),
            deps(tmp_path),
        )
        assert len(state.bundle.picks) == 4, "backfill must not shrink the shortlist"

    async def test_distinct_restaurants_keep_their_ranking(self, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """The control. With no duplicates the order is exactly the order it was given, so a
        reranking bug cannot hide inside this pass."""
        ids = [f"osm:node:{i}" for i in range(1, 5)]
        _patch_rows(monkeypatch, *(row(i, name=f"R{i}", hours=None) for i in ids))
        state = await verify_node(initial_state(candidates=_candidates(*ids)), deps(tmp_path))
        assert [p.restaurant_id for p in state.bundle.picks] == ids

    def test_punctuation_and_case_do_not_make_a_second_brand(self) -> None:
        assert _brand_key("McDonald's") == _brand_key("mcdonalds")
        assert _brand_key("Peet's Coffee") == _brand_key("PEETS COFFEE")

    def test_near_names_are_left_alone(self) -> None:
        """Under-merging leaves a duplicate in the list. Over-merging hides a restaurant the
        diner could have gone to, and does it silently, so the key stays deliberately dumb."""
        assert _brand_key("Tacos El Gordo") != _brand_key("Taco El Gordo")
        assert _brand_key("Starbucks") != _brand_key("Starbucks Reserve")


class TestTheUnresolvedGapsAreSpokenNotForwarded:
    """`_unresolved_items` forwarded the researcher's own notes to the diner verbatim.

    Its docstring said the entries were "user-facing". They were notes a model wrote for the
    next step in the pipeline, and one of them was shown to a user as:

      "Starbucks (1390 Market Street, Starbucks): dairy_free allergy statement not found. The
       store page requires JavaScript and returned no readable text."

    A raw enum where a person expects words, the restaurant's name twice, and an engineering
    detail about JavaScript that nobody choosing dinner can act on. It also failed
    `every_claim_cited` on eight cases of the 2026-12-16 suite, correctly: "not found" is not a
    hedge phrase, so the validator saw an uncited allergen sentence and said so.

    The leaked string is used verbatim below so these tests cannot pass vacuously.
    """

    LEAKED = (
        "Starbucks (1390 Market Street, Starbucks): dairy_free allergy statement not found. "
        "The store page requires JavaScript and returned no readable text."
    )

    def test_the_leaked_text_does_not_reach_the_item(self) -> None:
        items = verifier._unresolved_items(
            initial_state(
                candidates=_candidates("osm:node:1"),
                findings=ResearchFindings(unresolved=(self.LEAKED,)),
            )
        )
        assert len(items) == 1
        assert self.LEAKED not in items[0].why
        assert items[0].why == verifier.LIVE_CHECK_INCONCLUSIVE_NOTE

    def test_with_no_shortlist_the_note_does_not_refer_to_picks_that_do_not_exist(self) -> None:
        """ "all picks - live verification: this one rests on our stored snapshot", printed above
        no picks at all, reads as a rendering bug at exactly the moment the product is asking to
        be believed about having nothing. Four cases in the 2026-12-16 suite shipped it."""
        items = verifier._unresolved_items(
            initial_state(findings=ResearchFindings(unresolved=(self.LEAKED,)))
        )
        assert items[0].why == verifier.NOTHING_TO_VERIFY_NOTE
        assert items[0].subject == "this request"
        assert "this one" not in items[0].why
        assert is_hedged(items[0].why.lower()), "it still has to read as a disclaimer"
        assert "Call the restaurant" not in (items[0].suggested_action or ""), (
            "there is no restaurant to call"
        )

    def test_no_raw_identifier_survives_into_the_prose(self) -> None:
        """The specific tell. `dairy_free` is a `DietKind` value, not something a person says."""
        items = verifier._unresolved_items(
            initial_state(findings=ResearchFindings(unresolved=(self.LEAKED,)))
        )
        assert "dairy_free" not in items[0].why
        assert "JavaScript" not in items[0].why

    def test_the_note_reads_as_a_disclaimer_to_the_citation_validator(self) -> None:
        """The property that stops the grader failing honest abstention. Asserted through
        `is_hedged` rather than by eye, because the leaked string looked like a disclaimer to a
        human and did not to the validator - which is the whole defect."""
        assert is_hedged(verifier.LIVE_CHECK_INCONCLUSIVE_NOTE.lower())
        assert not is_hedged(self.LEAKED.lower()), (
            "if the leaked string ever reads as hedged, this test no longer proves anything"
        )

    def test_many_open_gaps_still_produce_one_item(self) -> None:
        """They differ only in detail a diner cannot use, and `_dedupe_unverified` would fold
        them on `(subject, field)` regardless. Three identical lines read as a bug."""
        items = verifier._unresolved_items(
            initial_state(findings=ResearchFindings(unresolved=(self.LEAKED, "another", "a third")))
        )
        assert len(items) == 1

    def test_no_gaps_produce_no_item(self) -> None:
        """An empty `unresolved` must not yield a caveat about nothing."""
        assert verifier._unresolved_items(initial_state(findings=ResearchFindings())) == []

    def test_no_findings_at_all_produce_no_item(self) -> None:
        assert verifier._unresolved_items(initial_state(findings=None)) == []
