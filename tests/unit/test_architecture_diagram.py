"""Every committed graph diagram must be the one the code produces.

`DESIGN.md` claims LangGraph's real contribution here is a topology diagram that is provably
in sync with what runs. A hand-copied diagram makes that claim false the first time a node is
added - and a stale architecture diagram is worse than none, because a reviewer trusts it.

Both `ARCHITECTURE.md` and `README.md` carry the diagram, so both are checked. A diagram the
suite does not know about is the one that goes stale.
"""

from __future__ import annotations

import pathlib
import re

import pytest

from dinewise.agents.orchestrator import graph_mermaid

ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Every committed file that renders the agent graph.
DIAGRAM_FILES = (ROOT / "docs" / "ARCHITECTURE.md", ROOT / "README.md")


def _edges(mermaid: str) -> set[str]:
    """Edges only. Styling and the `<p>` wrappers LangGraph emits are presentation."""
    return {
        line.strip().rstrip(";") for line in mermaid.splitlines() if "-->" in line or "-.->" in line
    }


def _committed_block(path: pathlib.Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(r"```mermaid\n(.*?)```", text, re.DOTALL)
    assert match is not None, f"{path.name} has no mermaid block"
    return match.group(1)


@pytest.mark.parametrize("path", DIAGRAM_FILES, ids=lambda p: p.name)
def test_the_committed_diagram_has_the_same_edges_as_the_graph(path: pathlib.Path) -> None:
    assert _edges(_committed_block(path)) == _edges(graph_mermaid())


@pytest.mark.parametrize("path", DIAGRAM_FILES, ids=lambda p: p.name)
def test_the_committed_diagram_has_the_graph_direction(path: pathlib.Path) -> None:
    """Direction is part of the generated output, so it is part of what can drift.

    The edge comparison above is blind to it: `graph TD` and `graph LR` hold the same edges,
    so one copy could be flipped by hand and nothing would fail.
    """
    expected = next(
        line.strip() for line in graph_mermaid().splitlines() if line.startswith("graph ")
    )
    assert expected in _committed_block(path)


@pytest.mark.parametrize("path", DIAGRAM_FILES, ids=lambda p: p.name)
def test_the_committed_diagram_names_every_node(path: pathlib.Path) -> None:
    block = _committed_block(path)
    for node in ("planner", "retriever", "researcher", "verifier", "writer"):
        assert node in block, f"{node} is missing from the diagram in {path.name}"


def test_the_edge_reader_would_notice_a_missing_edge() -> None:
    """The comparison above passes vacuously if `_edges` returns nothing. It must not."""
    assert len(_edges(graph_mermaid())) >= 6
