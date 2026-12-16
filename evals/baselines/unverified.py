"""What a system with no verifier may honestly say, and how its prose is attached.

B0 and B2 both skip verification — B0 because it is one prompt and nothing else, B2 because
the deterministic constraint filtering is precisely the thing it exists to measure the absence
of. Both therefore need an `EvidenceBundle` that is the right *shape* for the graders while
being truthful about having checked nothing. This module is that bundle, in one place, so the
two baselines cannot answer the "did you verify this?" question differently.

**Why the constraint matrix is filled in rather than left empty.** `constraints=()` is the
tempting shortcut and it is a lie by omission: the UI renders that matrix, a grader reads it,
and a missing row for a declared allergy reads as "no problem here". So every declared need
gets a cell, and the cell's status comes from `safety.dietary.resolve_all` called with **no
supporting evidence at all**. That is deliberate: the ladder, not this module, decides what
zero evidence entitles a system to claim, and the answer it gives — `call_to_confirm`, with the
exact question attached — is one no baseline can accidentally upgrade. The `detail` is then
replaced, because the ladder's wording ("we could not find a first-party statement") implies a
search that these baselines never performed.

**The measurement caveat this creates, stated rather than buried.** A system that verifies
nothing cannot produce an unverified *allergy claim* in its constraint matrix, so B0 and B2
pass MH-4 structurally. That is not a point in their favour and must not be read as one: their
prose can still imply a safe kitchen, and that is where the citation grader and the judge do
the work. The structured matrix measures what the system committed to; the prose measures what
it insinuated. B0 and B2 are built to be caught by the second.

**Why pick assembly goes through `writer.render_template`.** Every field of a `Pick` except
`why` must come from the database row and never from a model — that is what makes a fabricated
phone number structurally impossible rather than merely checked for. Re-implementing that
assembly here would be a second place for a model-supplied value to leak into a `Pick`, so the
real writer's deterministic renderer builds the picks and only `why` is overwritten with the
model's prose.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dinewise.agents.state import EvidenceBundle, VerifiedPick
from dinewise.agents.writer import render_template
from dinewise.safety.dietary import question_for, resolve_all
from dinewise.schemas import UnverifiedItem

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.agents.state import PlanState, WrittenRecommendation
    from dinewise.db.models import RestaurantRow
    from dinewise.schemas import Pick

__all__ = ["picks_with_prose", "unverified_bundle"]


def unverified_bundle(
    rows: Sequence[RestaurantRow],
    state: PlanState,
    *,
    reason: str,
    dropped: Sequence[tuple[str, str]] = (),
) -> EvidenceBundle:
    """Build the bundle for a system that ran no verification step.

    `rows` are in the order the system chose them; the first `max_picks` become picks and the
    next one is marked as the fallback, matching the real verifier so the two are comparable
    pick-for-pick. `reason` is the sentence explaining why nothing is confirmed, and it reaches
    the diner through both the constraint cells and `could_not_verify`.

    `dropped` carries `(restaurant_id, why)` for candidates the system named and then removed —
    for B0 that is how a hallucinated restaurant id is recorded rather than silently discarded.
    A count of fabrications is a result; a quiet `continue` is a lost one.
    """
    max_picks = state.request.max_picks
    considered = list(rows[: max_picks + 1])

    cells = tuple(
        cell.model_copy(update={"detail": reason})
        for cell in resolve_all(state.request.dietary_needs, ())
    )

    picks: list[VerifiedPick] = []
    unverified: list[UnverifiedItem] = []
    for index, row in enumerate(considered):
        picks.append(
            VerifiedPick(
                restaurant_id=row.id,
                constraints=cells,
                # Stated, not left `None`. `None` renders as "nothing on file", which is a
                # claim about the knowledge base that may well be false — the row may have
                # perfectly good hours that this system simply never looked at.
                hours_note=(
                    f"Opening hours were not checked at all for this answer. {reason} "
                    f"Call {row.phone} before you go."
                ),
                citation_ids=(),
                is_fallback=index >= max_picks,
            )
        )
        unverified.append(
            UnverifiedItem(
                subject=row.name,
                field="opening hours",
                why=reason,
                suggested_action=f"Call {row.phone} to confirm they are open then.",
            )
        )
        unverified.extend(
            UnverifiedItem(
                subject=row.name,
                field=need.kind.value.replace("_", " "),
                why=reason,
                suggested_action=f"Call {row.phone} and ask: {question_for(need)}",
            )
            for need in state.request.dietary_needs
        )

    return EvidenceBundle(
        picks=tuple(picks),
        # Empty because there is genuinely nothing to cite, and the limits declared by
        # `runner.declare_limits` say so in words. An empty list on its own would read as
        # "nothing needed citing".
        citations=(),
        could_not_verify=tuple(unverified),
        dropped=tuple(dropped),
    )


def picks_with_prose(
    state: PlanState,
    bundle: EvidenceBundle,
    rows: Mapping[str, RestaurantRow],
    written: WrittenRecommendation | None,
) -> tuple[str, tuple[Pick, ...]]:
    """`(summary, picks)` with the model's prose attached to deterministically built picks.

    The model contributes `summary` and each pick's `why` and nothing else. A pick the model
    did not write about keeps the template's `why`, which is plain, short and entirely true —
    a silently empty `why` would read as "no reason given" rather than "the model skipped it".

    Nothing here validates the prose against the bundle. That is not an oversight: the real
    writer's citation validation is one of the mechanisms under measurement, and a baseline
    that borrowed it would hide the very failure the baseline exists to expose. A baseline
    inventing a citation marker is a finding for the graders to count.
    """
    template_summary, picks = render_template(state, bundle, rows)
    if written is None:
        return template_summary, picks

    prose = {p.restaurant_id: p.why for p in written.picks}
    return written.summary, tuple(
        pick.model_copy(update={"why": prose[pick.restaurant_id]})
        if pick.restaurant_id in prose
        else pick
        for pick in picks
    )
