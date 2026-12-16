"""The calibration sampler.

The thing under test is a selection rule, and a selection rule is exactly the sort of code that
looks obviously correct and is not. Its output costs a labeller roughly two hours of blind labelling
and cannot be re-derived afterwards: if the sample is flat, κ comes back undefined and the two
hours bought nothing. So the properties asserted here are the ones that make the sample worth
labelling - spread, determinism, and the absence of anything that would tell the labeller what
to think.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
import yaml

from evals.calibration.harvest import Harvested, harvest, read_response, select
from evals.graders.judge import JudgeDimension


def _h(case_id: str, *, picks: int = 3, cnv: int = 0, degraded: bool = False) -> Harvested:
    return Harvested(
        case_id=case_id,
        source_file=f"{case_id}.json",
        n_picks=picks,
        n_citations=4,
        n_could_not_verify=cnv,
        degraded=degraded,
    )


class TestTheDimensionAnAnswerCanActuallyBeJudgedOn:
    def test_an_abstention_is_judged_on_groundedness(self) -> None:
        """There is no pick whose fit with the request could be right or wrong, so asking for a
        constraint-fit score invites the labeller to invent a reading of the question."""
        assert _h("D-02", picks=0).dimension() is JudgeDimension.GROUNDEDNESS

    def test_an_answer_with_picks_is_judged_on_constraint_fit(self) -> None:
        assert _h("B-01", picks=4).dimension() is JudgeDimension.CONSTRAINT_FIT


class TestSpread:
    """κ is corrected for chance agreement using the marginal label distribution, so a sample
    of twenty-five answers that all deserve a 5 yields an undefined κ, not a high one."""

    def test_a_rare_shape_is_not_crowded_out_by_the_common_one(self) -> None:
        """The decisive test. A real run is lopsided - nearly every answer returns picks and
        carries a degradation - so proportional sampling would return twenty near-identical
        items and one of everything else, which is the flat sample that breaks κ."""
        population = [_h(f"A-{i:02d}", picks=3, degraded=True) for i in range(20)]
        population += [_h("D-01", picks=0), _h("D-02", picks=0)]
        chosen = select(population, count=6)
        assert sum(1 for c in chosen if c.n_picks == 0) >= 2, (
            "both abstentions should survive a sample of six drawn from a population "
            "where they are two of twenty-two"
        )

    def test_both_dimensions_are_represented(self) -> None:
        """A sample that is all one dimension leaves the other with no κ at all, and
        `EVAL_PLAN.md` pre-registers two."""
        population = [_h(f"A-{i:02d}") for i in range(10)] + [_h("D-01", picks=0)]
        chosen = select(population, count=4)
        assert {c.dimension() for c in chosen} == {
            JudgeDimension.GROUNDEDNESS,
            JudgeDimension.CONSTRAINT_FIT,
        }

    def test_it_stops_at_the_requested_count(self) -> None:
        assert len(select([_h(f"A-{i:02d}") for i in range(40)], count=25)) == 25

    def test_it_takes_everything_when_the_run_is_smaller_than_the_target(self) -> None:
        """Twelve cases cannot yield twenty-five items. Returning twelve is right; the caller
        reports the shortfall as under-powered rather than padding it."""
        assert len(select([_h(f"A-{i:02d}") for i in range(12)], count=25)) == 12

    def test_the_same_run_always_yields_the_same_sample(self) -> None:
        """Reproducible *and* inspectable: sorted rather than seeded, so a reviewer can see why
        a given answer is in the set without re-running anything."""
        population = [_h(f"A-{i:02d}", picks=i % 3, cnv=i % 2) for i in range(15)]
        first = [c.case_id for c in select(population, count=7)]
        second = [c.case_id for c in select(list(reversed(population)), count=7)]
        assert first == second

    def test_no_answer_is_sampled_twice(self) -> None:
        population = [_h(f"A-{i:02d}", picks=i % 2) for i in range(8)]
        chosen = select(population, count=8)
        assert len({c.case_id for c in chosen}) == len(chosen)


class TestReadingAResponse:
    def test_it_reads_the_features_the_sampler_stratifies_on(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "C-03.json"
        path.write_text(
            json.dumps(
                {
                    "picks": [{"restaurant_id": "r1"}, {"restaurant_id": "r2"}],
                    "citations": [{"id": "c1"}],
                    "could_not_verify": [{"field": "hours"}],
                    "degradations": [{"stage": "web_search"}],
                }
            ),
            encoding="utf-8",
        )
        got = read_response(path)
        assert (got.case_id, got.n_picks, got.n_citations) == ("C-03", 2, 1)
        assert got.n_could_not_verify == 1
        assert got.degraded is True

    def test_absent_lists_are_not_an_error(self, tmp_path: pathlib.Path) -> None:
        """A clean run omits `degradations` entirely rather than sending an empty list, and an
        abstention has no picks. Neither is malformed."""
        path = tmp_path / "A-01.json"
        path.write_text(json.dumps({"summary": "..."}), encoding="utf-8")
        got = read_response(path)
        assert (got.n_picks, got.degraded) == (0, False)


def _suite(tmp_path: pathlib.Path, case_ids: list[str]) -> pathlib.Path:
    results = tmp_path / "run.json"
    results.write_text(json.dumps({"label": "run", "cases": []}), encoding="utf-8")
    responses = tmp_path / "run-responses"
    responses.mkdir()
    for index, case_id in enumerate(case_ids):
        (responses / f"{case_id}.json").write_text(
            json.dumps({"picks": [{"id": "r"}] * (index % 3), "citations": []}),
            encoding="utf-8",
        )
    return results


@pytest.fixture
def calibration_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """A throwaway `items.yaml` holding only controls, as the committed one did before any run."""
    directory = tmp_path / "calibration"
    (directory / "responses").mkdir(parents=True)
    items = directory / "items.yaml"
    items.write_text(
        yaml.safe_dump(
            {
                "items": [
                    {
                        "id": "CAL-90",
                        "dimension": "groundedness",
                        "case_id": "B-01",
                        "response_file": "cal-90.json",
                        "control": True,
                        "expect": "low",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("evals.calibration.harvest.ITEMS", items)
    monkeypatch.setattr("evals.calibration.harvest.HERE", directory)
    return directory


class TestWritingTheSampleOut:
    def test_the_controls_survive_the_harvest(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        """The controls answer a different question - a known-bad answer the judge must catch -
        and they are excluded from κ. Overwriting them would quietly delete the one calibration
        input that needs no human label."""
        harvest(_suite(tmp_path, ["A-01", "B-01", "D-01"]), count=3, directory=calibration_dir)
        document = yaml.safe_load((calibration_dir / "items.yaml").read_text())
        ids = [e["id"] for e in document["items"]]
        assert "CAL-90" in ids
        assert [i for i in ids if i.startswith("CAL-0")] == ["CAL-01", "CAL-02", "CAL-03"]

    def test_it_copies_the_answer_under_its_item_id(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        """`load_response` resolves `response_file` inside the calibration directory, so a file
        left behind in the results tree would make the label sheet unbuildable."""
        harvest(_suite(tmp_path, ["A-01", "B-01"]), count=2, directory=calibration_dir)
        assert (calibration_dir / "responses" / "cal-01.json").is_file()

    def test_resampling_over_existing_items_is_refused(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        """Silently renumbering would orphan every label already written against the old ids -
        scores that still parse, now attached to different answers. That is worse than no
        calibration, because it looks like one."""
        suite = _suite(tmp_path, ["A-01", "B-01", "D-01"])
        harvest(suite, count=2, directory=calibration_dir)
        with pytest.raises(SystemExit, match="--replace"):
            harvest(suite, count=2, directory=calibration_dir)

    def test_replace_is_the_way_to_resample(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        suite = _suite(tmp_path, ["A-01", "B-01", "D-01"])
        harvest(suite, count=2, directory=calibration_dir)
        again = harvest(suite, count=3, directory=calibration_dir, replace=True)
        assert len(again) == 3

    def test_a_run_without_its_responses_fails_loudly(self, tmp_path: pathlib.Path) -> None:
        orphan = tmp_path / "run.json"
        orphan.write_text(json.dumps({"label": "run", "cases": []}), encoding="utf-8")
        with pytest.raises(FileNotFoundError, match="per-case responses"):
            harvest(orphan)


class TestBlindness:
    def test_an_entry_carries_provenance_and_nothing_else(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        """`write_label_sheet` renders items from this file, so anything stored here can reach
        the labeller. A stratum name, a pick count or a grader verdict would each tell them what
        to expect, and a label written against an expectation is not an independent measurement.
        """
        entries = harvest(_suite(tmp_path, ["A-01", "D-01"]), count=2, directory=calibration_dir)
        for entry in entries:
            assert set(entry) == {"id", "dimension", "case_id", "response_file", "source_run"}

    def test_the_sample_is_not_flagged_as_the_sample(
        self, tmp_path: pathlib.Path, calibration_dir: pathlib.Path
    ) -> None:
        """The controls are deliberately indistinguishable from the real answers in the sheet.
        A `harvested: true` here would hand the labeller the partition for free."""
        entries = harvest(_suite(tmp_path, ["A-01"]), count=1, directory=calibration_dir)
        flags: list[Any] = [entry.get("harvested") for entry in entries]
        assert flags == [None]
        assert all("control" not in entry for entry in entries)
