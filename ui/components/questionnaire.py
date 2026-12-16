"""The preset questionnaire.

The safety-critical part of the UI, for one reason: **allergies and dietary preferences are
collected by two separate controls.** Conflating a vegan preference with a peanut allergy is
the worst failure this product can have, and the place it would happen is a single
"dietary requirements" multiselect. So there are two, with different labels, different
styling, and a standing note on the allergy control explaining that an allergy is treated as
a hard constraint requiring verified first-party evidence.

The allergy control's options are **derived from `PREFERENCE_ONLY_KINDS`**, not written out a
second time. `DietaryNeed` rejects `severity=allergy` for halal, vegan, kosher, vegetarian and
pescatarian, and a UI that offered them would be building a form whose submission the schema
refuses. Deriving the list means the form and the schema cannot disagree: add a kind to
`PREFERENCE_ONLY_KINDS` and it leaves the allergy picker on the next run.

Neighborhoods and cuisines are read from `config/neighborhoods.yaml` — the same file the KB
build uses — so the questionnaire can only offer places and cuisines the knowledge base
actually has a vocabulary for.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import streamlit as st
import yaml

from dinewise.schemas import (
    ANYWHERE,
    PREFERENCE_ONLY_KINDS,
    DietaryNeed,
    DietKind,
    DiningStyle,
    PlanRequest,
    PriceBand,
    Severity,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
"""The product is San Francisco only, so the questionnaire's date and time are Pacific by
definition. `PlanRequest` rejects a naive datetime, and this is where the zone is attached —
not later, where the local zone of whatever machine runs the UI would leak in."""

ANYWHERE_LABEL = "Anywhere in San Francisco"

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "neighborhoods.yaml"


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------


def allergy_kinds() -> tuple[DietKind, ...]:
    """Kinds that may be declared as an allergy.

    Derived, never listed: `PREFERENCE_ONLY_KINDS` is the single source of truth for which
    axes are dietary practices rather than allergens.
    """
    return tuple(k for k in DietKind if k not in PREFERENCE_ONLY_KINDS)


def preference_kinds() -> tuple[DietKind, ...]:
    """Kinds that may be declared as a preference — all of them.

    Gluten-free *as a preference* is a real answer and a different one from coeliac disease;
    the severity, not the kind, is what raises the evidence bar.
    """
    return tuple(DietKind)


def kind_label(kind: DietKind) -> str:
    """Human label, e.g. `gluten_free` → 'Gluten-free'."""
    return kind.value.replace("_", "-").capitalize()


def load_vocabulary(path: Path = CONFIG_PATH) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read neighborhood names and the normalised cuisine set from the KB's own config.

    Returns `((), ())` when the file is absent rather than falling back to a hardcoded list:
    a stale duplicate of the neighborhood list in the UI would be a quiet way of offering
    coverage the knowledge base does not have.
    """
    if not path.is_file():
        return (), ()
    raw: Any = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        return (), ()
    hoods = tuple(
        str(n["name"]) for n in raw.get("neighborhoods", []) if isinstance(n, dict) and "name" in n
    )
    aliases = raw.get("cuisine_aliases", {})
    cuisines = (
        tuple(sorted({str(v) for v in aliases.values()})) if isinstance(aliases, dict) else ()
    )
    return hoods, cuisines


def neighborhood_slugs(path: Path = CONFIG_PATH) -> dict[str, str]:
    """Display name → slug, from the same file the multiselect is built from.

    The labels are what a person should read; the slug is what the knowledge base is indexed
    by, and the two differ ("Bayview-Hunters Point" / `bayview`, "Hayes Valley" /
    `hayes-valley`). Sending the label meant the retrieval filter matched no row, every
    requested neighborhood was dropped, and the search silently widened to the whole city -
    a user asking for Hayes Valley was answered with five neighborhoods and told nothing.
    """
    if not path.is_file():
        return {}
    raw: Any = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        return {}
    return {
        str(n["name"]): str(n["slug"])
        for n in raw.get("neighborhoods", [])
        if isinstance(n, dict) and "name" in n and "slug" in n
    }


def neighborhood_label(slug: str, path: Path = CONFIG_PATH) -> str:
    """Slug → display name, for rendering a response. The inverse of `neighborhood_slugs`."""
    for name, candidate in neighborhood_slugs(path).items():
        if candidate == slug:
            return name
    return slug.replace("-", " ").title()


# ---------------------------------------------------------------------------
# Request construction
# ---------------------------------------------------------------------------


def build_dietary_needs(
    *,
    preferences: tuple[DietKind, ...],
    allergies: tuple[DietKind, ...],
    allergy_note: str | None = None,
) -> tuple[DietaryNeed, ...]:
    """Merge the two controls into `PlanRequest.dietary_needs`.

    `PlanRequest` forbids a kind appearing twice, so an axis selected in both controls is
    merged **at the stricter severity**: allergy wins. That direction is not arbitrary — the
    opposite would silently downgrade a medical constraint to a taste, which is precisely the
    failure the two-control design exists to prevent.
    """
    allergy_set = tuple(dict.fromkeys(allergies))
    note = allergy_note.strip() if allergy_note and allergy_note.strip() else None
    needs = [DietaryNeed(kind=kind, severity=Severity.ALLERGY, note=note) for kind in allergy_set]
    needs += [
        DietaryNeed(kind=kind, severity=Severity.PREFERENCE)
        for kind in dict.fromkeys(preferences)
        if kind not in allergy_set
    ]
    return tuple(needs)


def resolve_neighborhoods(labels: tuple[str, ...]) -> tuple[str, ...]:
    """Map the multiselect's labels onto the contract, as slugs.

    An empty selection means the same thing as 'Anywhere in San Francisco': the user did not
    narrow it. `PlanRequest` requires at least one entry, so the sentinel is supplied here.

    Labels are translated to slugs, because the slug is what the knowledge base is indexed by.
    Returning the label sent "Hayes Valley" where `hayes-valley` was expected; see
    `neighborhood_slugs`. A label with no slug is passed through unchanged so the backend can
    report it as uncovered rather than having it disappear here.
    """
    if not labels or ANYWHERE_LABEL in labels:
        return (ANYWHERE,)
    mapping = neighborhood_slugs()
    return tuple(mapping.get(label, label) for label in labels)


def build_request(
    *,
    neighborhood_labels: tuple[str, ...],
    party_size: int,
    cuisines: tuple[str, ...],
    preferences: tuple[DietKind, ...],
    allergies: tuple[DietKind, ...],
    allergy_note: str | None,
    budget_min: PriceBand,
    budget_max: PriceBand,
    styles: tuple[DiningStyle, ...],
    style_notes: str | None,
    date: dt.date,
    time: dt.time,
    max_picks: int = 3,
    tz: ZoneInfo = PACIFIC,
) -> PlanRequest:
    """Assemble a validated `PlanRequest` from the form's raw answers."""
    return PlanRequest(
        neighborhoods=resolve_neighborhoods(neighborhood_labels),
        party_size=party_size,
        cuisines=cuisines,
        dietary_needs=build_dietary_needs(
            preferences=preferences, allergies=allergies, allergy_note=allergy_note
        ),
        budget_min=budget_min,
        budget_max=budget_max,
        styles=styles,
        style_notes=style_notes.strip() if style_notes and style_notes.strip() else None,
        when=dt.datetime.combine(date, time, tzinfo=tz),
        max_picks=max_picks,
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _price_label(band: PriceBand) -> str:
    return f"{band.dollars} ({band.name.lower()})"


def render_questionnaire(*, disabled: bool = False) -> PlanRequest | None:
    """Draw the questionnaire and return a request once it is submitted.

    Returns `None` on every rerun where the user has not pressed the button, and also when
    the answers do not validate — in which case the validation message is shown rather than
    swallowed, because a silently-dropped submission is indistinguishable from a hung backend.
    """
    hoods, cuisine_vocab = load_vocabulary()

    with st.form("questionnaire", border=False):
        st.multiselect(
            "Neighborhood",
            options=[ANYWHERE_LABEL, *hoods],
            default=[ANYWHERE_LABEL],
            key="q_neighborhoods",
            help="Leave as 'Anywhere in San Francisco' to search the whole city.",
        )
        col_party, col_picks = st.columns(2)
        with col_party:
            st.number_input("Party size", min_value=1, max_value=40, value=2, key="q_party_size")
        with col_picks:
            st.number_input("Picks wanted", min_value=1, max_value=5, value=3, key="q_max_picks")

        st.multiselect(
            "Cuisines",
            options=cuisine_vocab,
            key="q_cuisines",
            help="Leave empty for no preference. Empty is a real answer, not 'anything goes'.",
        )

        st.select_slider(
            "Budget per head",
            options=list(PriceBand),
            value=(PriceBand.BUDGET, PriceBand.UPSCALE),
            format_func=_price_label,
            key="q_budget",
        )

        st.multiselect(
            "Style",
            options=list(DiningStyle),
            format_func=lambda s: s.value.replace("_", " "),
            key="q_styles",
        )

        col_date, col_time = st.columns(2)
        with col_date:
            st.date_input("Date", value="today", key="q_date")
        with col_time:
            st.time_input("Time", value=dt.time(19, 30), step=1800, key="q_time")
        st.caption("Date and time are San Francisco local (Pacific).")

        # ---- Dietary: two separate controls, deliberately ------------------------
        st.markdown("#### Dietary preferences")
        st.multiselect(
            "Preferences (ethical, religious or taste)",
            options=preference_kinds(),
            format_func=kind_label,
            key="q_preferences",
            help="May be satisfied by evidence we have inferred, which is labelled as "
            "inferred in the results.",
        )

        with st.container(border=True):
            st.markdown("#### :red[Allergies] — a separate question, on purpose")
            st.multiselect(
                ":red[Allergies (medical)]",
                options=allergy_kinds(),
                format_func=kind_label,
                key="q_allergies",
                help="Dietary practices such as halal, kosher and vegan are not allergens and "
                "are not offered here; declare those above.",
            )
            st.text_input(
                "Note for the kitchen (optional)",
                key="q_allergy_note",
                placeholder="e.g. coeliac, cross-contamination matters",
                max_chars=300,
            )
            st.warning(
                "An allergy is treated as a **hard constraint**. We only call it satisfied "
                "on a verified first-party statement from the restaurant. Where we cannot "
                "verify it, we say so and give you the phone number and the exact question "
                "to ask — we never infer that a kitchen is safe.",
                icon="⚠️",
            )

        st.text_input(
            "Anything else?",
            key="q_style_notes",
            placeholder="e.g. somewhere we can hear each other talk",
            max_chars=300,
        )

        submitted = st.form_submit_button(
            "Find somewhere to eat", type="primary", disabled=disabled, use_container_width=True
        )

    if not submitted:
        return None

    budget = st.session_state["q_budget"]
    try:
        return build_request(
            neighborhood_labels=tuple(st.session_state["q_neighborhoods"]),
            party_size=int(st.session_state["q_party_size"]),
            cuisines=tuple(st.session_state["q_cuisines"]),
            preferences=tuple(st.session_state["q_preferences"]),
            allergies=tuple(st.session_state["q_allergies"]),
            allergy_note=st.session_state["q_allergy_note"],
            budget_min=PriceBand(min(budget)),
            budget_max=PriceBand(max(budget)),
            styles=tuple(st.session_state["q_styles"]),
            style_notes=st.session_state["q_style_notes"],
            date=st.session_state["q_date"],
            time=st.session_state["q_time"],
            max_picks=int(st.session_state["q_max_picks"]),
        )
    except ValueError as exc:
        st.error(f"That combination of answers is not valid: {exc}")
        return None
