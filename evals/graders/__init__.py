"""Graders: the instruments that turn a run into a number.

Three kinds, in the order they run and in descending order of trust:

1. **`deterministic`** — code. Recomputes every hard constraint from the knowledge base
   rather than trusting what the agent asserted. Cheap, exact, and runs in CI.
2. **`judge`** — an LLM scoring one dimension per call against a written rubric, quoting the
   spans it scored on so the judge is itself auditable.
3. **human review** — a committed file of actual written judgments, not a described process.

The order is not incidental: a judge that disagrees with the deterministic grader about a
hard constraint is wrong by construction, and knowing that costs nothing once the cheap check
has already run.
"""

from __future__ import annotations
