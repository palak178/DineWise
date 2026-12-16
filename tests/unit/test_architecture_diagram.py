"""The graph diagram in `ARCHITECTURE.md` must be the one the code produces.

`DESIGN.md` claims LangGraph's real contribution here is a topology diagram that is provably
in sync with what runs. A hand-copied diagram makes that claim false the first time a node is
added - and a stale architecture diagram is worse than none, because a reviewer trusts it.
"""

from __future__ import annotations

import pathlib
import re

from dinewise.agents.orchestrator import graph_mermaid

ARCHITECTURE = pathlib.Path(__file__).resolve().parents[2] / "ARCHITECTURE.md"


def _edges(mermaid: str) -> set[str]:
    """Edges only. Styling and the `<p>` wrappers LangGraph emits are presentation."""
    return {
        line.strip().rstrip(";")
        for line in mermaid.splitlines()
        if "-->" in line or "-.->" in line
    }


def _committed_block() -> str:
    text = ARCHITECTURE.read_text(encoding="utf-8")
    match = re.search(r"```mermaid\n(.*?)```", text, re.DOTALL)
    assert match is not None, "ARCHITECTURE.md has no mermaid block"
    return match.group(1)


def test_the_committed_diagram_has_the_same_edges_as_the_graph() -> None:
    assert _edges(_committed_block()) == _edges(graph_mermaid())


def test_the_committed_diagram_names_every_node() -> None:
    block = _committed_block()
    for node in ("planner", "retriever", "researcher", "verifier", "writer"):
        assert node in block, f"{node} is missing from the committed diagram"


def test_the_conditional_edge_is_drawn_as_conditional() -> None:
    """The retriever's two outgoing edges are the escalation decision. Drawn as solid edges
    they would read as "always both", which is the opposite of what the graph does."""
    dotted = {e for e in _edges(_committed_block()) if "-.->" in e}
    assert dotted == {"retriever -.-> researcher", "retriever -.-> verifier"}
