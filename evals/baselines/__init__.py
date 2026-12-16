"""The three baselines, the reference pipeline, and the interface all four share.

`EVAL_PLAN.md` §5 pre-registers why each one exists:

| id | system | the question it answers |
|---|---|---|
| `reference` | the five-node graph | the system under test |
| `b0` | one prompt, the knowledge base in context | does the agent graph beat *just putting it in the context window*? |
| `b1` | full retrieval, no live web | what does live escalation actually buy? |
| `b2` | semantic kNN only, no filters, no verifier | what do hybrid retrieval and deterministic constraint filtering buy? |

**`SYSTEMS` is a type-checked conformance test as well as a registry.** It is annotated
`Mapping[str, PlannerSystem]`, so `mypy --strict` rejects any entry that has drifted from the
protocol — and `evals` is inside mypy's package list precisely so the measuring instrument is
checked as strictly as the thing it measures. `tests/` is not type-checked, so an assertion
written there would not have caught it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from evals.baselines.b0_single_prompt import B0SinglePrompt
from evals.baselines.b1_kb_only import B1KnowledgeBaseOnly
from evals.baselines.b2_vector_only import B2VectorOnly
from evals.baselines.protocol import (
    ContextBudgetReport,
    PlannerSystem,
    RetrievalMode,
    SystemCapabilities,
    SystemRun,
)
from evals.baselines.reference import ReferencePipeline

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "SYSTEMS",
    "B0SinglePrompt",
    "B1KnowledgeBaseOnly",
    "B2VectorOnly",
    "ContextBudgetReport",
    "PlannerSystem",
    "ReferencePipeline",
    "RetrievalMode",
    "SystemCapabilities",
    "SystemRun",
]

SYSTEMS: Mapping[str, PlannerSystem] = {
    system.system_id: system
    for system in (
        ReferencePipeline(),
        B0SinglePrompt(),
        B1KnowledgeBaseOnly(),
        B2VectorOnly(),
    )
}
"""Every system the harness can run, keyed by `system_id`. Built from instances rather than
classes so the key cannot disagree with the object's own `system_id`."""
