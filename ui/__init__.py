"""DineWise Streamlit UI.

A **thin HTTP client over the API and nothing else**. The brief requires that the
questionnaire answers pass "through a backend you build", so this package talks to
`dinewise.api` over HTTP and never reaches into the agent graph, the retrieval stack, the
knowledge base, the model gateway or the database.

It does import `dinewise.schemas`, which is correct: the schemas are the shared wire
contract, and parsing responses with the same Pydantic models the API serialises them from
is what stops the UI drifting from the API. `tests/unit/test_ui_render.py` enforces the rest
of that rule with a static `ast` scan over this whole tree.
"""
