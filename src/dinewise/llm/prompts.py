"""Loading node prompts from `prompts/`.

Prompts live in markdown files rather than in Python string literals for three reasons that
all turned out to matter:

1. **They are reviewable.** A prompt is a production component, and a diff of a markdown file
   reads like a diff of a specification. The same text embedded in a triple-quoted string
   buried in a node module gets changed without anyone noticing.
2. **They are testable without importing the node.** `tests/unit/test_prompts.py` asserts
   properties of the text itself - that every node prompt states its output contract, that
   none of them tell the model to be helpful at the expense of accuracy, that the injection
   warning is present wherever untrusted content can arrive.
3. **They are versionable independently of code.** A prompt change that moves an eval metric
   should be a commit of its own, so the before/after is attributable.

Separate from `voice.py`, which loads the one document prepended to *every* user-facing
generation. Voice governs how the product speaks; these govern what each step does.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from dinewise.llm.voice import PROMPTS_DIR

__all__ = ["PromptNotFoundError", "available_prompts", "load_prompt", "system_message"]


class PromptNotFoundError(RuntimeError):
    """A node asked for a prompt that is not on disk.

    Fails loudly rather than falling back to a default. A node running on an empty prompt
    would still produce fluent output, and that output would be wrong in ways nothing checks
    for - which is the worst possible failure mode in this system.
    """


@lru_cache(maxsize=32)
def load_prompt(name: str, directory: Path | None = None) -> str:
    """Read `prompts/<name>.md`. Cached, because it is read on every call."""
    base = directory or PROMPTS_DIR
    path = base / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise PromptNotFoundError(f"prompt not found at {path}") from exc
    if not text:
        raise PromptNotFoundError(f"prompt at {path} is empty")
    return text


def system_message(name: str, directory: Path | None = None) -> dict[str, str]:
    """The named prompt as a system message."""
    return {"role": "system", "content": load_prompt(name, directory)}


def available_prompts(directory: Path | None = None) -> tuple[str, ...]:
    """Every prompt on disk, by name. Used by `make check-llm` and by the prompt tests."""
    base = directory or PROMPTS_DIR
    if not base.exists():
        return ()
    return tuple(sorted(p.stem for p in base.glob("*.md")))
