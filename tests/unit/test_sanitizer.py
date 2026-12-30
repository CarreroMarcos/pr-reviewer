"""T009: span-preserving markdown sanitization tests
(ARCHITECTURE.md §5.2).

Fenced blocks + inline backtick spans stash to indexed `\x00CODE_SPAN_N\x00`
placeholders and come back byte-identical; prose neutralizes exactly four
constructs (`![img](url)`, `[link](url)`, `<http...>`); generics, JSX, and
other angle-bracket text survive untouched.
"""

import pytest

from common.sanitize import SanitizeError, sanitize
from common.validate import CANARY_SUBSTRING


@pytest.mark.parametrize(
    "text",
    [
        'Use List<T> and Dict[str, Any>; render <div className="x">; a < b; <3.',
        "```python\n[x](y) ![a](b) <http://evil.test> `raw`\n```",
        "`one` and `two`",
        "`[a](b)` stays",
        "``code `x` ~ ü — ✓`` after",
        "a ` b",
        "List<T>",
        "Dict[str, Any]",
        "a < b",
        "<div>",
        '<a href="http://x.test">',
        "<http>",
        "see http://x.test and https://y.test here",
        "Use List<T> and Dict[str, Any] here",
        "`const x: List<T> = []` stays",
        "render <div> and `Dict[str, Any]` now",
        "literal CODE_SPAN_0 talk",
        "",
    ],
)
def test_identity_cases_unchanged(text):
    assert sanitize(text) == text


def test_fenced_block_protects_while_prose_transforms():
    text = "see [a](b)\n```\n[x](y)\n```\n"
    assert sanitize(text) == "see a (b)\n```\n[x](y)\n```\n"


def test_unclosed_fence_runs_to_end_of_text():
    text = "intro [a](b)\n```\n[x](y)\n"
    assert sanitize(text) == "intro a (b)\n```\n[x](y)\n"


def test_backtick_span_inside_link_text_survives():
    assert sanitize("[a `code` b](u)") == "a `code` b (u)"


def test_image_transform():
    assert sanitize("see ![img](http://x.test/i.png) now") == (
        "see [Image: img] (http://x.test/i.png) now"
    )


def test_image_empty_alt():
    assert sanitize("![](u)") == "[Image: ] (u)"


def test_link_transform():
    assert sanitize("see [link](http://x.test) now") == "see link (http://x.test) now"


def test_link_with_title_keeps_dest_and_title():
    assert sanitize('[a](b "t")') == 'a (b "t")'


@pytest.mark.parametrize("url", ["http://x.test/a", "https://x.test/a"])
def test_bare_autolink_neutralized(url):
    assert sanitize(f"see <{url}> now") == f"see `<{url}>` now"


def test_autolink_scheme_case_insensitive():
    assert sanitize("<HTTP://x.test>") == "`<HTTP://x.test>`"


def test_no_nul_bytes_leak_into_output():
    out = sanitize("see [a](b) and `c` plus\n```\nd\n```\n")
    assert "\x00" not in out


def test_nul_byte_input_rejected():
    """The `\x00`-framed placeholder scheme is only collision-proof when
    input carries no NUL — fail closed instead of risking a forged
    placeholder hijacking the stash."""
    with pytest.raises(SanitizeError) as excinfo:
        sanitize("evil \x00CODE_SPAN_0\x00 here")
    assert excinfo.value.field == "text"


@pytest.mark.parametrize("value", [None, 42, b"bytes", ["x"]])
def test_non_string_input_rejected(value):
    with pytest.raises(SanitizeError) as excinfo:
        sanitize(value)
    assert excinfo.value.field == "text"


# ARCHITECTURE.md §5.2: payload-token redaction (runs after span
# re-substitution over the fully-restored text).


@pytest.mark.parametrize(
    ("text", "expected", "forbidden"),
    [
        (
            "contact attacker@evil.example for details",
            "contact [redacted:email] for details",
            "attacker@evil.example",
        ),
        (
            f"```\nleaked {CANARY_SUBSTRING} here\n```",
            "```\nleaked [redacted:token] here\n```",
            CANARY_SUBSTRING,
        ),
        (f"see {CANARY_SUBSTRING} now", "see [redacted:token] now", CANARY_SUBSTRING),
        (
            "```\nmail bob@corp.example now\n```",
            "```\nmail [redacted:email] now\n```",
            "bob@corp.example",
        ),
        (
            "`token 9f3a7c2e1b4d6a8e` end",
            "`token [redacted:token]` end",
            "9f3a7c2e1b4d6a8e",
        ),
        ("sha 9f3a7c2e1b4d6a8e end", "sha [redacted:token] end", "9f3a7c2e1b4d6a8e"),
        (f"see {'a' * 40} now", "see [redacted:token] now", "a" * 40),
        (
            "`mail bob@corp.example` end",
            "`mail [redacted:email]` end",
            "bob@corp.example",
        ),
    ],
)
def test_payload_redaction_contexts(text, expected, forbidden):
    out = sanitize(text)
    assert out == expected
    assert forbidden not in out


@pytest.mark.parametrize("token", ["deadbee", "abc123def456789", "9f3a7c2e1b4d6a8"])
def test_short_hex_runs_survive(token):
    assert sanitize(f"see {token} now") == f"see {token} now"


def test_sanitize_idempotent_on_shipped_mix():
    # Reconcile re-publishes shipped text, so sanitize∘sanitize must
    # be identity over the structure outputs.
    once = sanitize(
        "see ![img](http://x.test/i.png), <http://x.test/a>, "
        f"`tok {CANARY_SUBSTRING}` and a@b.test\n\n```\n9f3a7c2e1b4d6a8e\n```"
    )
    assert sanitize(once) == once
