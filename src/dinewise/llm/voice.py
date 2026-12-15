"""The agent's voice, loaded once and injected into every user-facing generation.

The brief asks for a voice that holds "no matter which models sit underneath." That is not
achieved by writing a nice persona paragraph into each prompt - it is achieved by having
exactly one definition, in `prompts/voice.md`, that every generating node prepends. If the
writer and the researcher carried their own copies they would drift within a day, and
switching the active profile from Groq to Gemini would then change the product's tone for
reasons nobody chose.

`prompts/voice.md` is the single source. It is a committed, reviewable artifact rather than
a string literal because it is a specification a human edits, and because the test suite
parses its exemplars and runs them through the citation validator - so the voice spec and
the safety gate cannot contradict each other silently. (They did once: the exemplars named
sources in prose with no `[cN]` markers while the validator required them, which would have
had the model obeying one instruction by violating another.)
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
VOICE_PATH = PROMPTS_DIR / "voice.md"

#: Prepended to the voice document so a model does not mistake the spec for the task.
_VOICE_PREAMBLE = (
    "The following document defines how you speak. It governs tone and phrasing only. "
    "It never licenses a claim: if the evidence bundle does not support a fact, no amount "
    "of voice makes it sayable."
)


class VoiceNotFoundError(FileNotFoundError):
    """`prompts/voice.md` is missing.

    Raised rather than silently falling back to a default persona. A missing voice document
    means the deployment is incomplete, and a product that quietly changes how it talks about
    allergies is worse than one that fails to start.
    """


@lru_cache(maxsize=4)
def load_voice(path: Path | None = None) -> str:
    """Read the voice document. Cached, because it is read on every generation."""
    target = path or VOICE_PATH
    try:
        text = target.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:  # pragma: no cover - exercised via tmp_path in tests
        raise VoiceNotFoundError(f"voice document not found at {target}") from exc
    if not text:
        raise VoiceNotFoundError(f"voice document at {target} is empty")
    return text


def voice_system_message(path: Path | None = None) -> dict[str, str]:
    """The system message carrying the voice, ready to prepend to a message list."""
    return {"role": "system", "content": f"{_VOICE_PREAMBLE}\n\n{load_voice(path)}"}


def with_voice(
    messages: Sequence[Mapping[str, str]],
    *,
    path: Path | None = None,
) -> list[dict[str, str]]:
    """Return `messages` with the voice prepended as the first system message.

    Prepending rather than appending is deliberate: a long evidence bundle in a later message
    should not be the last thing the model reads about how to talk, but neither should the
    voice be able to displace a node's own task instruction, which stays in its own message.
    """
    return [voice_system_message(path), *({**m} for m in messages)]


EXEMPLAR_SECTION = "## Three exemplars"
_EXEMPLAR_SECTION_END = "## Notes for whoever"


def parse_exemplars(text: str | None = None) -> list[str]:
    """Extract the exemplar responses from the voice document.

    Exemplars are blockquoted blocks under `## Three exemplars`. This lives in `src/` rather
    than in the test file because the test suite runs every exemplar through
    `safety.citations.validate_response`, and a second copy of this parser in `tests/` is the
    same drift the import rule exists to prevent - the two would answer differently about what
    an exemplar *is*, and the weaker one would decide whether the suite passes.

    The spec and the gate have contradicted each other once already: the exemplars named
    sources in prose with no `[cN]` markers while the validator required them, so the model
    would have been obeying one instruction by violating the other.
    """
    document = text if text is not None else load_voice()
    if EXEMPLAR_SECTION not in document:
        return []
    body = document.split(EXEMPLAR_SECTION, 1)[1].split(_EXEMPLAR_SECTION_END, 1)[0]

    blocks: list[list[str]] = []
    current: list[str] = []
    for line in body.splitlines():
        if line.startswith(">"):
            current.append(line.lstrip("> ").rstrip())
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return [joined for b in blocks if (joined := " ".join(b).strip())]
