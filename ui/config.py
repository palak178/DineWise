"""Configuration for the UI process.

The UI runs as a separate process from the API, so it needs two things that
`dinewise.config.Settings` does not carry: where the API lives, and whether to render from
recorded fixtures instead of a live backend. Hard rule 4 ("only one module reads the
environment") is honoured per process: this module is the only place under `ui/` that looks
at `os.environ` or `sys.argv`, and everything else takes a `UiConfig` as an argument.

Fixture mode is deliberately explicit rather than a silent fallback when the API is
unreachable. A screenshot of recorded data that looks like a live run would be exactly the
kind of quiet dishonesty hard rule 10 exists to prevent, so the mode is chosen, never
inferred, and `app.py` renders a standing banner while it is on.
"""

from __future__ import annotations

import os
import sys

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_API_BASE_URL = "http://localhost:8000"

ENV_API_BASE_URL = "DINEWISE_API_BASE_URL"
ENV_FIXTURE_MODE = "DINEWISE_UI_FIXTURES"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class UiConfig(BaseModel):
    """Everything the UI needs to know about its environment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_base_url: str = DEFAULT_API_BASE_URL
    fixture_mode: bool = False
    poll_interval_s: float = Field(
        default=0.5,
        gt=0.0,
        description="Trace polling interval. 500ms is fast enough to read as live and slow "
        "enough that a Streamlit rerun finishes before the next tick.",
    )
    request_timeout_s: float = Field(default=30.0, gt=0.0)


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in _TRUTHY


def load_config(
    argv: list[str] | None = None,
    environ: dict[str, str] | None = None,
) -> UiConfig:
    """Resolve configuration from CLI flags, then the environment, then defaults.

    CLI wins because `streamlit run ui/app.py -- --fixtures` is what a reviewer will type,
    and having it overridden by a stale env var would be baffling.
    """
    args = sys.argv[1:] if argv is None else argv
    env = dict(os.environ) if environ is None else environ

    base_url = env.get(ENV_API_BASE_URL, DEFAULT_API_BASE_URL)
    fixture_mode = _truthy(env.get(ENV_FIXTURE_MODE))

    for arg in args:
        if arg in {"--fixtures", "--fixture-mode"}:
            fixture_mode = True
        elif arg.startswith("--api-base-url="):
            base_url = arg.split("=", 1)[1]

    return UiConfig(api_base_url=base_url.rstrip("/"), fixture_mode=fixture_mode)
