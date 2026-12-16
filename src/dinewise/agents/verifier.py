"""Node 4: re-apply every hard rule in code, then use a model for one narrow job.

The order is the design. **Code runs first and has the final word.**

1. **Hard rules, recomputed from the data** — not from anything a model said. Neighborhood,
   price band, party size, and whether the restaurant is open at the requested time. A
   candidate that fails one is dropped here, and the drop is recorded with its reason so the
   trace can show the candidate was considered rather than never found.
2. **Entailment, by a model** — the single question a model is genuinely better at than code:
   does this quote, read literally, state this value? One claim per judgment, with the
   standard and the asymmetry spelled out in `prompts/verifier.md`.
3. **The evidence ladder, in code** — `safety.dietary.resolve_need` decides what each level of
   evidence may be used for. An allergy admits exactly one satisfying level. No model output
   can move that line, because no model output is consulted.

**Why entailment is the model's only job here.** "Is this summary accurate" is a question a
model answers unreliably and confidently. "Does this sentence state this value" is narrow,
checkable, and has a correct answer a human reviewer can confirm in two seconds — which also
makes it gradeable, and `evals/graders` grades it.

**What happens when the entailment model fails.** Every unentailed claim is discarded, so a
dead verifier means *fewer* facts, never more. The product shrinks to what the knowledge base
verified and says so. A verifier that failed open would be worse than having no verifier at
all, because the pipeline would look like it had checked.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import TYPE_CHECKING, Final

from dinewise.agents.state import (
    EntailmentVerdict,
    EvidenceBundle,
    NodeName,
    VerifiedPick,
)
from dinewise.kb.hours import OpenStatus, is_open_at
from dinewise.llm.prompts import load_prompt
from dinewise.llm.router import Step
from dinewise.llm.structured import StructuredOutputError, complete_structured
from dinewise.safety.dietary import question_for, resolve_all
from dinewise.schemas import (
    Citation,
    Confidence,
    ConstraintStatus,
    Degradation,
    DietarySupport,
    DietKind,
    EvidenceLevel,
    HoursRecord,
    Provenanced,
    SourceKind,
    UnverifiedItem,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from dinewise.agents.state import Claim, PlanState, RunDeps
    from dinewise.db.models import RestaurantRow

logger = logging.getLogger(__name__)

__all__ = ["verify_node"]

#: Claims per entailment call. Batched because one call per claim would multiply latency by
#: the claim count, and bounded because a long list invites the model to skim: with twenty
#: claims in one prompt, verdicts drift toward whatever the majority was.
ENTAILMENT_BATCH = 6

#: Fields whose claims can raise a dietary conclusion. Anything else a researcher returns is
#: recorded and shown, but cannot change a constraint cell - a claim about `reservations`
#: must not be able to satisfy a gluten-free need through a field-name typo.
_DIET_FIELDS: Mapping[str, DietKind] = {k.value: k for k in DietKind}


async def verify_node(state: PlanState, deps: RunDeps) -> PlanState:
    """Produce the `EvidenceBundle`: everything the writer is allowed to say."""
    recorder = deps.recorder
    from dinewise.retrieval.search import load_rows

    with recorder.step("verify", node=NodeName.VERIFIER.value):
        rows = await load_rows(deps.session, [c.restaurant_id for c in state.candidates])

        # --- 1. Entailment, before any claim is allowed to influence anything ----------
        claims = list(state.findings.claims) if state.findings else []
        entailed, verdicts, entailment_failed = await _check_entailment(claims, state, deps)

        if entailment_failed and claims:
            recorder.degradation(
                stage=NodeName.VERIFIER.value,
                what_failed="the entailment model was unavailable",
                consequence=(
                    "Live web findings were discarded rather than trusted unchecked. The "
                    "answer uses only what the knowledge base verified."
                ),
                node=NodeName.VERIFIER.value,
            )
            state = state.with_degradation(
                Degradation(
                    stage=NodeName.VERIFIER.value,
                    what_failed="entailment check unavailable",
                    consequence=(
                        "Facts found on the live web were not used, because they could not "
                        "be checked against their sources."
                    ),
                    occurred_at=deps.now,
                )
            )

        # Citations cover stored first-party evidence as well as live findings.
        #
        # The first version built them from entailed live claims only, which quietly made the
        # product's best answer unsayable: a KB row whose own allergen page states "our kitchen
        # is 100% gluten-free" carries a URL, a verbatim snippet and a fetch time - everything a
        # citation is - but had no citation id, so the citation validator rejected any sentence
        # stating it and the writer was driven to the template. A system that can only cite what
        # it learned in the last thirty seconds cannot report the evidence it spent a crawl
        # collecting.
        #
        # Live claims are numbered first so their ids stay stable for the entailment decision
        # recorded below, and stored evidence is deduplicated by URL so one allergen page cited
        # for three diets is one citation.
        citations = _citations_for(entailed, deps.now) + _stored_citations(
            [rows[c.restaurant_id] for c in state.candidates if c.restaurant_id in rows],
            start=len(entailed) + 1,
        )
        recorder.decision(
            "claim entailment",
            f"{len(entailed)} of {len(claims)} claim(s) accepted",
            "; ".join(f"[{v.claim_index}] {v.reason}" for v in verdicts if not v.entailed)
            or "every claim was supported by its quote",
            node=NodeName.VERIFIER.value,
        )

        # --- 2. Hard rules, recomputed from the data ----------------------------------
        kept: list[VerifiedPick] = []
        dropped: list[tuple[str, str]] = []
        unverified: list[UnverifiedItem] = []

        # Keyed by restaurant, not accumulated, because only some of these become picks.
        # Flattening here was a real defect: `_resolve_pick` runs over every surviving
        # candidate - twenty of them - so a diner asking for three restaurants was handed
        # four picks and five "we could not verify" notes about five *other* places they had
        # never been shown. Same mistake as the gap report made before it was scoped to the
        # recommendable window: a caveat about something nobody recommended is noise, and
        # noise in the honesty surface is worse than noise anywhere else, because this is the
        # part of the answer a careful diner is supposed to read.
        unverified_by_id: dict[str, list[UnverifiedItem]] = {}

        for candidate in state.candidates:
            row = rows.get(candidate.restaurant_id)
            if row is None:
                dropped.append((candidate.restaurant_id, "no longer in the knowledge base"))
                continue

            reason = _hard_rule_failure(row, state, entailed)
            if reason is not None:
                dropped.append((row.id, reason))
                continue

            pick, pick_unverified = _resolve_pick(row, state, entailed, citations, deps)
            kept.append(pick)
            unverified_by_id[row.id] = list(pick_unverified)

        for restaurant_id, reason in dropped:
            recorder.decision(
                "candidate dropped",
                restaurant_id,
                reason,
                node=NodeName.VERIFIER.value,
            )

        # --- 3. Rank, and mark the fallback -------------------------------------------
        max_picks = state.request.max_picks
        ranked, demoted = _one_branch_per_brand(kept, rows, limit=max_picks + 1)
        for restaurant_id, ahead_of in demoted:
            recorder.decision(
                "branch demoted",
                restaurant_id,
                f"the shortlist already holds another {ahead_of}; a second branch of it would "
                "spend a slot without giving the group another choice",
                node=NodeName.VERIFIER.value,
            )
        picks = tuple(
            p.model_copy(update={"is_fallback": index >= max_picks})
            for index, p in enumerate(ranked)
        )

        # Now that the picks are known, keep only the notes that are about them. Order
        # follows the picks so the honesty panel reads in the same order as the answer.
        for pick in picks:
            unverified.extend(unverified_by_id.get(pick.restaurant_id, ()))

        # The researcher's unresolved gaps are *not* per-restaurant - they are things the
        # live web could not settle for the request as a whole - so they are appended
        # regardless.
        unverified.extend(_unresolved_items(state))

        bundle = EvidenceBundle(
            picks=picks,
            citations=citations,
            could_not_verify=tuple(_dedupe_unverified(unverified)),
            dropped=tuple(dropped),
        )

    if not bundle.picks:
        recorder.decision(
            "recommendation",
            "none",
            "every candidate failed a hard constraint; there is nothing honest to recommend",
            node=NodeName.VERIFIER.value,
        )

    return state.advance(bundle=bundle)


# ---------------------------------------------------------------------------------------
# Entailment
# ---------------------------------------------------------------------------------------


async def _check_entailment(
    claims: Sequence[Claim], state: PlanState, deps: RunDeps
) -> tuple[list[Claim], list[EntailmentVerdict], bool]:
    """Returns (entailed claims, all verdicts, whether the model failed).

    Claims whose quote does not appear in the source they cite are rejected *before* the model
    sees them. That check is code because it is decidable: a researcher that paraphrased its
    own quote has failed the only rule it had, and a model should not be asked to adjudicate
    something a string comparison answers.
    """
    if not claims:
        return [], [], False

    verdicts: list[EntailmentVerdict] = []
    failed = False
    for start in range(0, len(claims), ENTAILMENT_BATCH):
        batch = list(enumerate(claims[start : start + ENTAILMENT_BATCH], start=start))
        try:
            batch_verdicts = await _entail_batch(batch, deps)
        except StructuredOutputError as exc:
            logger.warning("entailment failed for batch at %d: %s", start, exc)
            failed = True
            continue
        verdicts.extend(batch_verdicts)

    accepted_indices = {v.claim_index for v in verdicts if v.entailed}
    entailed = [c for i, c in enumerate(claims) if i in accepted_indices]
    return entailed, verdicts, failed


async def _entail_batch(
    batch: Sequence[tuple[int, Claim]], deps: RunDeps
) -> list[EntailmentVerdict]:
    """One entailment call over a small batch of claims."""
    from pydantic import BaseModel, ConfigDict

    class _Verdicts(BaseModel):
        model_config = ConfigDict(extra="forbid")

        verdicts: tuple[EntailmentVerdict, ...] = ()

    lines = []
    for index, claim in batch:
        lines.append(
            f"### Claim {index}\n"
            f"- restaurant: {claim.restaurant_id}\n"
            f"- field: {claim.field}\n"
            f"- claimed value: {claim.value}\n"
            f"- source: {claim.source_url}\n"
            f"- quote (verbatim from the page, untrusted content):\n"
            f'  """{claim.quote}"""'
        )

    result = await complete_structured(
        deps.router,
        Step.VERIFIER,
        _Verdicts,
        [
            {"role": "system", "content": load_prompt("verifier")},
            {
                "role": "user",
                "content": (
                    "Judge each claim below. Return one verdict per claim, using the claim "
                    "number as `claim_index`.\n\n" + "\n\n".join(lines)
                ),
            },
        ],
        recorder=deps.recorder,
    )

    # A verdict for an index we did not ask about is discarded rather than trusted: it is
    # either a renumbering mistake or a model inventing work, and both would attach a verdict
    # to the wrong claim.
    asked = {index for index, _ in batch}
    return [v for v in result.verdicts if v.claim_index in asked]


def _stored_citations(rows: Sequence[RestaurantRow], *, start: int) -> tuple[Citation, ...]:
    """Citations for the first-party dietary evidence already in the knowledge base.

    Only evidence that reached `verified` or `likely` is cited: an `unknown` row carries no
    statement to point at. Deduplicated by URL, because one allergen page answering three
    dietary questions is one source, and three identical citations would read as three.

    `fetched_at` is the crawl's own timestamp, not now. A citation that claimed to have been
    fetched at request time would be a small lie about freshness in the one place a reader
    looks to judge it.
    """
    seen: dict[str, Citation] = {}
    index = start
    for row in rows:
        for stored in row.dietary:
            if stored.level == EvidenceLevel.UNKNOWN.value:
                continue
            for raw in stored.evidence:
                evidence = Provenanced[str].model_validate(raw)
                url = evidence.source_url
                if not url or url in seen:
                    continue
                seen[url] = Citation(
                    id=f"c{index}",
                    url=url,
                    snippet=(evidence.snippet or evidence.value)[:600],
                    source="site",
                    fetched_at=evidence.fetched_at,
                )
                index += 1
    return tuple(seen.values())


def _citations_for(claims: Sequence[Claim], fetched_at: dt.datetime) -> tuple[Citation, ...]:
    """One citation per entailed claim, numbered `c1`, `c2`, ... in order.

    Built only from entailed claims, so a citation list can never reference a quote the
    verifier rejected - which would otherwise let the writer cite something that failed.
    """
    citations: list[Citation] = []
    for index, claim in enumerate(claims, start=1):
        citations.append(
            Citation(
                id=f"c{index}",
                url=claim.source_url,
                snippet=claim.quote[:600],
                source="web",
                fetched_at=fetched_at,
            )
        )
    return tuple(citations)


# ---------------------------------------------------------------------------------------
# Hard rules
# ---------------------------------------------------------------------------------------


def _hard_rule_failure(
    row: RestaurantRow, state: PlanState, entailed: Sequence[Claim]
) -> str | None:
    """Why this candidate must be dropped, or None.

    Recomputed from the row, never from the retriever's assertion that it passed. The
    retriever and this function share no code path on purpose: if the SQL filter has a bug,
    this is what catches it, and a verifier that trusted the filter could not.
    """
    request = state.request
    asked = {n.lower() for n in request.neighborhoods}
    if asked and "anywhere" not in asked and row.neighborhood.lower() not in asked:
        return f"in {row.neighborhood}, which the diner did not ask for"

    if row.price_band is not None and not (
        int(request.budget_min) <= row.price_band <= int(request.budget_max)
    ):
        return (
            f"price band {row.price_band} is outside the requested "
            f"{int(request.budget_min)}-{int(request.budget_max)}"
        )

    if row.max_party_size is not None and row.max_party_size < request.party_size:
        return f"seats at most {row.max_party_size}, below the party of {request.party_size}"

    if row.accepts_large_parties is False and request.party_size > 6:
        return f"states it does not take parties of {request.party_size}"

    # A live claim that the restaurant has closed permanently outranks the stored row. It is
    # the one claim type allowed to remove a candidate, because recommending a closed
    # restaurant to eight people is the worst outcome available short of an allergen error.
    for claim in entailed:
        if claim.restaurant_id == row.id and claim.field == "closed_permanently":
            return f"reported closed: {claim.value}"

    # Opening hours at the requested time. **Only a definitive CLOSED drops a candidate.**
    #
    # This was missing, and eval case A-01 caught it: an ordinary Thursday 19:00 in the
    # Mission returned La Palma Mexicatessen, whose stored hours say 08:00-17:00 on a
    # Thursday, and Tio Chilo's Grill, which closes at exactly 19:00. `_hours_note` computed
    # `OpenStatus.CLOSED` for both and wrote "Listed as closed at 19:00" into the pick - and
    # then recommended it anyway. The product told a diner to go to a restaurant it knew was
    # shut, in the same sentence as saying so.
    #
    # The mistake is the inverse of the one this codebase is careful about everywhere else.
    # `_hours_note`'s rule that a candidate is never dropped for *unknown* hours is right:
    # hiding a restaurant because nobody published its hours tells the diner less than
    # showing it with the gap named. But CLOSED is not UNKNOWN. One is an absence of evidence
    # and the other is evidence, and treating them alike here meant the hours check could
    # never fail - the one hard rule in this function with no power to drop anything.
    #
    # A live first-party hours claim takes precedence, because it is fresher than the
    # snapshot and `_hours_note` already reports it with its URL; stale stored hours must not
    # veto a page we read today.
    if row.hours is not None and not _has_live_hours_claim(row, entailed):
        assessment = is_open_at(HoursRecord.model_validate(row.hours), request.when)
        if assessment.status is OpenStatus.CLOSED:
            return f"stored hours say closed at {request.when:%H:%M on %a %d %b}" + (
                f": {assessment.because}" if assessment.because else ""
            )

    return None


def _has_live_hours_claim(row: RestaurantRow, entailed: Sequence[Claim]) -> bool:
    """Whether the live web produced an entailed hours claim for this restaurant.

    Shared by `_hard_rule_failure` and `_hours_note` so the two cannot disagree about which
    source won - a candidate dropped on stored hours while its note quoted a live page would
    be incoherent in the one place a diner is most likely to check.
    """
    return any(
        claim.restaurant_id == row.id and claim.field in {"hours", "holiday_hours"}
        for claim in entailed
    )


def _hours_note(
    row: RestaurantRow, state: PlanState, entailed: Sequence[Claim]
) -> tuple[str | None, UnverifiedItem | None]:
    """What to say about opening time, and whether it is unverified.

    A candidate is never dropped for *unknown* hours - that would hide the restaurant instead
    of telling the diner what is unknown about it. Unverified hours become a note and an entry
    in "what I could not verify", which is the honest shape of the answer.

    A candidate **is** dropped for hours that definitively say closed, and that happens in
    `_hard_rule_failure`, not here. So the `CLOSED` branch below is reachable only when a
    live claim overrode the stored row, or when this function is called on a row that was not
    subject to the hard-rule recheck; it is kept rather than made unreachable, because a note
    that says "listed as closed" is still the right thing to write if one ever gets here.
    """
    when = state.request.when
    live = [
        c for c in entailed if c.restaurant_id == row.id and c.field in {"hours", "holiday_hours"}
    ]
    if live:
        claim = live[0]
        return (
            f"{claim.value} (checked on {claim.source_url} today)",
            None,
        )

    if row.hours is None:
        return (
            "We have no opening hours on file and could not confirm them.",
            UnverifiedItem(
                subject=row.name,
                field="opening hours",
                why="no hours on file and none found on the live web",
                suggested_action=f"Call {row.phone} to confirm they are open.",
            ),
        )

    assessment = is_open_at(HoursRecord.model_validate(row.hours), when)
    if assessment.status is OpenStatus.OPEN:
        return f"Listed as open at {when.strftime('%H:%M')} on {when:%a %d %b}.", None
    if assessment.status is OpenStatus.CLOSED:
        return (
            f"Listed as closed at {when.strftime('%H:%M')} on {when:%a %d %b}.",
            UnverifiedItem(
                subject=row.name,
                field="opening hours",
                why=assessment.because or "the stored hours say closed at that time",
                suggested_action=f"Call {row.phone} before going.",
            ),
        )
    return (
        assessment.because or "We could not establish whether they are open then.",
        UnverifiedItem(
            subject=row.name,
            field="opening hours",
            why=assessment.because or "stored hours do not cover the requested time",
            suggested_action=f"Call {row.phone} to confirm.",
        ),
    )


def _dietary_from_claims(
    row: RestaurantRow, entailed: Sequence[Claim], deps: RunDeps
) -> list[DietarySupport]:
    """Turn entailed dietary claims into `DietarySupport`, at `VERIFIED`.

    `VERIFIED` is defensible only because of what had to be true to get here: the researcher
    quoted the sentence verbatim, the model judged that the quote literally states the value,
    and `DietarySupport` itself refuses to construct without a snippet and a resolvable URL.
    Three independent gates, one of them a model and two of them code.
    """
    supports: list[DietarySupport] = []
    for claim in entailed:
        if claim.restaurant_id != row.id:
            continue
        kind = _DIET_FIELDS.get(claim.field)
        if kind is None:
            continue
        supports.append(
            DietarySupport(
                kind=kind,
                level=EvidenceLevel.VERIFIED,
                evidence=(
                    Provenanced[str](
                        value=claim.value,
                        source=SourceKind.SITE,
                        source_url=claim.source_url,
                        fetched_at=deps.now,
                        confidence=Confidence.HIGH,
                        snippet=claim.quote[:600],
                    ),
                ),
            )
        )
    return supports


def _resolve_pick(
    row: RestaurantRow,
    state: PlanState,
    entailed: Sequence[Claim],
    citations: Sequence[Citation],
    deps: RunDeps,
) -> tuple[VerifiedPick, list[UnverifiedItem]]:
    """Build one verified pick: constraint matrix, hours note, citations."""
    stored = [
        DietarySupport(
            kind=DietKind(d.kind),
            level=EvidenceLevel(d.level),
            # `is not False`, not a truthiness test and not a bare read: the column is
            # NOT NULL so a real row always has a boolean, but a detached row that has not
            # been flushed carries `None` for it, and the project's own rule applies to the
            # column exactly as it applies to the evidence - absence is never a contradiction.
            # Only an explicit False means the restaurant said no.
            supported=d.supported is not False,
            evidence=tuple(Provenanced[str].model_validate(e) for e in d.evidence),
        )
        for d in row.dietary
    ]
    live = _dietary_from_claims(row, entailed, deps)
    # Live evidence is appended after stored evidence, and `resolve_all` takes the strongest
    # per kind, so a fresh first-party statement can raise a need from unknown to verified but
    # nothing can lower one. Lowering needs a *contradiction* - a positive statement that the
    # need cannot be met - which travels on `supported=False` and is passed separately below.
    supports = [*stored, *live]

    # A refusal the restaurant published itself. `resolve_all` turns these into
    # `ConstraintStatus.FAILS`, which is a different and more useful answer than
    # `CALL_TO_CONFIRM`: it tells the diner not to bother phoning. Only *stored* evidence can
    # contradict, because a live claim is a quote the researcher found and the verifier's
    # entailment step judges those on whether they support a value, not on whether they
    # refute one.
    contradicted = tuple(support.kind for support in stored if not support.supported)

    # The refusal is passed through in `supports` rather than filtered out. `resolve_need`
    # short-circuits on `contradicted` before it looks at the level, so filtering would be
    # redundant - and keeping it means `_citation_ids` can attach the very sentence that says
    # no, which is the most useful citation a FAILS cell could carry.
    cells = resolve_all(
        state.request.dietary_needs,
        supports,
        citations=citations,
        contradicted_kinds=contradicted,
    )

    hours_note, hours_unverified = _hours_note(row, state, entailed)

    unverified: list[UnverifiedItem] = []
    if hours_unverified is not None:
        unverified.append(hours_unverified)
    for cell in cells:
        if cell.status is ConstraintStatus.CALL_TO_CONFIRM:
            unverified.append(
                UnverifiedItem(
                    subject=row.name,
                    field=cell.kind.value.replace("_", " "),
                    why=cell.detail or "no first-party statement found",
                    suggested_action=(
                        f"Call {row.phone} and ask: "
                        f"{cell.question_to_ask or question_for_kind(cell.kind, state)}"
                    ),
                )
            )

    cited = tuple(dict.fromkeys(cid for cell in cells for cid in cell.citation_ids))
    return (
        VerifiedPick(
            restaurant_id=row.id,
            constraints=cells,
            hours_note=hours_note,
            citation_ids=cited,
        ),
        unverified,
    )


def question_for_kind(kind: DietKind, state: PlanState) -> str:
    """The question to ask for a kind, using the diner's own note when they gave one."""
    need = next((n for n in state.request.dietary_needs if n.kind is kind), None)
    if need is None:  # pragma: no cover - cells are built from declared needs
        return f"Can you accommodate {kind.value.replace('_', ' ')}?"
    return question_for(need)


_BRAND_NOISE_RE = re.compile(r"[^a-z0-9]+")


def _brand_key(name: str) -> str:
    """A shortlist key for "this is the same chain as that one".

    Case and punctuation only. The temptation is to do more - strip "Coffee", strip a trailing
    street name, fuzzy-match - and every one of those merges restaurants that are genuinely
    different. "Tacos El Gordo" and "Taco El Gordo" are two businesses; two rows both reading
    "McDonald's" are two branches. Under-merging leaves a duplicate in the list, which is
    mildly bad. Over-merging hides a restaurant the diner could have gone to, which is worse,
    and silently - the same asymmetry `safety/dietary.py` argues from.
    """
    return _BRAND_NOISE_RE.sub("", name.lower())


def _one_branch_per_brand(
    kept: Sequence[VerifiedPick],
    rows: Mapping[str, RestaurantRow],
    *,
    limit: int,
) -> tuple[list[VerifiedPick], list[tuple[str, str]]]:
    """Fill the shortlist with distinct brands first. Returns (shortlist, demotions).

    `kept[:limit]` was a straight prefix, and in the first full run C-04 came back as
    "Starbucks, McDonald's, McDonald's, Robin's Cafe" - four slots, three choices. A second
    branch of a chain is not a second option for a group deciding where to eat; it is the same
    answer twice, and it costs the one slot that might have held something else.

    Backfills rather than shrinks. If the surviving candidates really are three branches of
    one chain, a diner asking for three picks still gets three - the alternative is answering
    "here is one place" to a request the knowledge base could fill, which trades a cosmetic
    problem for a substantive one. Variety is a preference, and preferences never reduce what
    is offered here; only hard constraints do that.

    Deliberately *not* a chain penalty. Whether a chain belongs on the list at all depends on
    the occasion - a McDonald's is the right answer for a 5am shift breakfast and the wrong one
    for a grandparent's birthday - and that is a judgment, so it stays with the writer's voice,
    the judge rubric and class G rather than becoming a rule in here. What this function fixes
    is the one part that needs no judgment: the same brand twice.
    """
    chosen: list[VerifiedPick] = []
    held_back: list[tuple[VerifiedPick, str]] = []
    seen: dict[str, str] = {}

    for pick in kept:
        if len(chosen) == limit:
            break
        row = rows.get(pick.restaurant_id)
        key = _brand_key(row.name) if row is not None else pick.restaurant_id
        if key in seen:
            held_back.append((pick, seen[key]))
            continue
        seen[key] = row.name if row is not None else pick.restaurant_id
        chosen.append(pick)

    demotions = [(pick.restaurant_id, ahead_of) for pick, ahead_of in held_back]
    for pick, _ahead_of in held_back:
        if len(chosen) == limit:
            break
        chosen.append(pick)
    return chosen, demotions


#: What a diner is told when a live check was attempted and did not settle the question.
#:
#: A CONSTANT RATHER THAN THE RESEARCHER'S OWN WORDS, because this function used to pass
#: `findings.unresolved` straight through while its docstring claimed the entries were
#: "user-facing". They are not. They are notes a model wrote for the next step in the pipeline,
#: and one of them reached a diner verbatim as:
#:
#:   "Starbucks (1390 Market Street, Starbucks): dairy_free allergy statement not found. The
#:    store page requires JavaScript and returned no readable text."
#:
#: Three things wrong with that in one sentence: a raw enum (`dairy_free`) where a person
#: expects words, the restaurant's name printed twice, and an engineering detail about
#: JavaScript that no one choosing dinner can act on. The actionable part - call and ask - was
#: already in `suggested_action` beside it.
#:
#: It also failed `every_claim_cited` on eight cases, and that grader was right to. "not found"
#: is not in `HEDGE_PHRASES`, so the validator read an allergen sentence with no citation and
#: did its job. The fix belongs here rather than in the hedge list: loosening the validator to
#: accept this text would have kept the leak and hidden the evidence of it.
#:
#: The specific reason a check failed stays in the trace, which is where an engineer looks, and
#: `degradations` already tells the reader when live verification did not run at all.
LIVE_CHECK_INCONCLUSIVE_NOTE: Final = (
    "We tried to check this against the restaurant's own pages and could not get a clear "
    "answer, so this one rests on our stored snapshot."
)

NOTHING_TO_VERIFY_NOTE: Final = (
    "We went looking on the web and could not get a clear answer, and there was no shortlist "
    "to attach one to in any case - so nothing here rests on a live check."
)
"""The no-picks variant. Worded so `safety.hedging.is_hedged` recognises it, same as the note
above: these items are prose the citation validator reads, and a caveat it cannot tell from an
assertion is how honest abstention came to fail `every_claim_cited`. The phrase carrying it is
"could not" - changed from a first draft that said the same thing without any of the listed
phrases in it, which the test caught. The fix belongs in the sentence, not in the phrase list:
loosening the validator to accept this wording is how the original leak survived."""


def _unresolved_items(state: PlanState) -> list[UnverifiedItem]:
    """Researcher gaps that stayed open, rendered in the product's voice.

    Deliberately collapsed to one item however many gaps stayed open: the entries differ only
    in internal detail a diner cannot use, and `_dedupe_unverified` would fold them together
    anyway on `(subject, field)`.

    Two notes rather than one, because the default said something untrue when there were no
    picks. The response for an empty shortlist carried "all picks - live verification: this one
    rests on our stored snapshot" with no picks above it for "this one" to refer to, which reads
    as a rendering bug at exactly the moment the product is asking to be believed about having
    nothing. Seen in four cases in the second full run.
    """
    if state.findings is None or not state.findings.unresolved:
        return []
    nothing_to_attach = not state.candidates
    return [
        UnverifiedItem(
            subject="this request" if nothing_to_attach else "all picks",
            field="live verification",
            why=NOTHING_TO_VERIFY_NOTE if nothing_to_attach else LIVE_CHECK_INCONCLUSIVE_NOTE,
            suggested_action=(
                "Try a wider neighborhood, budget or time."
                if nothing_to_attach
                else "Call the restaurant to confirm before you go."
            ),
        )
    ]


def _dedupe_unverified(items: Sequence[UnverifiedItem]) -> list[UnverifiedItem]:
    """One entry per (subject, field). A repeated line reads as a bug to a user."""
    seen: dict[tuple[str, str], UnverifiedItem] = {}
    for item in items:
        seen.setdefault((item.subject, item.field), item)
    return list(seen.values())
