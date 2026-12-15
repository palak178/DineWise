"""Recorded fixtures so the UI is demonstrable with no backend running.

Every file in this directory is produced by `generate_fixtures.py`, which builds the real
Pydantic models and dumps them. Do not hand-edit the JSON: regenerate it, so a schema change
breaks the generator loudly instead of leaving a fixture that validates against nothing.
"""

from __future__ import annotations

from pathlib import Path

FIXTURE_DIR = Path(__file__).resolve().parent

CLEAN = "clean_kb_only"
HARD_CASE = "hard_case_party_of_eight"
DEGRADED = "degraded_web_unavailable"

SCENARIO_LABELS: dict[str, str] = {
    CLEAN: "1 · Clean KB-only answer (no escalation)",
    HARD_CASE: "2 · Hard case: party of 8, halal + gluten-free, thin neighborhood, holiday",
    DEGRADED: "3 · Degraded run: web search unavailable, KB-only answer",
}

SCENARIOS: tuple[str, ...] = (CLEAN, HARD_CASE, DEGRADED)


def plan_path(scenario: str) -> Path:
    return FIXTURE_DIR / f"{scenario}.plan.json"


def events_path(scenario: str) -> Path:
    return FIXTURE_DIR / f"{scenario}.events.json"
