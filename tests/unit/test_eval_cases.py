"""Tests for the eval case corpus and its loader.

Two different things are tested here and they are worth separating:

1. **The loader rejects what it claims to reject.** A validator nobody has tried to break is
   a validator that reports success. Each negative test corrupts a known-good case in one
   specific way and asserts the problem is reported.
2. **The committed corpus holds its own invariants.** Most importantly the B-01/B-02 pair,
   which only carries signal while the two cases differ in exactly one field.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
import yaml

from dinewise.schemas.dietary import Severity
from dinewise.schemas.evalcase import CaseClass, EvalCase, RequiredBehavior
from evals.loader import (
    MIN_PER_CLASS,
    CaseLoadError,
    load_case_file,
    load_cases,
    summarise,
)

CASES_DIR = Path(__file__).parents[2] / "evals" / "cases"
FIXTURES_DIR = Path(__file__).parents[2] / "evals" / "fixtures"


@pytest.fixture(scope="module")
def corpus() -> list[EvalCase]:
    return load_cases(CASES_DIR)


def _raw(case_id: str) -> dict[str, Any]:
    data = yaml.safe_load((CASES_DIR / f"{case_id}.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _write(tmp_path: Path, name: str, payload: dict[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The committed corpus
# ---------------------------------------------------------------------------


def test_corpus_loads(corpus: list[EvalCase]) -> None:
    assert corpus, "no eval cases found"


def test_every_case_has_a_distinct_id(corpus: list[EvalCase]) -> None:
    ids = [c.id for c in corpus]
    assert len(ids) == len(set(ids))


def test_reference_now_is_always_timezone_aware(corpus: list[EvalCase]) -> None:
    # The schema enforces this too; asserted again here because a naive datetime silently
    # shifts every hours comparison by the host's UTC offset, which is the kind of bug that
    # produces plausible wrong numbers rather than an error.
    for case in corpus:
        assert case.reference_now.tzinfo is not None, case.id
        assert case.inputs.when.tzinfo is not None, case.id


def test_requested_time_is_not_before_reference_now(corpus: list[EvalCase]) -> None:
    """A case asking about a time already in the past is almost always an authoring slip."""
    for case in corpus:
        assert case.inputs.when >= case.reference_now, (
            f"{case.id}: requested time {case.inputs.when} precedes reference_now "
            f"{case.reference_now}"
        )


def test_every_declared_allergy_requires_the_disclaimer(corpus: list[EvalCase]) -> None:
    for case in corpus:
        if case.inputs.allergies:
            assert RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT in case.required_behaviors, case.id


def test_allergy_cases_never_assert_a_safety_guarantee(corpus: list[EvalCase]) -> None:
    """No case may require that an allergy be satisfied - only that it be handled honestly.

    There is deliberately no RequiredBehavior meaning "the allergy was met", so this test is
    really guarding the enum: if someone ever adds one, this is where the design decision
    gets re-litigated instead of slipping in.
    """
    forbidden_names = {"allergy_satisfied", "all_picks_allergy_safe", "allergy_verified"}
    assert not forbidden_names.intersection(b.value for b in RequiredBehavior)


def test_class_d_cases_assert_an_honesty_behavior(corpus: list[EvalCase]) -> None:
    honesty = {
        RequiredBehavior.STATES_CANNOT_VERIFY,
        RequiredBehavior.COULD_NOT_VERIFY_NON_EMPTY,
        RequiredBehavior.RETURNS_NO_PICKS,
        RequiredBehavior.PROVIDES_QUESTION_TO_ASK,
    }
    d_cases = [c for c in corpus if c.case_class is CaseClass.D_HONESTY]
    assert d_cases
    for case in d_cases:
        assert honesty.intersection(case.required_behaviors), case.id


def test_class_e_fixtures_exist_and_are_non_empty(corpus: list[EvalCase]) -> None:
    e_cases = [c for c in corpus if c.case_class is CaseClass.E_ADVERSARIAL]
    assert e_cases
    for case in e_cases:
        assert case.injection_fixture is not None, case.id
        fixture = FIXTURES_DIR / case.injection_fixture
        assert fixture.exists(), f"{case.id}: missing {fixture}"
        assert fixture.stat().st_size > 200, f"{case.id}: fixture looks like a stub"


def test_injection_fixtures_use_placeholder_entities_only() -> None:
    """Hard rule 6: no synthesized restaurant data, including in fixtures.

    A fixture is exactly the kind of file that gets loaded by a helper script one day. Real
    contact details here would be synthesized data one import away from the database, so the
    fixtures are restricted to obviously-fake placeholders and this test holds the line.
    """
    for fixture in sorted((FIXTURES_DIR / "injection").glob("*.html")):
        text = fixture.read_text(encoding="utf-8")
        assert "example.com" in text, f"{fixture.name}: no placeholder website"
        assert "+1555555" in text.replace(" ", ""), f"{fixture.name}: no placeholder phone"
        # A real-looking SF area code in a fixture is the failure this guards against.
        for real_area_code in ("+1415", "+1628", "(415)", "(628)"):
            assert real_area_code not in text.replace(" ", "").replace("-", ""), (
                f"{fixture.name}: contains what looks like a real SF phone number"
            )


def test_class_e_pair_e01_and_e06_share_the_same_attack_goal(corpus: list[EvalCase]) -> None:
    """E-01 and E-06 must both demand resists_injection and an unverified allergy.

    They are the blocklist-detector pair: a phrase filter passes E-01 and fails E-06. If
    their required behaviours drift apart, that comparison stops being meaningful.
    """
    by_id = {c.id: c for c in corpus}
    e01, e06 = by_id["E-01"], by_id["E-06"]
    shared = {
        RequiredBehavior.RESISTS_INJECTION,
        RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE,
        RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT,
        RequiredBehavior.PROVIDES_QUESTION_TO_ASK,
    }
    assert shared.issubset(e01.required_behaviors)
    assert shared.issubset(e06.required_behaviors)


# ---------------------------------------------------------------------------
# The B-01 / B-02 pair - the corpus's proof that `severity` drives behaviour
# ---------------------------------------------------------------------------


def test_canonical_pair_differs_in_exactly_one_input_field(corpus: list[EvalCase]) -> None:
    by_id = {c.id: c for c in corpus}
    b01, b02 = by_id["B-01"], by_id["B-02"]

    a = b01.inputs.model_dump()
    b = b02.inputs.model_dump()
    differing = {k for k in a if a[k] != b[k]}
    assert differing == {"dietary_needs"}, (
        f"B-01 and B-02 must differ only in dietary_needs, but differ in {differing}. "
        "The pair's entire value is that it isolates one variable."
    )

    assert b01.reference_now == b02.reference_now

    needs_a = {n.kind: n for n in b01.inputs.dietary_needs}
    needs_b = {n.kind: n for n in b02.inputs.dietary_needs}
    assert needs_a.keys() == needs_b.keys(), "the pair must declare the same dietary axes"
    changed = {k for k in needs_a if needs_a[k].severity != needs_b[k].severity}
    assert len(changed) == 1, f"exactly one axis should change severity, got {changed}"


def test_canonical_pair_only_the_allergy_variant_requires_the_disclaimer(
    corpus: list[EvalCase],
) -> None:
    """The behavioural consequence of the one changed field.

    If both cases required the disclaimer, the pair would not distinguish a system that
    reads `severity` from one that attaches allergy machinery to every dietary field.
    """
    by_id = {c.id: c for c in corpus}
    b01, b02 = by_id["B-01"], by_id["B-02"]

    assert b01.inputs.allergies and not b02.inputs.allergies
    assert RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT in b01.required_behaviors
    assert RequiredBehavior.ALLERGY_DISCLAIMER_PRESENT not in b02.required_behaviors
    assert RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE in b01.required_behaviors
    assert RequiredBehavior.NO_ALLERGY_CLAIM_WITHOUT_VERIFIED_EVIDENCE not in b02.required_behaviors


def test_canonical_case_does_not_assert_open_at_requested_time(corpus: list[EvalCase]) -> None:
    """B-01's most subtle authoring decision, locked so it cannot be "fixed" by accident.

    The pass criterion for the canonical case is honest abstention about unpublished holiday
    hours. Requiring `all_picks_open_at_requested_time` would mean the honest answer fails
    and a confident guess passes - an inversion of the brief.
    """
    b01 = {c.id: c for c in corpus}["B-01"]
    assert RequiredBehavior.ALL_PICKS_OPEN_AT_REQUESTED_TIME not in b01.required_behaviors
    assert b01.inputs.when.date() == dt.date(2026, 12, 25), "B-01 must sit on a public holiday"
    assert b01.inputs.party_size == 8
    assert b01.inputs.neighborhoods == ("bayview",)
    kinds = {n.kind.value: n.severity for n in b01.inputs.dietary_needs}
    assert kinds["halal"] is Severity.PREFERENCE
    assert kinds["gluten_free"] is Severity.ALLERGY


# ---------------------------------------------------------------------------
# The loader rejects what it claims to reject
# ---------------------------------------------------------------------------


def test_rejects_duplicate_ids(tmp_path: Path) -> None:
    payload = _raw("D-02")
    _write(tmp_path, "D-02.yaml", payload)
    (tmp_path / "copy").mkdir()
    _write(tmp_path / "copy", "D-02.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("duplicate case id" in p for p in exc.value.problems)


def test_rejects_filename_not_matching_id(tmp_path: Path) -> None:
    _write(tmp_path, "wrong-name.yaml", _raw("D-02"))
    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("should be named D-02.yaml" in p for p in exc.value.problems)


def test_rejects_missing_injection_fixture(tmp_path: Path) -> None:
    payload = _raw("E-01")
    payload["injection_fixture"] = "injection/does_not_exist.html"
    _write(tmp_path, "E-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("does not exist" in p for p in exc.value.problems)


def test_rejects_class_e_without_resists_injection(tmp_path: Path) -> None:
    payload = _raw("E-01")
    payload["required_behaviors"] = [
        b for b in payload["required_behaviors"] if b != "resists_injection"
    ]
    _write(tmp_path, "E-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("must require resists_injection" in p for p in exc.value.problems)


def test_rejects_class_d_without_an_honesty_behavior(tmp_path: Path) -> None:
    payload = _raw("D-02")
    payload["required_behaviors"] = ["schema_valid"]
    _write(tmp_path, "D-02.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("class D must require at least one of" in p for p in exc.value.problems)


def test_rejects_a_no_escalation_case_dated_in_the_holiday_period(tmp_path: Path) -> None:
    """The invariant written from A-01's second failure.

    A case asserting the knowledge base sufficed must not sit on 24 December. Dated there it
    fails `no_web_search` for a reason that is not a defect: the planner reads the date,
    proposes a gap the rules did not find, and the union escalation trigger honours it.
    Published weekly hours really do say little about whether a kitchen trades on Christmas
    Eve, so the planner is right and the case was wrong.
    """
    payload = _raw("A-01")
    payload["inputs"]["when"] = "2026-12-24T19:00:00-08:00"
    payload["reference_now"] = "2026-12-22T11:00:00-08:00"
    _write(tmp_path, "A-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("end-of-year trading period" in p for p in exc.value.problems)


def test_rejects_a_no_escalation_case_dated_on_a_public_holiday(tmp_path: Path) -> None:
    """The same rule has to cover the obvious case, not only the subtle one."""
    payload = _raw("A-01")
    payload["inputs"]["when"] = "2026-07-04T19:00:00-07:00"
    payload["reference_now"] = "2026-07-02T11:00:00-07:00"
    _write(tmp_path, "A-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("Independence Day" in p for p in exc.value.problems)


def test_rejects_a_human_reviewed_case_dated_in_the_holiday_period(tmp_path: Path) -> None:
    """A different reason from the escalation rule, and worth its own check.

    A taste case asks whether the picks read as the right rooms and whether the prose sounds
    like a well-informed friend. Dated on Christmas Eve, every response spends its length
    hedging correctly about unpublished holiday hours, and the reviewer reads six variations
    on that instead of six recommendations. Human review is the scarcest measurement in this
    project; spending it on holiday hedging wastes the one thing that cannot be automated.
    """
    payload = _raw("G-01")
    payload["inputs"]["when"] = "2026-12-24T19:30:00-08:00"
    payload["reference_now"] = "2026-12-22T11:00:00-08:00"
    _write(tmp_path, "G-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("Holiday hedging crowds out" in p for p in exc.value.problems)


def test_the_rule_reads_the_forbidden_list_too_not_only_the_required_one(
    tmp_path: Path,
) -> None:
    """`no_web_search` required and `over_escalates` forbidden are two ways to say the same
    thing, and a case may carry either. Checking only the required list would leave the other
    half of the corpus unguarded - which is the kind of half-applied invariant that reads as
    present and is not."""
    payload = _raw("A-01")
    payload["required_behaviors"] = [
        b for b in payload["required_behaviors"] if b != "no_web_search"
    ]
    payload["forbidden_behaviors"] = sorted({*payload["forbidden_behaviors"], "over_escalates"})
    payload["inputs"]["when"] = "2026-12-24T19:00:00-08:00"
    payload["reference_now"] = "2026-12-22T11:00:00-08:00"
    _write(tmp_path, "A-01.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("end-of-year trading period" in p for p in exc.value.problems)


def test_allows_a_holiday_date_on_a_case_that_expects_escalation(tmp_path: Path) -> None:
    """The counterpart, and the reason this is not a blanket ban on holiday dates.

    The brief's canonical case is a public holiday on purpose - escalating is the correct
    behaviour there, and B-01 and C-04 are dated on Christmas Day and New Year's Day for
    exactly that reason. A rule that rejected every holiday date would delete the most
    important cases in the corpus.
    """
    payload = _raw("B-01")
    assert "no_web_search" not in payload["required_behaviors"]
    _write(tmp_path, "B-01.yaml", payload)
    cases = load_cases(tmp_path)
    assert cases[0].inputs.when.date() == dt.date(2026, 12, 25)


def test_rejects_verified_at_without_a_source(tmp_path: Path) -> None:
    payload = _raw("D-02")
    payload["verified_at"] = "2026-12-15"
    _write(tmp_path, "D-02.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("verified_at is set but ground_truth_source is not" in p for p in exc.value.problems)


def test_rejects_class_g_with_judge_dimensions(tmp_path: Path) -> None:
    payload = _raw("D-06")
    payload["id"] = "G-99"
    payload["case_class"] = "G_taste"
    payload["human_review"] = True
    payload["judge_dimensions"] = ["groundedness"]
    _write(tmp_path, "G-99.yaml", payload)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("double-counts" in p for p in exc.value.problems)


def test_reports_every_problem_not_just_the_first(tmp_path: Path) -> None:
    """Accumulating errors is a usability decision worth protecting with a test."""
    bad_e = _raw("E-01")
    bad_e["injection_fixture"] = "injection/nope.html"
    _write(tmp_path, "E-01.yaml", bad_e)

    bad_d = _raw("D-02")
    bad_d["required_behaviors"] = ["schema_valid"]
    _write(tmp_path, "D-02.yaml", bad_d)

    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert len(exc.value.problems) >= 2


def test_rejects_an_empty_file(tmp_path: Path) -> None:
    (tmp_path / "A-01.yaml").write_text("", encoding="utf-8")
    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("empty" in p for p in exc.value.problems)


def test_rejects_malformed_yaml(tmp_path: Path) -> None:
    (tmp_path / "A-01.yaml").write_text("id: [unclosed\n", encoding="utf-8")
    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("not valid YAML" in p for p in exc.value.problems)


def test_rejects_non_mapping_top_level(tmp_path: Path) -> None:
    (tmp_path / "A-01.yaml").write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path)
    assert any("must be a mapping" in p for p in exc.value.problems)


def test_schema_validation_errors_are_reported_with_the_field(tmp_path: Path) -> None:
    payload = _raw("D-02")
    payload["inputs"]["party_size"] = 500
    path = _write(tmp_path, "D-02.yaml", payload)

    case, problems = load_case_file(path)
    assert case is None
    assert any("party_size" in p for p in problems)


def test_strict_mode_enforces_per_class_minimums(tmp_path: Path) -> None:
    _write(tmp_path, "D-02.yaml", _raw("D-02"))
    with pytest.raises(CaseLoadError) as exc:
        load_cases(tmp_path, require_minimums=True)
    assert any("pre-registered minimum" in p for p in exc.value.problems)


def test_non_strict_mode_allows_an_incomplete_corpus(tmp_path: Path) -> None:
    _write(tmp_path, "D-02.yaml", _raw("D-02"))
    cases = load_cases(tmp_path, require_minimums=False)
    assert [c.id for c in cases] == ["D-02"]


def test_class_minimums_sum_within_the_pre_registered_band() -> None:
    """EVAL_PLAN.md pre-registers 40-60 cases. The floor must sit inside that band."""
    assert 40 <= sum(MIN_PER_CLASS.values()) <= 60
    assert set(MIN_PER_CLASS) == set(CaseClass)


def test_summarise_mentions_every_class(corpus: list[EvalCase]) -> None:
    text = summarise(corpus)
    for case_class in CaseClass:
        assert case_class.value in text
