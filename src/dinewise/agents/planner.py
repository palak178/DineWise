"""Node 1: questionnaire → search strategy.

**Is an LLM justified here?** Worth asking honestly, because most of this node's output is
derivable: requested neighborhoods become searched neighborhoods, requested cuisines become
searched cuisines. A reviewer is right to ask what the model adds.

Three things, and they are the only three:

1. **Free text into structured search.** "somewhere we can all sit together, it's my
   brother's send-off" has to become style tags, an occasion, and keywords. That is a
   language problem.
2. **Vocabulary mapping.** A diner types "Szechuan"; the data says `chinese`. A diner types
   "small plates"; the vocabulary has `shareable`. Alias tables handle the common cases and
   miss the long tail, which is exactly where a model earns its cost.
3. **Gaps the rules do not know about.** The code-computed gap list covers thin coverage,
   missing hours, holidays and unverified allergies. It cannot know that a request for a
   tasting menu is unanswerable because the schema has no such field.

**What the model is not allowed to decide.** Dietary needs are not among its output fields at
all. They are copied from the request by code, because a planner that drops an allergy would
remove the constraint the whole safety design exists to serve, and nothing downstream could
tell that apart from "no allergy was declared". Neighborhoods are validated as a subset of
what was requested. A plan is a search strategy, never a relaxation of the request.

**When the model fails**, `deterministic_plan` produces a plan from the form alone. It is
worse - no free-text understanding, no alias mapping beyond the table - but it is a working
answer, and the degradation is recorded and surfaced.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from dinewise.agents.state import (
    NodeName,
    PlanState,
    RetrievalPlan,
    validate_against_request,
)
from dinewise.llm.prompts import system_message
from dinewise.llm.router import Step
from dinewise.llm.structured import StructuredOutputError, complete_structured
from dinewise.neighborhoods import load_neighborhood_config
from dinewise.retrieval.search import SearchSpec
from dinewise.schemas import ANYWHERE, Degradation, PlanRequest

if TYPE_CHECKING:
    from collections.abc import Mapping

    from dinewise.agents.state import RunDeps
    from dinewise.neighborhoods import NeighborhoodConfig

logger = logging.getLogger(__name__)

__all__ = ["coverage_table", "deterministic_plan", "plan_node", "spec_from_plan"]

#: Free text longer than this is truncated before it reaches the model. A questionnaire field
#: is not a channel for a thousand-word story, and an unbounded user string in a prompt is
#: both a cost problem and the easiest place to attempt an injection.
MAX_FREE_TEXT = 500

# No style-enum-to-tag mapping table: `DiningStyle`'s values *are* the style tags, and
# `config/neighborhoods.yaml` lists them plus four the questionnaire does not offer
# (`good_for_groups`, `counter_service`, `outdoor_seating`, `late_night`). A translation
# table between two identical vocabularies is a typo surface with no upside - instead
# `test_every_dining_style_is_a_real_style_tag` asserts they stay aligned, so a new enum
# member with no matching tag fails a test rather than silently matching nothing.


def _requested_slugs(
    request: PlanRequest, config: NeighborhoodConfig
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The neighborhoods to search, resolving the `anywhere` sentinel.

    Returns `(slugs, unrecognised)`. `anywhere` expands to every configured slug rather than to
    "no filter", so the search is explicitly scoped to what the knowledge base actually covers.
    An unscoped query would return the same rows and then describe itself in the trace as
    having searched all of San Francisco, which is not true and is exactly the kind of
    overclaim this product is built to avoid.

    Display names are accepted as well as slugs. The UI builds its multiselect from the same
    YAML and was returning `name`, so a user choosing "Hayes Valley" sent a string that matched
    no slug, every entry was dropped, and the `or config.slugs` fallback below quietly widened
    the search to the whole city - the user asked for one neighborhood and silently got five.
    Normalising here fixes it for every client rather than only for ours.

    What is returned unrecognised is the caller's problem to *report*. Swallowing it is how the
    widening went unnoticed in the first place.
    """
    asked = tuple(n.strip() for n in request.neighborhoods if n.strip())
    if not asked or any(n.lower() == ANYWHERE for n in asked):
        return config.slugs, ()

    known = {slug.lower(): slug for slug in config.slugs}
    known.update({config.display_name(slug).lower(): slug for slug in config.slugs})

    resolved: list[str] = []
    unrecognised: list[str] = []
    for name in asked:
        slug = known.get(name.lower())
        if slug is None:
            unrecognised.append(name)
        elif slug not in resolved:
            resolved.append(slug)
    if not resolved:
        return config.slugs, tuple(unrecognised)
    return tuple(resolved), tuple(unrecognised)


def coverage_table(session_counts: Mapping[str, int], config: NeighborhoodConfig) -> str:
    """The coverage table the planner is shown, as compact text.

    Given to the model because a planner that does not know Bayview holds six rows will plan
    the same search it would for the Mission's forty, and then be surprised. Honesty about
    our own coverage is an input to planning, not only an output of it.
    """
    lines = []
    for slug in config.slugs:
        count = session_counts.get(slug, 0)
        neighborhood = config.by_slug(slug)
        intent = (neighborhood.tier_intent if neighborhood else None) or "deep"
        lines.append(f"- {slug}: {count} restaurants, covered {intent}")
    return "\n".join(lines)


def deterministic_plan(request: PlanRequest, config: NeighborhoodConfig) -> RetrievalPlan:
    """A plan from the form alone, with no model involved.

    Used when the planner model fails, and as the baseline the model's plan is checked
    against. Deliberately conservative: it maps what is unambiguous and leaves everything
    requiring interpretation empty, because an empty field widens the search while a wrong
    one narrows it to nothing.
    """
    cuisines = tuple(config.cuisine_aliases.get(c.lower(), c.lower()) for c in request.cuisines)
    style_tags = tuple(dict.fromkeys(style.value for style in request.styles))
    in_vocabulary = tuple(t for t in style_tags if t in config.style_vocabulary)
    slugs, _unrecognised = _requested_slugs(request, config)
    return RetrievalPlan(
        neighborhoods=slugs,
        cuisines=cuisines,
        style_tags=in_vocabulary,
        free_text=None,
        occasion=None,
        suspected_gaps=(),
        reasoning="Deterministic plan derived from the questionnaire without a model call.",
    )


def spec_from_plan(plan: RetrievalPlan, request: PlanRequest, *, limit: int = 20) -> SearchSpec:
    """Turn a plan into the retriever's input.

    The join point where the model's advice and the diner's requirements meet, and the place
    where the requirements win. `needs` and the budget bounds come from `request`; nothing
    the planner returned can touch them.
    """
    return SearchSpec(
        neighborhoods=plan.neighborhoods,
        cuisines=plan.cuisines,
        style_tags=plan.style_tags,
        min_price_band=int(request.budget_min),
        max_price_band=int(request.budget_max),
        party_size=request.party_size,
        needs=request.dietary_needs,
        when=request.when,
        free_text=plan.free_text,
        occasion=plan.occasion,
        limit=limit,
        # `max_picks` picks plus the one fallback - the same arithmetic
        # `agents/verifier.py` uses to slice `kept`. Taken from the request, never from the
        # plan: how many restaurants the diner asked for is a requirement, not advice.
        recommendable=request.max_picks + 1,
    )


def _request_brief(request: PlanRequest, config: NeighborhoodConfig, coverage: str) -> str:
    """The user message. Structured as labelled sections rather than prose.

    Dietary needs are included as read-only context - the model needs to know a coeliac diner
    is at the table to suggest useful gaps - but they are not output fields, so there is no
    path by which the model's answer can alter them.
    """
    notes = (request.style_notes or "").strip()[:MAX_FREE_TEXT]
    needs = (
        ", ".join(f"{n.kind.value} ({n.severity.value})" for n in request.dietary_needs)
        or "none declared"
    )
    lines = [
        "## Request",
        f"- neighborhoods asked for: {list(request.neighborhoods) or ['anywhere']}",
        f"- party size: {request.party_size}",
        f"- cuisines asked for: {list(request.cuisines) or ['no preference']}",
        f"- budget: band {int(request.budget_min)} to {int(request.budget_max)} (1=$ … 4=$$$$)",
        f"- styles: {[s.value for s in request.styles] or ['none']}",
        f"- when: {request.when:%A %d %B %Y at %H:%M} ({request.when.isoformat()})",
        f"- dietary needs at the table (context only, NOT an output field): {needs}",
    ]
    if notes:
        # Quoted and labelled as the diner's words. The planner has no tools and no authority
        # over any hard constraint, so this is the lowest-value injection target in the
        # system - but labelling untrusted input is a habit worth keeping uniform.
        lines.append(f'- free-text notes from the diner (their words): "{notes}"')
    lines += [
        "",
        "## Knowledge base coverage",
        coverage,
        "",
        "## Controlled vocabularies",
        f"- neighborhood slugs: {list(config.slugs)}",
        f"- cuisine tags: {sorted(set(config.cuisine_aliases.values()))}",
        f"- style tags: {list(config.style_vocabulary)}",
    ]
    return "\n".join(lines)


async def plan_node(state: PlanState, deps: RunDeps) -> PlanState:
    """Produce a `RetrievalPlan` and the `SearchSpec` derived from it."""
    recorder = deps.recorder
    config = load_neighborhood_config()
    counts = await _kb_counts(deps)
    fallback = deterministic_plan(state.request, config)

    _slugs, unrecognised = _requested_slugs(state.request, config)
    if unrecognised:
        # Said out loud rather than dropped. A name we do not know used to be discarded, and
        # when that emptied the list the search silently widened to the whole city - so a
        # request for one neighborhood was answered with five and nothing said so. If a diner
        # asked for somewhere we do not cover, that is the most important fact in the answer.
        recorder.degradation(
            stage=NodeName.PLANNER.value,
            what_failed=f"not in the knowledge base: {', '.join(unrecognised)}",
            consequence=(
                f"Searched {', '.join(_slugs)} instead. The knowledge base covers five San "
                "Francisco neighborhoods and nothing outside them."
            ),
            node=NodeName.PLANNER.value,
        )
        state = state.with_degradation(
            Degradation(
                stage=NodeName.PLANNER.value,
                what_failed=f"no coverage for: {', '.join(unrecognised)}",
                consequence=f"Searched {', '.join(_slugs)} instead.",
                occurred_at=deps.now,
            )
        )

    with recorder.step("plan", node=NodeName.PLANNER.value):
        messages = [
            system_message("planner"),
            {
                "role": "user",
                "content": _request_brief(state.request, config, coverage_table(counts, config)),
            },
        ]
        try:
            plan = await complete_structured(
                deps.router, Step.PLANNER, RetrievalPlan, messages, recorder=recorder
            )
        except StructuredOutputError as exc:
            logger.warning("planner failed (%s); using the deterministic plan", exc)
            recorder.degradation(
                stage=NodeName.PLANNER.value,
                what_failed=f"planner model did not return a usable plan: {exc}",
                consequence=(
                    "Searched using the questionnaire answers alone. Free-text notes were "
                    "not interpreted, so the shortlist may be less tailored than usual."
                ),
                node=NodeName.PLANNER.value,
            )
            state = state.with_degradation(
                Degradation(
                    stage=NodeName.PLANNER.value,
                    what_failed="planner model unavailable or returned invalid output",
                    consequence=(
                        "Searched from the questionnaire alone; free-text notes were not "
                        "interpreted."
                    ),
                    occurred_at=deps.now,
                )
            )
            plan = fallback
        else:
            plan = _repair(plan, state, fallback)

        recorder.decision(
            "retrieval plan",
            json.dumps(
                {
                    "neighborhoods": list(plan.neighborhoods),
                    "cuisines": list(plan.cuisines),
                    "style_tags": list(plan.style_tags),
                    "free_text": plan.free_text,
                    "occasion": plan.occasion,
                }
            ),
            plan.reasoning or "no reasoning given",
            node=NodeName.PLANNER.value,
        )

    return state.advance(plan=plan, search_spec=spec_from_plan(plan, state.request))


def _repair(plan: RetrievalPlan, state: PlanState, fallback: RetrievalPlan) -> RetrievalPlan:
    """Fix a plan that overstepped, and record that it did.

    Repaired rather than rejected: a plan that added one stray neighborhood is still a good
    plan with one field to drop, and discarding it would throw away the free-text
    interpretation that is the only reason the model was called.
    """
    corrections = validate_against_request(
        plan, state.request, normalised_cuisines=fallback.cuisines
    )
    if not corrections:
        return plan

    for correction in corrections:
        logger.info("planner correction: %s", correction)
    requested = {n.lower() for n in state.request.neighborhoods}
    kept = tuple(n for n in plan.neighborhoods if n.lower() in requested) if requested else ()

    # Union rather than replacement: a cuisine the model added on top of the diner's own is
    # kept, because broadening is the one thing the model is genuinely useful for here. Only
    # the dropping is undone. `dict.fromkeys` preserves order while removing duplicates, so a
    # restored cuisine does not appear twice when the model kept some of them.
    cuisines = tuple(dict.fromkeys((*fallback.cuisines, *plan.cuisines)))
    return plan.model_copy(
        update={
            "neighborhoods": kept or fallback.neighborhoods,
            "cuisines": cuisines if fallback.cuisines else plan.cuisines,
            "reasoning": f"{plan.reasoning} [corrected: {'; '.join(corrections)}]"[:600],
        }
    )


async def _kb_counts(deps: RunDeps) -> dict[str, int]:
    """Per-neighborhood row counts, read live rather than cached.

    Live because the coverage table is a claim about the data as it is now, and a planner
    shown a stale count would plan around coverage the knowledge base no longer has.
    """
    from sqlalchemy import func, select

    from dinewise.db.models import RestaurantRow

    rows = (
        await deps.session.execute(
            select(RestaurantRow.neighborhood, func.count()).group_by(RestaurantRow.neighborhood)
        )
    ).all()
    return {str(slug): int(count) for slug, count in rows}
