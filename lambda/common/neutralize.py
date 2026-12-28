"""Shared deterministic comment/content neutralization.

Both publish paths run the same deterministic sanitize-and-neutralize pass:

1. `sanitize` (span-preserving): images/links/autolinks neutralized, emails,
   canary and >=16-hex runs redacted.
2. Code-enforced forbidden shapes replaced with typed placeholders: HTML
   tags, HTML comments, event-handler attributes, and control directives
   matching `validate_comment`'s patterns.
3. Bare prose `@tokens` wrapped in inline code spans so they neither ping
   GitHub users nor trip the mention gate.

The multi-agent synthesizer composes model Summary/Risk Notes and code-rendered
Findings sections through `neutralize_section`; the single-pass `build_comment`
runs the same pass over model `review_content` before validation. Pure stdlib,
no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from common.sanitize import sanitize
from common.validate import (
    _CODE_BLOCK_RE,
    _CONTROL_DIRECTIVE_RES,
    _EMAIL_RE,
    _EVENT_HANDLER_RE,
    _INLINE_CODE_RE,
)

_SANITIZE_HTML_TAG_RE = re.compile(
    r"</?(?:script|iframe|object|embed|form|link|meta|style|img)\b", re.IGNORECASE
)
_SANITIZE_HTML_COMMENT_RE = re.compile(r"<!--|-->")
# Non-CR/LF line boundaries (VT/FF/FS/GS/RS/NEL/U+2028/U+2029) are not
# Markdown line endings; normalize them to a single-line placeholder so
# renderer and validator agree and no fake fence/heading line can form.
_LINE_SEPARATORS_RE = re.compile(r"[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_LINE_SEPARATOR_PLACEHOLDER = "[redacted:line-separator]"


def _sub_outside(
    pattern: re.Pattern[str],
    transform: Callable[[str], str],
    text: str,
) -> str:
    """Apply `transform` to every slice of `text` not matched by `pattern`,
    preserving matched spans verbatim."""
    out: list[str] = []
    cursor = 0
    for match in pattern.finditer(text):
        start, end = match.span()
        if start > cursor:
            out.append(transform(text[cursor:start]))
        out.append(match.group(0))
        cursor = end
    if cursor < len(text):
        out.append(transform(text[cursor:]))
    return "".join(out)


_PROSE_AT_TOKEN_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_](?:[A-Za-z0-9_./-]*[A-Za-z0-9_])?")


def _backtick_prose_at_tokens(text: str) -> str:
    """Wrap bare prose `@tokens` (e.g. unbackticked `@with_config` or
    `@dataclass` decorators) in inline code spans before validation.

    Traverses the same span hierarchy as `validate_comment` (fenced code
    blocks → inline code spans → email addresses), leaving each matched
    span byte-identical and wrapping remaining `@identifiers` in single
    backticks so GitHub never parses them as user mentions and the
    publication gate accepts the review.
    """
    return _sub_outside(
        _CODE_BLOCK_RE,
        lambda non_fenced: _sub_outside(
            _INLINE_CODE_RE,
            lambda non_code: _sub_outside(
                _EMAIL_RE,
                lambda prose: _PROSE_AT_TOKEN_RE.sub(r"`\g<0>`", prose),
                non_code,
            ),
            non_fenced,
        ),
        text,
    )


def _neutralize_prose_forbidden(text: str) -> str:
    """Replace forbidden prose shapes, leaving fenced code blocks and
    inline code spans byte-identical (code-formatted HTML/directive text
    is displayed literally by Markdown, never rendered active)."""

    def prose(chunk: str) -> str:
        chunk = _SANITIZE_HTML_COMMENT_RE.sub("[redacted:html-comment]", chunk)
        chunk = _SANITIZE_HTML_TAG_RE.sub("[redacted:html-tag]", chunk)
        chunk = _EVENT_HANDLER_RE.sub("[redacted:event-handler]", chunk)
        for pattern in _CONTROL_DIRECTIVE_RES:
            chunk = pattern.sub("[redacted:control-directive]", chunk)
        return chunk

    return _sub_outside(
        _CODE_BLOCK_RE,
        lambda non_fenced: _sub_outside(_INLINE_CODE_RE, prose, non_fenced),
        text,
    )


def neutralize_section(section: str) -> str:
    """Deterministically sanitize one comment section (or single-pass reply).

    Section text (model Summary/Risk Notes, code-rendered Findings fields,
    and single-pass review content) can carry untrusted model/verifier
    payloads, so run the shared span-preserving sanitizer and then
    neutralize the code-enforced forbidden shapes in prose only — with
    typed placeholders — HTML tags, HTML comments, event-handler
    attributes, and control directives matching `validate_comment`'s
    patterns. Fenced code blocks and inline code spans pass through
    byte-identical."""
    text = _LINE_SEPARATORS_RE.sub(_LINE_SEPARATOR_PLACEHOLDER, section)
    text = sanitize(text)
    text = _neutralize_prose_forbidden(text)
    # Bare prose @tokens would trip validate_comment's mention gate: wrap
    # them in inline code spans (same rule as build_comment always had).
    return _backtick_prose_at_tokens(text)
