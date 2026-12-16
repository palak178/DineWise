"""Draw the calibration sample from a real eval run.

`items.yaml` has carried the six planted controls and a note saying the sample items were "NOT
YET PRESENT: no eval has been run". That is no longer true, and this script is what closes the
gap: it copies real answers out of a run's response dump into `responses/` and appends an entry
for each, so `make judge-calibration-prepare` can write a label sheet over 25 real answers
rather than six planted ones.

**Why the selection rule is the interesting part.** Cohen's κ corrects for agreement by chance,
and the correction is computed from the *marginal distribution of the labels*. A sample where
every answer deserves a 5 therefore does not produce a high κ - it produces an undefined or
near-zero one, because a labeller and a judge who both say 5 to everything agree no more than
two constant functions do. `cohens_kappa` already reports that honestly instead of hiding it
(`kappa_undefined_why`), which means an unstratified sample does not fail quietly; it fails
loudly, after Palak has spent two hours labelling it. So spread is not a nicety here, it is the
difference between a calibration and a wasted afternoon.

Spread is pursued through *observable* properties of each answer - whether it returned picks at
all, how many citations it carries, whether it degraded, how much it declined to verify - and
explicitly **not** through the deterministic graders' verdict. Sampling by pass/fail would be a
subtler mistake than it looks: the graders are an instrument being validated elsewhere in this
same suite, and selecting the human's workload with it would make the two measurements
dependent, so κ would partly describe the graders rather than the judge. Three of the twelve
defects found so far were in the graders, which is reason enough not to lean on them here.

**Blindness is a property of what gets written, not an instruction.** Entries carry provenance
only - which run, which case, which file. Nothing records why an answer was chosen, what
stratum it filled, or how it fared, because `write_label_sheet` renders items from this file
and anything stored here can reach the labeller's eye. The controls are deliberately
indistinguishable from the sample for the same reason, so a `harvested: true` flag is not added
either.

Run with `python -m evals.calibration.harvest --results evals/results/<label>.json`; it prints
what it took and refuses to overwrite an existing sample unless asked.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
from collections.abc import Mapping, Sequence
from typing import Any, Final

import yaml
from pydantic import BaseModel

from evals.graders.calibration import TARGET_ITEMS
from evals.graders.judge import JudgeDimension

HERE: Final = pathlib.Path(__file__).parent
RESPONSES: Final = HERE / "responses"
ITEMS: Final = HERE / "items.yaml"

#: Sample ids. Controls own `CAL-9x`, so the sample takes `CAL-01` upward and the two cannot
#: collide however large either grows.
_ID_FORMAT: Final = "CAL-{:02d}"

#: An answer with no picks cannot be scored for constraint fit: there is no pick whose fit with
#: the request could be right or wrong, and a labeller asked to score one anyway will either
#: invent a reading or score the abstention's prose, which is groundedness wearing the wrong
#: label. Abstentions are therefore routed to groundedness - where they are, in fact, the most
#: informative items in the set, because an honest "I could not verify this" is exactly the
#: thing a judge most often mis-scores.
_NO_PICKS_DIMENSION: Final = JudgeDimension.GROUNDEDNESS


class Harvested(BaseModel):
    """One response, with the observable features the sampler stratifies on."""

    case_id: str
    source_file: str
    n_picks: int
    n_citations: int
    n_could_not_verify: int
    degraded: bool

    @property
    def stratum(self) -> tuple[bool, bool, bool]:
        """The coarse shape of this answer, as a labeller would experience it.

        Three binary axes rather than a finer grid, because 25 items across more strata leaves
        cells with one member and a sample that is spread in name only.

        `has_picks` separates recommendation from abstention, which are different judging
        tasks. `hedged` - did the answer decline to verify anything - separates a confident
        answer from a careful one, and those are the two ends of the honesty-calibration axis
        the judge is worst at. `degraded` separates answers written with live evidence from
        answers written off the stored snapshot alone, which is the distinction most likely to
        move a groundedness score.
        """
        return (self.n_picks > 0, self.n_could_not_verify > 0, self.degraded)

    def dimension(self) -> JudgeDimension:
        if self.n_picks == 0:
            return _NO_PICKS_DIMENSION
        return JudgeDimension.CONSTRAINT_FIT


def read_response(path: pathlib.Path) -> Harvested:
    payload: Mapping[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    degradations = payload.get("degradations") or []
    return Harvested(
        case_id=path.stem,
        source_file=path.name,
        n_picks=len(payload.get("picks") or []),
        n_citations=len(payload.get("citations") or []),
        n_could_not_verify=len(payload.get("could_not_verify") or []),
        degraded=bool(degradations),
    )


def select(
    candidates: Sequence[Harvested], *, count: int = TARGET_ITEMS
) -> tuple[Harvested, ...]:
    """Pick `count` answers spread across strata and both dimensions.

    Round-robin over strata rather than proportional allocation. Proportional sampling
    reproduces the run's own shape, and the run's shape is lopsided - most answers return picks
    and most carry a degradation - so proportional would hand back 25 near-identical items and
    the flat marginals that make κ undefined. Round-robin deliberately over-represents the rare
    shapes, which is the correct bias when the quantity being estimated is agreement across the
    range rather than the population mean of anything.

    Ordering within a stratum is by case id, so the same run always yields the same sample. A
    random seed would be reproducible too, but a sorted order is reproducible *and* inspectable:
    a reviewer can see why a given answer is in the set without re-running anything.
    """
    buckets: dict[tuple[bool, bool, bool], list[Harvested]] = {}
    for item in sorted(candidates, key=lambda h: h.case_id):
        buckets.setdefault(item.stratum, []).append(item)

    chosen: list[Harvested] = []
    while len(chosen) < count and any(buckets.values()):
        for key in sorted(buckets, key=lambda k: (not k[0], not k[1], not k[2])):
            if len(chosen) >= count:
                break
            if buckets[key]:
                chosen.append(buckets[key].pop(0))
    return tuple(chosen)


def _entry(item: Harvested, item_id: str, *, source_run: str) -> dict[str, Any]:
    """The YAML entry. Provenance only - see the module docstring on blindness."""
    return {
        "id": item_id,
        "dimension": item.dimension().value,
        "case_id": item.case_id,
        "response_file": f"{item_id.lower()}.json",
        "source_run": source_run,
    }


def harvest(
    results_path: pathlib.Path,
    *,
    count: int = TARGET_ITEMS,
    directory: pathlib.Path = HERE,
    replace: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Copy the selected answers into `responses/` and append entries to `items.yaml`."""
    suite = json.loads(results_path.read_text(encoding="utf-8"))
    label = str(suite.get("label") or results_path.stem)
    response_dir = results_path.with_name(f"{results_path.stem}-responses")
    if not response_dir.is_dir():
        raise FileNotFoundError(
            f"{response_dir} does not exist; the run must have been written with its "
            "per-case responses for there to be anything to harvest"
        )

    candidates = [read_response(p) for p in sorted(response_dir.glob("*.json"))]
    if not candidates:
        raise FileNotFoundError(f"no response files in {response_dir}")

    document = yaml.safe_load(ITEMS.read_text(encoding="utf-8")) or {}
    existing = list(document.get("items") or [])
    kept = [e for e in existing if str(e.get("id", "")).startswith("CAL-9")]
    if len(kept) != len(existing) and not replace:
        raise SystemExit(
            f"{ITEMS} already holds {len(existing) - len(kept)} sample item(s). "
            "Re-run with --replace to discard them and sample this run instead; note that "
            "doing so invalidates any labels already written against the old ids."
        )

    selected = select(candidates, count=count)
    out_dir = directory / "responses"
    out_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for index, item in enumerate(selected, start=1):
        item_id = _ID_FORMAT.format(index)
        shutil.copyfile(response_dir / item.source_file, out_dir / f"{item_id.lower()}.json")
        entries.append(_entry(item, item_id, source_run=label))

    document["items"] = [*entries, *kept]
    ITEMS.write_text(
        yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=96),
        encoding="utf-8",
    )
    return tuple(entries)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True, type=pathlib.Path)
    parser.add_argument("--count", type=int, default=TARGET_ITEMS)
    parser.add_argument(
        "--replace",
        action="store_true",
        help="discard existing sample items; invalidates labels written against them",
    )
    args = parser.parse_args(argv)

    entries = harvest(args.results, count=args.count, replace=args.replace)
    by_dimension: dict[str, int] = {}
    for entry in entries:
        by_dimension[entry["dimension"]] = by_dimension.get(entry["dimension"], 0) + 1
    print(f"harvested {len(entries)} item(s) from {args.results}")
    for name, n in sorted(by_dimension.items()):
        print(f"  {name}: {n}")
    if len(entries) < TARGET_ITEMS:
        print(
            f"NOTE: {len(entries)} < the pre-registered {TARGET_ITEMS}. `make "
            "judge-calibration` will report this as under-powered rather than print a "
            "confident figure over too few items."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
