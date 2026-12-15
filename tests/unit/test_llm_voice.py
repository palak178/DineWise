"""The voice loader.

The point of these tests is not that a file can be read. It is that there is exactly one
definition of the voice, that it fails loudly when absent, and that it cannot displace a
node's task instruction - the three ways a "consistent voice across models" claim actually
breaks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dinewise.llm.voice import (
    VOICE_PATH,
    VoiceNotFoundError,
    load_voice,
    parse_exemplars,
    voice_system_message,
    with_voice,
)


def test_the_committed_voice_document_loads() -> None:
    text = load_voice()
    assert "well-travelled local friend" in text
    assert VOICE_PATH.exists()


def test_a_missing_voice_document_raises_rather_than_defaulting(tmp_path: Path) -> None:
    """A product that quietly changes how it talks about allergies is worse than one that
    refuses to start."""
    with pytest.raises(VoiceNotFoundError):
        load_voice(tmp_path / "nope.md")


def test_an_empty_voice_document_raises(tmp_path: Path) -> None:
    empty = tmp_path / "voice.md"
    empty.write_text("   \n\n", encoding="utf-8")
    with pytest.raises(VoiceNotFoundError):
        load_voice(empty)


def test_the_voice_is_prepended_not_appended() -> None:
    messages = [
        {"role": "system", "content": "You are the writer."},
        {"role": "user", "content": "go"},
    ]
    out = with_voice(messages)

    assert out[0]["role"] == "system"
    assert "well-travelled local friend" in out[0]["content"]
    # The node's own task instruction must survive, in its own message.
    assert out[1]["content"] == "You are the writer."
    assert out[-1]["content"] == "go"
    assert len(out) == 3


def test_with_voice_does_not_mutate_the_callers_messages() -> None:
    messages = [{"role": "user", "content": "go"}]
    with_voice(messages)
    assert messages == [{"role": "user", "content": "go"}]


def test_the_preamble_denies_the_voice_any_authority_over_facts() -> None:
    """The voice governs tone. A model must not read it as licence to assert something the
    evidence bundle does not carry, which is the failure mode a persona prompt invites."""
    content = voice_system_message()["content"]
    assert "never licenses a claim" in content
    assert "tone and phrasing only" in content


def test_exemplars_parse_from_the_committed_document() -> None:
    exemplars = parse_exemplars()
    assert len(exemplars) == 3, "the voice document is specified to carry three exemplars"
    assert all(e.strip() for e in exemplars)


def test_exemplar_parsing_returns_empty_when_the_section_is_renamed() -> None:
    """Fails closed, so the citation-agreement test in test_safety_citations.py cannot pass
    vacuously if someone restructures the document."""
    assert parse_exemplars("# Voice\n\nNo exemplar section here.") == []


def test_the_abstention_exemplar_teaches_the_whole_required_behaviour() -> None:
    """The brief singles out saying plainly that you cannot verify something, and the
    dietary rule says an unverified allergy must come with the phone number *and* the
    question to ask. An exemplar that admits uncertainty but stops there would teach half
    the behaviour, which is the half that does not help the diner.

    Asserted on substance rather than on a phrase: an earlier version of this test matched
    the literal string "cannot confirm" and failed against "could not confirm", which is a
    test about wording, not about behaviour.
    """
    joined = " ".join(parse_exemplars()).lower()

    assert "could not confirm" in joined, "the voice must model admitting uncertainty"
    assert "not going to infer" in joined, "it must refuse inference, not just note the gap"
    assert "+1 555 555" in joined, "it must hand over a phone number"
    assert "ask whether" in joined, "and the exact question to ask"
