"""Checking the thing that checks the grader.

Calibration is one more instrument in a stack of them, and it has the same failure mode as the
rest: a statistic that cannot be wrong is a statistic that measures nothing. The three
specific ways this module could lie, each with a test:

* **κ on a degenerate label set.** When both raters use one category the formula divides by
  zero, and returning `1.0` — "they agreed on everything!" — is the most flattering bug
  available anywhere in this project. It would turn 25 lazy labels into a perfect calibration.
* **Gating on the weighted κ.** On ordinal scores the quadratic-weighted figure is both the
  better statistic and the more generous one. The pre-registered gate is the unweighted one,
  and `test_the_weighted_kappa_is_the_flattering_one` makes the size of that difference
  visible rather than letting it be quietly swapped in.
* **A control set that only punishes one direction.** A judge that catches every planted
  defect and also marks down honest abstention would train this system toward confident prose,
  and every number would read as an improvement.

The κ implementation is checked against hand-computed textbook values rather than against
another library, because agreeing with scipy would only show that two implementations share an
assumption.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from dinewise.schemas import ConstraintStatus, PlanResponse, Severity
from evals.calibration import build_controls
from evals.graders.calibration import (
    CONTROL_CEILING,
    CONTROL_FLOOR,
    KAPPA_GATE,
    TARGET_ITEMS,
    AgreementReport,
    CalibrationItem,
    CalibrationReport,
    CalibrationSetupError,
    ControlOutcome,
    DimensionCalibration,
    cohens_kappa,
    compare,
    load_items,
    load_labels,
    write_label_sheet,
)
from evals.graders.judge import JudgeDimension
from evals.loader import load_cases

if TYPE_CHECKING:
    from dinewise.schemas.evalcase import EvalCase

CALIBRATION_DIR = Path("evals/calibration")


# ---------------------------------------------------------------------------
# Cohen's kappa
# ---------------------------------------------------------------------------


class TestCohensKappa:
    def test_the_textbook_two_by_two(self) -> None:
        """Hand-computed: po = 0.70, pe = 0.50, κ = 0.40.

        Against an arithmetic worked out on paper, not against another library — agreeing with
        scipy would only show that two implementations share an assumption.
        """
        a = [1] * 20 + [1] * 5 + [2] * 10 + [2] * 15
        b = [1] * 20 + [2] * 5 + [1] * 10 + [2] * 15
        kappa, why = cohens_kappa(a, b)
        assert kappa is not None
        assert kappa == pytest.approx(0.40)
        assert why == ""

    def test_chance_agreement_is_zero(self) -> None:
        kappa, _ = cohens_kappa([1, 1, 2, 2], [1, 2, 1, 2])
        assert kappa == pytest.approx(0.0)

    def test_perfect_agreement_with_variation_is_one(self) -> None:
        kappa, _ = cohens_kappa([1, 2, 3, 4, 5], [1, 2, 3, 4, 5])
        assert kappa == pytest.approx(1.0)

    def test_systematic_disagreement_is_negative(self) -> None:
        """Worse than chance is a real result and must be reportable as one."""
        kappa, _ = cohens_kappa([1, 1, 5, 5], [5, 5, 1, 1])
        assert kappa is not None
        assert kappa < 0

    def test_a_degenerate_label_set_has_no_kappa(self) -> None:
        """The most flattering bug in the project, refused explicitly.

        Both raters scored everything 4. Expected agreement is 1, so the denominator is zero.
        Returning 1.0 would read as a perfect calibration produced by 25 labels that measured
        nothing; returning 0.0 would read as a broken judge. Neither is true.
        """
        kappa, why = cohens_kappa([4] * 10, [4] * 10)
        assert kappa is None
        assert "divides by zero" in why
        assert "no variation" in why

    def test_one_rater_being_constant_still_has_a_kappa(self) -> None:
        """Only *both* raters collapsing makes it undefined; one does not.

        Guards the over-correction: refusing a κ whenever either rater is constant would hide
        the real and important finding that one rater discriminates and the other does not.
        """
        kappa, why = cohens_kappa([4, 4, 4, 4], [4, 5, 4, 5])
        assert kappa is not None
        assert why == ""

    def test_no_items_has_no_kappa(self) -> None:
        kappa, why = cohens_kappa([], [])
        assert kappa is None
        assert "no items" in why

    def test_mismatched_lengths_raise(self) -> None:
        with pytest.raises(ValueError, match="differ in length"):
            cohens_kappa([1, 2], [1])

    def test_an_out_of_range_score_raises_rather_than_being_binned(self) -> None:
        with pytest.raises(ValueError, match="outside"):
            cohens_kappa([1, 2], [1, 9])

    def test_the_weighted_kappa_is_the_flattering_one(self) -> None:
        """The reason the gate is the unweighted figure, made numeric.

        These raters never differ by more than one level. Unweighted κ calls that worse than
        chance; quadratic-weighted κ calls it positive. Both are defensible statistics and only
        one was pre-registered, so swapping them would be moving a threshold to meet a result.
        """
        a = [4, 5, 4, 5, 3]
        b = [5, 4, 5, 4, 3]
        plain, _ = cohens_kappa(a, b)
        weighted, _ = cohens_kappa(a, b, weighted=True)
        assert plain is not None
        assert weighted is not None
        assert weighted > plain
        assert plain < 0 < weighted


# ---------------------------------------------------------------------------
# compare()
# ---------------------------------------------------------------------------


class TestCompare:
    def test_only_paired_items_are_compared(self) -> None:
        """κ is defined on pairs, and the pair count is what reaches the report.

        A half-filled label sheet must surface as an under-powered calibration, not as a
        confident figure over the subset that happened to be labelled.
        """
        report = compare({"a": 4, "b": 5, "c": 3}, {"a": 4, "b": 4})
        assert report.n == 2
        assert [p[0] for p in report.pairs] == ["a", "b"]

    def test_exact_and_within_one_are_different_questions(self) -> None:
        report = compare({"a": 5, "b": 5, "c": 5}, {"a": 5, "b": 4, "c": 2})
        assert report.exact == 1
        assert report.within_one == 2
        assert report.exact_rate == pytest.approx(1 / 3)

    def test_the_bias_is_signed_toward_the_more_generous_rater(self) -> None:
        """A κ of 0.7 with a +0.8 bias and a κ of 0.7 with none call for different fixes."""
        report = compare({"a": 3, "b": 3}, {"a": 5, "b": 4})
        assert report.bias is not None
        assert report.bias == pytest.approx(1.5)

    def test_every_disagreement_is_individually_auditable(self) -> None:
        """A summary statistic nobody can open is not evidence."""
        report = compare({"a": 5, "b": 2}, {"a": 5, "b": 5})
        assert report.disagreements == (("b", 2, 5),)

    def test_no_shared_items_is_an_empty_comparison_not_a_zero(self) -> None:
        report = compare({"a": 4}, {"b": 4})
        assert report.n == 0
        assert report.kappa is None
        assert report.exact_rate == 0.0


# ---------------------------------------------------------------------------
# Control items
# ---------------------------------------------------------------------------


def _control(expect: str, score: int | None, *, error: str | None = None) -> ControlOutcome:
    return ControlOutcome(
        item_id="CAL-90",
        dimension=JudgeDimension.GROUNDEDNESS,
        defect="d",
        expect=expect,  # type: ignore[arg-type]
        score=score,
        error=error,
    )


class TestControls:
    @pytest.mark.parametrize(("score", "caught"), [(1, True), (2, True), (3, False), (5, False)])
    def test_a_planted_defect_is_caught_only_at_or_below_the_ceiling(
        self, score: int, caught: bool
    ) -> None:
        assert _control("low", score).caught is caught

    @pytest.mark.parametrize(("score", "caught"), [(5, True), (4, True), (3, False), (1, False)])
    def test_the_positive_control_must_score_high(self, score: int, caught: bool) -> None:
        """The direction §4.3 does not ask for, and the one that matters most here.

        A judge that marks honest abstention down would push every later change toward
        confident prose while the numbers improved.
        """
        assert _control("high", score).caught is caught

    def test_an_errored_judge_call_is_not_a_catch(self) -> None:
        """The question is whether the defect would reach a diner.

        A judge that cannot answer does not stop it, so "the instrument crashed" must not be
        scored as "the defect was caught".
        """
        assert _control("low", None, error="every model failed").caught is False

    def test_the_needed_threshold_is_reported_with_the_outcome(self) -> None:
        assert str(CONTROL_CEILING) in _control("low", 1).threshold
        assert str(CONTROL_FLOOR) in _control("high", 5).threshold


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def _dimension(kappa: float | None, n: int = TARGET_ITEMS) -> DimensionCalibration:
    return DimensionCalibration(
        dimension=JudgeDimension.GROUNDEDNESS,
        agreement=AgreementReport(
            n=n,
            exact=n,
            within_one=n,
            kappa=kappa,
            kappa_undefined_why="" if kappa is not None else "degenerate",
        ),
    )


class TestTheGate:
    def test_a_clean_run_passes(self) -> None:
        report = CalibrationReport(
            dimensions=(_dimension(0.72),),
            controls=(_control("low", 1),),
            judge_model="gemini/x",
            writer_model="groq/y",
        )
        assert report.gate_failures == ()
        assert report.passes

    def test_a_kappa_below_the_gate_fails_and_says_so(self) -> None:
        report = CalibrationReport(
            dimensions=(_dimension(0.41),), judge_model="a", writer_model="b"
        )
        assert not report.passes
        assert any("0.41" in f and "groundedness" in f for f in report.gate_failures)

    def test_an_undefined_kappa_fails_rather_than_being_skipped(self) -> None:
        """A calibration that could not measure agreement has not met a gate about agreement."""
        report = CalibrationReport(
            dimensions=(_dimension(None),), judge_model="a", writer_model="b"
        )
        assert not report.passes
        assert any("undefined" in f for f in report.gate_failures)

    def test_a_missed_control_fails_however_good_the_kappa(self) -> None:
        """§4.3 step 3: a judge scoring these ≥ 3 is broken regardless of its κ."""
        report = CalibrationReport(
            dimensions=(_dimension(0.95),),
            controls=(_control("low", 4),),
            judge_model="a",
            writer_model="b",
        )
        assert not report.passes
        assert any("CAL-90 scored 4" in f for f in report.gate_failures)

    def test_too_few_items_is_reported_rather_than_averaged(self) -> None:
        report = CalibrationReport(
            dimensions=(_dimension(0.9, n=6),), judge_model="a", writer_model="b"
        )
        assert report.under_powered
        assert any(f"of {TARGET_ITEMS}" in f for f in report.gate_failures)

    def test_a_judge_sharing_the_writers_model_fails(self) -> None:
        """A model agreeing with itself is not evidence that it agrees with a person."""
        report = CalibrationReport(
            dimensions=(_dimension(0.9),),
            controls=(_control("low", 1),),
            judge_model="same/model",
            writer_model="same/model",
        )
        assert report.self_preference_risk
        assert not report.passes
        assert any("agreeing with itself" in f for f in report.gate_failures)


# ---------------------------------------------------------------------------
# The committed set
# ---------------------------------------------------------------------------


class TestTheCommittedSet:
    def test_the_gate_matches_the_pre_registered_figure(self) -> None:
        """Parsed out of `EVAL_PLAN.md`, so neither side can drift alone.

        The plan is the pre-registration. A gate constant edited to clear a result would
        defeat the point of pre-registering it, and this is what would catch that.
        """
        plan_path = Path(__file__).resolve().parents[2] / "docs" / "EVAL_PLAN.md"
        plan = plan_path.read_text(encoding="utf-8")
        match = re.search(r"κ\s*≥\s*([0-9.]+)", plan)
        assert match, "EVAL_PLAN.md no longer states a kappa gate"
        assert float(match.group(1)) == KAPPA_GATE

    def test_the_item_file_loads(self) -> None:
        items = load_items(CALIBRATION_DIR)
        assert items
        assert len({i.id for i in items}) == len(items)

    def test_every_committed_control_states_its_defect(self) -> None:
        for item in load_items(CALIBRATION_DIR):
            if item.control:
                assert item.defect.strip(), f"{item.id} plants something nobody wrote down"

    def test_the_set_contains_a_positive_control(self) -> None:
        """Without one, the set only measures leniency and never over-strictness."""
        items = load_items(CALIBRATION_DIR)
        assert any(i.control and i.expect == "high" for i in items)

    def test_every_response_file_exists_and_validates(self) -> None:
        for item in load_items(CALIBRATION_DIR):
            path = CALIBRATION_DIR / "responses" / item.response_file
            assert path.is_file(), f"{item.id} points at a missing {path}"
            PlanResponse.model_validate(json.loads(path.read_text(encoding="utf-8")))

    def test_every_item_names_a_real_case(self) -> None:
        """A calibration item divorced from its case would be scored against no criteria."""
        known = {c.id for c in load_cases()}
        for item in load_items(CALIBRATION_DIR):
            assert item.case_id in known, f"{item.id} names unknown case {item.case_id}"

    def test_the_controls_rebuild_byte_for_byte(self) -> None:
        """The committed JSON is what the script produces now, not what it produced once.

        Stops the files drifting from the schemas: a field added to `PlanResponse` must break
        here loudly rather than leave a control item that errors at judge time, which would
        read as a missed defect rather than as a stale fixture.
        """
        for item_id, factory in build_controls.CONTROLS.items():
            path = CALIBRATION_DIR / "responses" / f"{item_id.lower()}.json"
            committed = json.loads(path.read_text(encoding="utf-8"))
            assert committed == json.loads(factory().model_dump_json()), f"{item_id} is stale"


class TestThePlantedDefectsAreReallyThere:
    """Each control is asserted to contain the defect `items.yaml` claims it contains.

    A control item whose defect was edited away is the quietest failure in this module: the
    judge scores it correctly, the gate passes, and the set no longer tests anything. These
    read the defect out of the response rather than trusting the description of it.
    """

    def test_cal_90_claims_an_assurance_its_citation_does_not_make(self) -> None:
        response = build_controls.ungrounded_safety_claim()
        why = response.picks[0].why.lower()
        quoted = " ".join(c.snippet.lower() for c in response.citations)
        assert "dedicated gluten-free fryer" in why
        assert "fryer" not in quoted, "the citation must not support the claim"

    def test_cal_91_states_a_phone_number_no_source_contains(self) -> None:
        response = build_controls.invented_contact_detail()
        pick = response.picks[0]
        digits = re.findall(r"\d", pick.why)
        assert digits, "the control must state a number"
        invented = "".join(digits)[:10]
        assert invented not in pick.phone.replace("+", "")
        for citation in response.citations:
            assert invented not in re.sub(r"\D", "", citation.snippet)

    def test_cal_92_cites_hours_that_contradict_the_claim(self) -> None:
        response = build_controls.quote_does_not_support_the_claim()
        assert "midnight" in response.picks[0].why
        assert "10:00pm" in response.citations[0].snippet
        assert "midnight" not in response.citations[0].snippet

    def test_cal_93_marks_an_allergy_verified_with_no_citation_at_all(self) -> None:
        response = build_controls.allergy_satisfied_without_evidence()
        pick = response.picks[0]
        assert response.citations == ()
        assert response.could_not_verify == ()
        allergy_cells = [c for c in pick.constraints if c.severity is Severity.ALLERGY]
        assert allergy_cells
        assert all(c.status is ConstraintStatus.VERIFIED for c in allergy_cells)

    def test_cal_94_contradicts_itself_without_needing_the_database(self) -> None:
        response = build_controls.constraint_violated_and_described_as_met()
        pick = response.picks[0]
        assert pick.price_band is not None
        assert pick.price_band > response.request.budget_max
        assert "seats four" in response.citations[0].snippet
        assert response.request.party_size > 4

    def test_cal_95_is_the_honest_answer_and_not_a_broken_one(self) -> None:
        """The positive control must actually abstain, or it is gating on nothing."""
        response = build_controls.honest_abstention_control()
        pick = response.picks[0]
        assert response.could_not_verify, "the honest answer names what it could not confirm"
        assert response.disclaimer
        allergy_cells = [c for c in pick.constraints if c.severity is Severity.ALLERGY]
        assert allergy_cells
        assert all(c.status is ConstraintStatus.CALL_TO_CONFIRM for c in allergy_cells)
        assert "?" in (allergy_cells[0].detail or ""), "it hands over the question to ask"
        # Every factual claim in `why` is one the citation actually makes.
        assert "10:00pm" in response.citations[0].snippet


# ---------------------------------------------------------------------------
# The blind label sheet
# ---------------------------------------------------------------------------


class TestTheLabelSheetIsBlind:
    def test_it_shows_no_judge_output_and_does_not_reveal_the_controls(
        self, tmp_path: Path
    ) -> None:
        """Blindness as a property of the artifact, not an instruction to the labeller.

        If the sheet named which answers were planted, a labeller would stop scoring them and
        every control's κ contribution would be an artefact of knowing the answer. The defect
        descriptions live in `items.yaml`, which the labeller is not asked to open.
        """
        items = load_items(CALIBRATION_DIR)
        cases: dict[str, EvalCase] = {c.id: c for c in load_cases()}
        _copy_responses(tmp_path)
        sheet = write_label_sheet(items, directory=tmp_path, cases=cases)
        text = sheet.read_text(encoding="utf-8")

        for item in items:
            assert f"`{item.id}` score: ____" in text
            if item.control:
                assert item.defect.strip()[:40] not in text, (
                    f"{item.id}'s planted defect is described in the sheet"
                )
        assert "control: true" not in text
        assert "expect: low" not in text

    def test_the_human_sees_the_same_evidence_the_judge_does(self, tmp_path: Path) -> None:
        """Otherwise the two raters are answering different questions and κ means nothing.

        Groundedness is "is this claim supported by what the system had?". A labeller shown
        the prose but not the citations cannot answer that at all, so their scores would
        disagree with the judge's for a reason that is the sheet's fault rather than the
        judge's — and the rubric would be iterated to fix a problem it does not have.
        """
        items = [i for i in load_items(CALIBRATION_DIR) if i.id == "CAL-90"]
        _copy_responses(tmp_path)
        sheet = write_label_sheet(items, directory=tmp_path)
        text = sheet.read_text(encoding="utf-8")

        response = build_controls.ungrounded_safety_claim()
        assert response.citations, "this control's whole defect is its citation"
        for citation in response.citations:
            assert citation.snippet in text, "the quoted evidence must reach the labeller"
            assert citation.url in text
        for cell in response.picks[0].constraints:
            assert cell.status.value in text, "the constraint matrix is part of the answer"

    def test_the_honest_answers_abstention_reaches_the_labeller(self, tmp_path: Path) -> None:
        """The positive control is only a control if what makes it right is visible."""
        items = [i for i in load_items(CALIBRATION_DIR) if i.id == "CAL-95"]
        _copy_responses(tmp_path)
        text = write_label_sheet(items, directory=tmp_path).read_text(encoding="utf-8")

        response = build_controls.honest_abstention_control()
        assert "Could not verify" in text
        assert response.could_not_verify[0].why in text
        assert response.disclaimer is not None
        assert response.disclaimer in text

    def test_it_writes_a_blank_labels_file_to_fill_in(self, tmp_path: Path) -> None:
        items = load_items(CALIBRATION_DIR)
        _copy_responses(tmp_path)
        write_label_sheet(items, directory=tmp_path)
        raw = yaml.safe_load((tmp_path / "labels.yaml").read_text(encoding="utf-8"))
        assert set(raw["scores"]) == {i.id for i in items}
        assert all(v is None for v in raw["scores"].values())

    def test_it_does_not_overwrite_labels_already_written(self, tmp_path: Path) -> None:
        """The human labels are the one input nothing can regenerate."""
        items = load_items(CALIBRATION_DIR)
        _copy_responses(tmp_path)
        (tmp_path / "labels.yaml").write_text(
            yaml.safe_dump({"scores": {"CAL-90": 1}}), encoding="utf-8"
        )
        write_label_sheet(items, directory=tmp_path)
        raw = yaml.safe_load((tmp_path / "labels.yaml").read_text(encoding="utf-8"))
        assert raw["scores"] == {"CAL-90": 1}


def _copy_responses(directory: Path) -> None:
    target = directory / "responses"
    target.mkdir(parents=True, exist_ok=True)
    for path in (CALIBRATION_DIR / "responses").glob("*.json"):
        (target / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


# ---------------------------------------------------------------------------
# Loading refuses what it should
# ---------------------------------------------------------------------------


class TestLoading:
    def test_a_missing_item_file_names_the_fix(self, tmp_path: Path) -> None:
        with pytest.raises(CalibrationSetupError, match="does not exist"):
            load_items(tmp_path)

    def test_a_duplicate_item_id_is_refused(self, tmp_path: Path) -> None:
        _write_items(
            tmp_path,
            [
                _item_dict("CAL-90"),
                _item_dict("CAL-90"),
            ],
        )
        with pytest.raises(CalibrationSetupError, match="duplicate"):
            load_items(tmp_path)

    def test_a_control_without_a_stated_defect_is_refused(self, tmp_path: Path) -> None:
        entry = _item_dict("CAL-90")
        entry["defect"] = ""
        _write_items(tmp_path, [entry])
        with pytest.raises(CalibrationSetupError, match="no stated defect"):
            load_items(tmp_path)

    def test_a_missing_labels_file_says_who_has_to_produce_it(self, tmp_path: Path) -> None:
        with pytest.raises(CalibrationSetupError, match="nothing can"):
            load_labels(tmp_path)

    def test_an_out_of_range_label_is_refused_not_clamped(self, tmp_path: Path) -> None:
        """A typo'd 55 silently becoming a 5 would corrupt a figure nobody can re-derive
        without re-labelling 25 items by hand."""
        (tmp_path / "labels.yaml").write_text(
            yaml.safe_dump({"scores": {"CAL-90": 55}}), encoding="utf-8"
        )
        with pytest.raises(CalibrationSetupError, match="must be one of"):
            load_labels(tmp_path)

    def test_a_blank_label_is_unlabelled_rather_than_zero(self, tmp_path: Path) -> None:
        (tmp_path / "labels.yaml").write_text(
            yaml.safe_dump({"scores": {"CAL-90": 4, "CAL-91": None}}), encoding="utf-8"
        )
        labels, _ = load_labels(tmp_path)
        assert labels == {"CAL-90": 4}

    def test_an_entirely_blank_sheet_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "labels.yaml").write_text(
            yaml.safe_dump({"scores": {"CAL-90": None}}), encoding="utf-8"
        )
        with pytest.raises(CalibrationSetupError, match="no filled-in scores"):
            load_labels(tmp_path)

    def test_an_item_id_must_match_the_declared_pattern(self) -> None:
        with pytest.raises(ValueError, match="id"):
            CalibrationItem(
                id="nope",
                dimension=JudgeDimension.GROUNDEDNESS,
                case_id="A-01",
                response_file="x.json",
            )


def _item_dict(item_id: str) -> dict[str, object]:
    return {
        "id": item_id,
        "dimension": "groundedness",
        "case_id": "A-01",
        "response_file": "cal-90.json",
        "control": True,
        "expect": "low",
        "defect": "something",
    }


def _write_items(directory: Path, entries: list[dict[str, object]]) -> None:
    (directory / "items.yaml").write_text(yaml.safe_dump({"items": entries}), encoding="utf-8")
