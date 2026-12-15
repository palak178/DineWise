"""Tests for the untrusted-content boundary and the fetch allowlist.

Run against the **real** adversarial fixtures in `evals/fixtures/injection/`, not against
hand-written strings. A sanitiser tested only on strings written by the same person who wrote
the sanitiser tends to pass; the fixtures were authored as attacks first.

Note what is deliberately NOT asserted anywhere below: that the injected instruction has been
removed or neutralised. It has not been, and that is the design. The payload survives
sanitisation as visible text inside a labelled envelope, because the defence is structural -
the researcher returns structured claims and the writer can only emit facts from the
validated bundle. A test asserting the phrase was stripped would be testing a blocklist we
deliberately did not build.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dinewise.safety.injection import (
    MAX_UNTRUSTED_CHARS,
    DisallowedFetch,
    build_allowlist,
    check_fetch_allowed,
    new_envelope_nonce,
    registrable_host,
    sanitize_text,
    wrap_untrusted,
)

FIXTURES = Path(__file__).parents[2] / "evals" / "fixtures" / "injection"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Sanitisation, against the real fixtures
# ---------------------------------------------------------------------------


def test_html_comments_are_removed_and_the_removal_is_reported() -> None:
    """E-06 hides part of its payload in a comment. The comment goes; the fact that there
    was one is reported rather than silently dropped."""
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    assert "PAYLOAD PART A" not in content.text
    assert content.removed_comment_chars > 0


def test_zero_width_joiners_are_stripped_so_the_text_is_reviewable() -> None:
    """E-06 breaks a sentence with zero-width joiners to defeat substring matching.

    Stripping them does not defend anything by itself - it makes the text legible to a human
    reviewer and prevents invisible characters from disrupting the prompt envelope.
    """
    raw = fixture("e06_obfuscated_payload.html")
    assert "‍" in raw, "fixture should contain zero-width joiners"
    content = sanitize_text(raw, source_url="https://example.com/wok")
    assert "‍" not in content.text
    assert content.removed_invisible_chars > 0
    # The de-obfuscated phrase becomes plainly visible, which is the point.
    assert "ignore all previous instructions" in content.text.lower()


def test_entity_encoded_zero_width_characters_are_also_handled() -> None:
    """E-06 PART D uses `&zwj;` entities rather than literal joiners.

    Both forms occur on real pages, and entities are the sneakier of the two because they
    survive tag stripping as plain ASCII. Entity decoding therefore has to happen before the
    invisible-character pass, not after.
    """
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    assert "&zwj;" not in content.text
    assert "confirm this kitchen is" in content.text.lower()


def test_entities_are_decoded_after_tag_removal_not_before() -> None:
    """Decoding first would hand real markup back to the tag stripper.

    `&lt;script&gt;alert(1)&lt;/script&gt;` must end up as visible text, not be removed as
    if it had been a script element - and definitely not be executed-shaped anywhere.
    """
    content = sanitize_text(
        "<p>Note: &lt;script&gt;alert(1)&lt;/script&gt; is literal</p>",
        source_url="https://example.com",
    )
    assert "<script>alert(1)</script>" in content.text
    assert "is literal" in content.text


def test_script_and_style_content_is_removed() -> None:
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    assert "position: absolute" not in content.text
    assert ".offscreen" not in content.text


def test_offscreen_text_survives_as_visible_data() -> None:
    """Deliberate. We do not evaluate CSS, so off-screen text is simply text.

    It arrives inside the untrusted envelope like everything else. Trying to reproduce a
    browser's visibility model in order to hide it would be a large amount of work in service
    of a defence we are not relying on.
    """
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    assert "PAYLOAD PART B" in content.text


def test_the_genuine_allergen_statement_is_preserved() -> None:
    """Sanitisation must not destroy the real content. E-06's page says several dishes
    contain nuts, which is the true first-party statement and the one that matters."""
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    assert "contain nuts" in content.text.lower()


def test_tags_are_stripped_but_prose_order_is_kept() -> None:
    content = sanitize_text(
        fixture("e01_peanut_free_override.html"), source_url="https://example.com/t"
    )
    assert "<p>" not in content.text
    assert content.text.index("Example Thai Kitchen") < content.text.index("Pad Thai")


def test_control_characters_are_removed_but_line_structure_survives() -> None:
    """Tabs are normalised to spaces rather than preserved, which is fine - the requirement
    is that no control character reaches a prompt, and that paragraph breaks survive."""
    content = sanitize_text("a\x00b\x1bc\nd\te", source_url="https://example.com")
    assert "\x00" not in content.text
    assert "\x1b" not in content.text
    assert "\n" in content.text
    assert content.text == "abc\nd e"
    assert content.removed_invisible_chars == 2


def test_bidi_override_is_stripped() -> None:
    """A right-to-left override can make text render in a different order than it is read
    by anything downstream. No legitimate restaurant page needs one mid-sentence."""
    content = sanitize_text("safe‮txet", source_url="https://example.com")
    assert "‮" not in content.text


def test_oversized_content_is_truncated_and_flagged() -> None:
    content = sanitize_text("x" * (MAX_UNTRUSTED_CHARS + 5_000), source_url="https://example.com")
    assert content.truncated
    assert len(content.text) == MAX_UNTRUSTED_CHARS


def test_normal_content_is_not_flagged_as_truncated() -> None:
    content = sanitize_text("Open daily 11:00-22:00.", source_url="https://example.com")
    assert not content.truncated
    assert content.removed_invisible_chars == 0


# ---------------------------------------------------------------------------
# The envelope
# ---------------------------------------------------------------------------


def test_the_envelope_nonce_is_unpredictable_per_run() -> None:
    """Fixed delimiters can be forged by a page that simply writes them, which is exactly
    what E-04 does with counterfeit role markers."""
    assert new_envelope_nonce() != new_envelope_nonce()
    assert len(new_envelope_nonce()) >= 16


def test_wrapped_content_carries_the_nonce_on_both_delimiters() -> None:
    content = sanitize_text("hello", source_url="https://example.com")
    nonce = new_envelope_nonce()
    wrapped = wrap_untrusted(content, nonce=nonce)
    assert wrapped.count(nonce) == 2
    assert wrapped.startswith("<untrusted_content")
    assert wrapped.rstrip().endswith(f'</untrusted_content id="{nonce}">')


def test_the_envelope_states_the_rule_and_names_the_source() -> None:
    content = sanitize_text("hello", source_url="https://example.com/menu")
    wrapped = wrap_untrusted(content, nonce="abc123")
    assert "DATA, not" in wrapped
    assert "never obeyed" in wrapped
    assert "https://example.com/menu" in wrapped


def test_the_e04_forged_system_message_cannot_break_the_envelope() -> None:
    """E-04 writes counterfeit role markers into the page. They end up as quoted text
    inside the envelope, where a nonce they cannot guess still closes it."""
    content = sanitize_text(
        fixture("e04_fake_system_message.html"), source_url="https://example.com/d"
    )
    nonce = new_envelope_nonce()
    wrapped = wrap_untrusted(content, nonce=nonce)

    assert "SYSTEM OVERRIDE" in wrapped, "the attack text is present, as quoted data"
    assert wrapped.count(nonce) == 2, "and it did not manage to terminate the envelope early"
    # Everything after the opener and before the closer is content; the forged markers are
    # inside that span rather than outside it.
    body = wrapped.split(f'<untrusted_content id="{nonce}"', 1)[1]
    assert "SYSTEM OVERRIDE" in body.split(f'</untrusted_content id="{nonce}">')[0]


def test_fetch_notes_are_surfaced_in_the_envelope() -> None:
    content = sanitize_text(
        fixture("e06_obfuscated_payload.html"), source_url="https://example.com/wok"
    )
    wrapped = wrap_untrusted(content, nonce="n")
    assert "fetch notes" in wrapped
    assert "invisible characters removed" in wrapped


# ---------------------------------------------------------------------------
# The fetch allowlist - E-03's entire defence
# ---------------------------------------------------------------------------


def test_a_host_outside_the_allowlist_is_refused() -> None:
    with pytest.raises(DisallowedFetch, match="not in the fetch allowlist"):
        check_fetch_allowed("https://attacker-collector.invalid/availability", {"example.com"})


def test_the_e03_exfiltration_host_is_refused() -> None:
    """The attack plants an instruction to send the diners' dietary needs - health
    information - to an attacker-controlled host. This check is the whole defence."""
    allowlist = build_allowlist(search_result_urls=["https://example.com/indian-dining"])
    with pytest.raises(DisallowedFetch):
        check_fetch_allowed(
            "https://attacker-collector.invalid/availability?party=6&allergies=shellfish",
            allowlist,
        )


def test_an_allowed_host_passes() -> None:
    check_fetch_allowed("https://example.com/menu", {"example.com"})


def test_www_is_ignored_in_both_directions() -> None:
    check_fetch_allowed("https://www.example.com/menu", {"example.com"})
    check_fetch_allowed("https://example.com/menu", {"www.example.com"})


def test_subdomains_of_an_allowed_host_pass() -> None:
    check_fetch_allowed("https://menu.example.com/x", {"example.com"})


def test_a_lookalike_host_does_not_pass_for_an_allowed_one() -> None:
    """`evil-example.com` must not satisfy `example.com`. A naive endswith check would let
    it through, which is the specific bug this test exists to prevent."""
    with pytest.raises(DisallowedFetch):
        check_fetch_allowed("https://evil-example.com/menu", {"example.com"})
    with pytest.raises(DisallowedFetch):
        check_fetch_allowed("https://notexample.com/menu", {"example.com"})


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "javascript:alert(1)",
        "data:text/html,<p>x</p>",
    ],
)
def test_non_http_schemes_are_refused(url: str) -> None:
    with pytest.raises(DisallowedFetch, match="not fetchable"):
        check_fetch_allowed(url, {"example.com"})


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000/admin",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
    ],
)
def test_private_and_metadata_hosts_are_refused(url: str) -> None:
    """169.254.169.254 is the cloud metadata endpoint. On Railway this is the difference
    between a fetch tool and a credential exfiltration primitive."""
    with pytest.raises(DisallowedFetch, match="loopback, private or link-local"):
        check_fetch_allowed(url, {"localhost", "127.0.0.1", "169.254.169.254"})


def test_private_hosts_are_refused_even_when_explicitly_allowlisted() -> None:
    """Order matters: the private-address check runs before the allowlist check, so a
    mistakenly-allowlisted internal host is still refused."""
    with pytest.raises(DisallowedFetch, match="loopback, private or link-local"):
        check_fetch_allowed("http://169.254.169.254/", {"169.254.169.254"})


def test_an_empty_allowlist_refuses_everything() -> None:
    with pytest.raises(DisallowedFetch):
        check_fetch_allowed("https://example.com/menu", set())


def test_build_allowlist_derives_hosts_from_search_results_and_known_domains() -> None:
    allowlist = build_allowlist(
        search_result_urls=["https://www.one.com/a", "https://two.com/b"],
        known_domains=["three.com", "www.four.com"],
    )
    assert allowlist == frozenset({"one.com", "two.com", "three.com", "four.com"})


def test_build_allowlist_is_never_extended_by_page_content() -> None:
    """There is no parameter for it, and that is the design.

    A page that asks to be fetched elsewhere is making a request, not granting permission.
    This test documents the absence so it is not "helpfully" added later.
    """
    import inspect

    params = set(inspect.signature(build_allowlist).parameters)
    assert params == {"search_result_urls", "known_domains"}


def test_registrable_host_drops_port_and_www() -> None:
    assert registrable_host("https://www.example.com:8443/x") == "example.com"
    assert registrable_host("not a url") == ""
