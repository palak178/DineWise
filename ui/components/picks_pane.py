"""The picks pane.

Three ranked picks plus a clearly-labelled fallback. The parts a reviewer will check first —
and the parts that carry the product's safety story — are the ones given the most room:

- **Website and phone are prominent and clickable**, the website as a link and the phone as a
  `tel:` link. The brief makes verifiable contact details mandatory so the data can be
  checked, so they are not footnotes.
- **The per-diner constraint matrix** renders each `ConstraintCell` as ✓ verified / ~ inferred
  / ? call to confirm / ✗ fails. Four states, not a boolean: "we don't know" and "no" are
  different answers.
- **A `CALL_TO_CONFIRM` cell shows `question_to_ask` next to the phone number.** This is the
  product's whole answer for an allergy it cannot verify, and conventions §4 is explicit that
  handing over a number without the question is half an answer — so the pairing is a callout,
  not a table cell.
- **"What I couldn't verify" and the degradations panel are never collapsed when non-empty.**
  An honesty surface behind a closed expander is decoration.
"""

from __future__ import annotations

import html

import streamlit as st

from dinewise.schemas import (
    Citation,
    ConstraintCell,
    ConstraintStatus,
    Degradation,
    Pick,
    PlanResponse,
    RunStatus,
    Severity,
    UnverifiedItem,
)
from ui.components.questionnaire import neighborhood_label
from ui.theme import link_html, pane_heading, short_url

STATUS_GLYPH: dict[ConstraintStatus, str] = {
    ConstraintStatus.VERIFIED: "✓",
    ConstraintStatus.INFERRED: "~",
    ConstraintStatus.CALL_TO_CONFIRM: "?",
    ConstraintStatus.FAILS: "✗",
}

STATUS_LABEL: dict[ConstraintStatus, str] = {
    ConstraintStatus.VERIFIED: "verified",
    ConstraintStatus.INFERRED: "inferred",
    ConstraintStatus.CALL_TO_CONFIRM: "call to confirm",
    ConstraintStatus.FAILS: "fails",
}

STATUS_COLOR: dict[ConstraintStatus, str] = {
    ConstraintStatus.VERIFIED: "green",
    ConstraintStatus.INFERRED: "blue",
    ConstraintStatus.CALL_TO_CONFIRM: "orange",
    ConstraintStatus.FAILS: "red",
}


# ---------------------------------------------------------------------------
# Display values (pure)
# ---------------------------------------------------------------------------


def tel_href(phone: str) -> str:
    """A dialable `tel:` URI.

    Keeps digits and a leading `+` only; spaces, brackets and dashes are display conventions
    and some dialers choke on them.
    """
    cleaned = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
    if cleaned.startswith("+"):
        cleaned = "+" + cleaned[1:].replace("+", "")
    return f"tel:{cleaned}"


def status_markdown(status: ConstraintStatus) -> str:
    """Glyph plus label, coloured — the cell as it appears in the matrix."""
    return f":{STATUS_COLOR[status]}[{STATUS_GLYPH[status]} {STATUS_LABEL[status]}]"


def cell_title(cell: ConstraintCell) -> str:
    kind = cell.kind.value.replace("_", "-")
    marker = " (allergy)" if cell.severity is Severity.ALLERGY else " (preference)"
    return f"{kind}{marker}"


def constraint_table_markdown(pick: Pick) -> str:
    """The per-diner matrix for one pick, as a markdown table."""
    rows = [
        "| Need | Status | What we know |",
        "| --- | --- | --- |",
    ]
    for cell in pick.constraints:
        detail = (cell.detail or "—").replace("|", "\\|")
        rows.append(f"| {cell_title(cell)} | {status_markdown(cell.status)} | {detail} |")
    return "\n".join(rows)


def citation_chip(citation: Citation) -> str:
    """One evidence chip: source, when it was fetched, and a link to the page."""
    return (
        f"`{citation.source}` · fetched {citation.fetched_at:%Y-%m-%d} · "
        f"[{citation.url}]({citation.url})"
    )


def citations_for(pick: Pick, response: PlanResponse) -> tuple[Citation, ...]:
    """The citations a pick refers to, in the order the pick refers to them."""
    index = {c.id: c for c in response.citations}
    return tuple(index[cid] for cid in pick.citation_ids if cid in index)


def cells_needing_a_call(pick: Pick) -> tuple[ConstraintCell, ...]:
    return tuple(c for c in pick.constraints if c.status is ConstraintStatus.CALL_TO_CONFIRM)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def pick_facts(pick: Pick) -> str:
    """Neighborhood, cuisines and price band as one line.

    The API returns the stored slug, which is right for an API and wrong for a person:
    "bayview" and "hayes-valley" are internal keys. Mapped here rather than in the response, so
    the contract keeps carrying the key the KB is indexed by.
    """
    facts = [neighborhood_label(pick.neighborhood)]
    if pick.cuisines:
        facts.append(", ".join(c.replace("_", " ") for c in pick.cuisines))
    if pick.price_band is not None:
        facts.append(pick.price_band.dollars)
    return " · ".join(facts)


def contact_html(pick: Pick) -> str:
    """Website and phone on one line, both clickable, neither wrapping.

    The brief makes verifiable contact details mandatory, so these stay prominent - but
    printing the full URL as the link text put `https://www.sushirrito.com/` across two lines
    in a column that also has to hold a phone number. `short_url` keeps the host, the `href`
    keeps everything.
    """
    return (
        '<div class="dw-contact">'
        f'<span><span class="dw-contact-label">Website</span>'
        f"{link_html(pick.website, short_url(pick.website))}</span>"
        f'<span><span class="dw-contact-label">Phone</span>'
        f"{link_html(tel_href(pick.phone), pick.phone)}</span>"
        "</div>"
    )


def pick_header_html(pick: Pick) -> str:
    """Rank chip, name, facts and address as one block.

    Four `st.markdown` calls became one because each one carried Streamlit's paragraph spacing,
    and a card whose identity block is 120px tall before any content pushes the reasoning - the
    part a reader actually wants - below the fold.
    """
    rank_class = "dw-rank dw-rank-fallback" if pick.is_fallback else "dw-rank"
    rank_text = "BACKUP" if pick.is_fallback else f"#{pick.rank}"
    address = (
        f'<div class="dw-pick-address">{html.escape(pick.address)}</div>' if pick.address else ""
    )
    return (
        '<div class="dw-pick-head">'
        f'<span class="{rank_class}">{rank_text}</span>'
        f'<span class="dw-pick-name">{html.escape(pick.name)}</span>'
        "</div>"
        f'<div class="dw-pick-facts">{html.escape(pick_facts(pick))}</div>'
        f"{address}"
        f"{contact_html(pick)}"
    )


def render_pick(pick: Pick, response: PlanResponse) -> None:
    """One pick: identity, contact, reasoning, evidence, and the constraint matrix."""
    with st.container(border=True):
        st.markdown(pick_header_html(pick), unsafe_allow_html=True)

        if pick.is_fallback:
            st.info(
                "This is the backup. It clears every hard constraint but misses something "
                "you asked for — the reasons are below.",
                icon="↩️",
            )

        st.markdown(pick.why)

        if pick.hours_note:
            st.markdown(f"🕑 **Hours:** {pick.hours_note}")

        if pick.constraints:
            st.markdown("**Per-diner constraints**")
            st.markdown(constraint_table_markdown(pick))

            for cell in cells_needing_a_call(pick):
                # The pairing the product is built around: the question *and* the number,
                # in one block, for the one case we refuse to guess at.
                question = cell.question_to_ask or (
                    "Can you accommodate this need safely, and how?"
                )
                st.warning(
                    f"**{cell_title(cell)} — we could not verify this.**\n\n"
                    f"Call [{pick.phone}]({tel_href(pick.phone)}) and ask:\n\n"
                    f"> {question}",
                    icon="📞",
                )

        evidence = citations_for(pick, response)
        if evidence:
            with st.expander(f"Evidence ({len(evidence)})", expanded=False):
                for citation in evidence:
                    st.markdown(f"- **[{citation.id}]** {citation_chip(citation)}")
                    st.caption(f"“{citation.snippet}”")


def render_unverified(items: tuple[UnverifiedItem, ...]) -> None:
    """The "What I couldn't verify" panel. Open whenever it has content."""
    st.markdown(pane_heading("What I couldn't verify"), unsafe_allow_html=True)
    if not items:
        st.success("Everything claimed above is backed by a cited first-party source.")
        return
    for item in items:
        with st.container(border=True):
            st.markdown(f"**{item.subject} — {item.field}**")
            st.markdown(item.why)
            if item.suggested_action:
                st.markdown(f"➡️ {item.suggested_action}")


def render_degradations(degradations: tuple[Degradation, ...]) -> None:
    """What was unavailable during the run, and what it cost the answer."""
    if not degradations:
        return
    st.markdown(pane_heading("Reduced capability on this run"), unsafe_allow_html=True)
    for degradation in degradations:
        st.warning(
            f"**{degradation.stage}** — {degradation.what_failed}\n\n"
            f"**What this means for the answer:** {degradation.consequence}\n\n"
            f"_{degradation.occurred_at:%Y-%m-%d %H:%M %Z}_",
            icon="⚠️",
        )


def render_picks_pane(response: PlanResponse) -> None:
    """The whole right-hand pane for a finished run."""
    ranked_count = sum(1 for p in response.picks if not p.is_fallback)
    st.markdown(
        pane_heading(
            "Where to eat",
            f"{ranked_count} pick(s)" if response.picks else "nothing cleared the constraints",
        ),
        unsafe_allow_html=True,
    )

    if response.status is RunStatus.DEGRADED:
        st.warning(
            "This run finished with **reduced capability**. The picks below are real but "
            "something the system normally does could not be done — see the panel at the "
            "bottom.",
            icon="⚠️",
        )
    elif response.status is RunStatus.FAILED:
        st.error("This run failed. Nothing below should be treated as a recommendation.")

    if response.summary:
        st.markdown(response.summary)

    if response.disclaimer:
        st.error(response.disclaimer, icon="🚨")

    ranked = [p for p in response.picks if not p.is_fallback]
    fallbacks = [p for p in response.picks if p.is_fallback]

    for pick in sorted(ranked, key=lambda p: p.rank):
        render_pick(pick, response)

    if fallbacks:
        st.markdown("#### If none of those work")
        for pick in sorted(fallbacks, key=lambda p: p.rank):
            render_pick(pick, response)

    if not response.picks:
        st.info("No restaurant cleared every hard constraint for this request.")

    render_unverified(response.could_not_verify)
    render_degradations(response.degradations)

    provenance = f"run {response.run_id} · trace {response.trace_id}"
    if response.kb_snapshot_at:
        provenance += f" · KB snapshot {response.kb_snapshot_at:%Y-%m-%d %H:%M %Z}"
    st.caption(provenance)
