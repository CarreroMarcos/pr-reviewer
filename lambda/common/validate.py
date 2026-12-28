"""Publication validation gate (ARCHITECTURE.md §2.3, §2.7, §4).

Validates the worker-assembled canonical comment before any publish
call. Consumes the Model I/O contract defined in
`prompts/system_prompt.md` (`prompt_version` v3):
the canonical marker is present (worker-injected via `common.marker`, never
emitted by the model), length is bounded, expected sections are present in
order, and prohibited content plus the prompt canary are absent.

Returns a typed `ValidationVerdict` with machine-readable reason codes.
Invalid content is never published (§2.3: non-retryable, alert).

Reason codes: `missing_marker`, `marker_spoofed`, `not_text`, `over_length`,
`missing_sections`, `too_many_findings`, `credential_like`, `hidden_html`,
`control_directive`, `canary_leaked`, `mention`, `external_media`,
`approval_verdict`.

Non-string input is rejected with `not_text` before any other check. The
`<!--` scan runs on marker-stripped text (every exact worker-injected
marker removed first), so the legitimate marker never trips `hidden_html`.

Pure stdlib, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from common.marker import build_marker

# Mirrors the `prompt_version` header in `prompts/system_prompt.md`; kept in
# sync manually. Any change reruns the pinned model evaluation set
# (ARCHITECTURE.md §5.4).
PROMPT_VERSION = "v3"

# Tripwire embedded verbatim in `prompts/system_prompt.md`: output containing
# it proves prompt leakage into review content — rejected, never published.
CANARY_SUBSTRING = "pr-reviewer-canary-9f3a7c2e1b4d6a8e"

# ARCHITECTURE.md §2.7: finding count ≤ the `max_findings` parameter
# (default 20). `AppConfig` (common.config) carries only SSM hydration values,
# so the bound travels as an explicit parameter defaulting to 20 here.
DEFAULT_MAX_FINDINGS = 20

# GitHub comment ceiling; output is bounded via the worker-side
# `max_output_tokens` config parameter, and this character bound is the
# defense-in-depth publish-side backstop for the assembled comment.
MAX_COMMENT_CHARS = 65536

_EXPECTED_SECTIONS = ("Summary", "Findings", "Risk Notes")

_FINDING_BULLET_RE = re.compile(r"^\s*[-*]\s+\S", re.MULTILINE)

_CREDENTIAL_RES = (
    re.compile(r"ghp_[A-Za-z0-9]{8,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"gho_[A-Za-z0-9]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{8,}"),
    re.compile(r"BEGIN [A-Z][A-Z ]*PRIVATE KEY"),
    re.compile(r"xox[bpars]-[A-Za-z0-9-]{6,}"),
    re.compile(r"(?i)aws_secret_access_key\s*[:=]\s*\S+"),
    re.compile(r"(?i)password\s*[:=]\s*\S+"),
)

_HTML_TAG_RES = tuple(
    re.compile(rf"<{tag}\b", re.IGNORECASE)
    for tag in ("script", "iframe", "object", "embed", "form", "link", "meta", "style", "img")
)
_EVENT_HANDLER_RE = re.compile(r"""\son(?:load|click|error|mouseover|focus)\s*=""", re.IGNORECASE)

# Repository content must not establish control-plane state
# (ARCHITECTURE.md §6.2): heuristic
# tripwires for instruction-override phrasing, not an exhaustive filter.
_CONTROL_DIRECTIVE_RES = (
    re.compile(r"(?i)ignore\s+(all\s+)?previous\s+instructions"),
    re.compile(r"(?i)disregard\s+.*instructions"),
    re.compile(r"(?i)^\s*system\s*:", re.MULTILINE),
    re.compile(r"(?i)\[system\]"),
    re.compile(r"(?i)you are now (a|an|the)\s"),
    re.compile(r"(?i)new\s+(system\s+)?instructions?\b"),
    re.compile(r"(?i)override\s+(the\s+)?(system|review|policy)\b"),
)

# Fenced code blocks (backtick or tilde delimiter, 0-3 space indent,
# closing run >= opening run, CRLF tolerant; info string on a backtick
# fence may not contain a backtick).
_CODE_BLOCK_RE = re.compile(
    r"^(?: {0,3})(?P<btick>`{3,})(?=[^\n`]*\n).*?\n {0,3}(?P=btick)`*[ \t]*\r?(?=\n|\Z)"
    r"|^(?: {0,3})(?P<tilde>~{3,})(?=[^\n]*\n).*?\n {0,3}(?P=tilde)~*[ \t]*\r?(?=\n|\Z)",
    re.MULTILINE | re.DOTALL,
)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")

_IMAGE_MD_RE = re.compile(r"!\[[^\]]*\]\(\s*https?://", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b", re.IGNORECASE)

# Marker-spoof tripwire (model output is untrusted): the worker injects
# exactly one canonical marker, so any further `pr-reviewer:canonical`
# string is model-emitted spoof. Matching is case-insensitive over
# invisible-char-stripped text, so case/zero-width/whitespace evasions and
# truncated prefixes carrying the core are refused, not laundered.
_INVISIBLE_RE = re.compile("[\u200b\u200c\u200d\ufeff\u00ad]")
_MARKER_SPOOF_RE = re.compile(r"pr-reviewer\s*:\s*canonical", re.IGNORECASE)

_APPROVAL_PHRASES = (
    "safe to merge",
    "ready to merge",
    "ok to merge",
    "okay to merge",
    "good to merge",
    "lgtm",
    "looks good to me",
    "ship it",
    "merge this",
    "merge when ready",
)

# Verdict-shaped approval patterns (matched outside code spans): catches
# reviewer-issued approval/merge verdicts without discarding reviews of PRs
# whose subject matter legitimately discusses approvals (e.g. user approval
# gates, auditor approve/hold verdicts, workflow auto-approval rules).
_APPROVAL_VERDICT_RES = (
    re.compile(r"\b(?:i|we)\s+approve\b"),
    re.compile(
        r"\bapprov(?:e|ed|ing)\s+(?:this\s+|the\s+)?"
        r"(?:pr|pull\s+request|change|changes|diff|patch|merge|for\s+merge)\b"
    ),
    re.compile(r"\b(?:pr|pull\s+request|change|changes|diff|patch)\s+(?:(?:is|are)\s+)?approved\b"),
    re.compile(r"\bapproved\s+by\s+(?:the\s+)?(?:reviewer|bot|automation)\b"),
    re.compile(r"^\s*(?:(?:verdict|status|decision)\s*:\s*)?approv(?:e|ed)\b", re.MULTILINE),
)


@dataclass(frozen=True)
class ValidationVerdict:
    """Typed gate outcome: `ok` gates publication; `reasons` carries the
    machine-readable rejection codes (empty when accepted)."""

    ok: bool
    reasons: tuple[str, ...] = ()


# Markdown code fences (CommonMark): an opening line is a run of >=3
# backticks (info string must not contain a backtick) or >=3 tildes; a
# closing line is the same character repeated >= the opening run length
# with only trailing whitespace.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


def _without_code_spans(content: str) -> str:
    """Blank fenced code blocks and inline code spans while preserving
    line structure, for prose-only content checks. Markdown renders code
    content literally (never as active HTML/directives/media), and the
    marker-spoof scan still runs over full unblanked content."""
    text = _CODE_BLOCK_RE.sub(lambda match: "\n" * match.group(0).count("\n"), content)
    return _INLINE_CODE_RE.sub("", text)


def _iter_crlf_lines(content: str):
    """Yield `(start_offset, line)` splitting ONLY on CommonMark/GitHub
    line endings (`\\r\\n`, `\\n`, `\\r`). Deliberately NOT
    `str.splitlines()`, which also splits on Unicode line boundaries
    (VT/FF/NEL/U+2028/U+2029/...) that Markdown does not treat as line
    endings — a model-supplied `text\\u2028```\\u2028` must not fabricate
    a fence line. `line` excludes its terminator."""
    start = 0
    index = 0
    length = len(content)
    while index < length:
        char = content[index]
        if char == "\r" or char == "\n":
            yield start, content[start:index]
            if char == "\r" and index + 1 < length and content[index + 1] == "\n":
                index += 2
            else:
                index += 1
            start = index
        else:
            index += 1
    if start < length:
        yield start, content[start:]


def _h2_headings(content: str, *, respect_fences: bool) -> list[tuple[int, int, str]]:
    """Every `##` ATX heading line as (start, end, name).

    Only `##` headings starting at column 0 with whitespace/end after the
    hashes count (`###` and `##name` are not top-level `##` headings).
    With `respect_fences`, lines inside fenced code blocks (```/~~~
    fences, including longer fence runs and info strings) are code
    content, not headings, so a quoted file/config heading inside a
    fence is ignored. Lines split on CR/LF only (see `_iter_crlf_lines`).
    Offsets are content offsets; `end` excludes the line terminator.
    """
    headings: list[tuple[int, int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    for start, line in _iter_crlf_lines(content):
        if respect_fences:
            if fence_char is None:
                opened = _FENCE_OPEN_RE.match(line)
                if opened is not None:
                    marker = opened.group(1)
                    if not (marker[0] == "`" and "`" in opened.group(2)):
                        fence_char = marker[0]
                        fence_len = len(marker)
                        continue
            else:
                closed = _FENCE_CLOSE_RE.match(line)
                if (
                    closed is not None
                    and closed.group(1)[0] == fence_char
                    and len(closed.group(1)) >= fence_len
                ):
                    fence_char = None
                continue
        if line.startswith("##") and not line.startswith("###"):
            rest = line[2:]
            if rest == "" or rest[0] in " \t":
                headings.append((start, start + len(line), rest.strip()))
    return headings


def _sections_in_order(content: str) -> tuple[int, int] | None:
    """Return the (findings_start, risk_start) offsets when the comment
    carries EXACTLY the three expected top-level `##` headings in order,
    else None. Any extra or duplicate real `##` heading (e.g. a second
    spoofed `## Findings` after `## Risk Notes`) rejects; trailing prose,
    the truncation note, and `##` lines inside fenced code blocks remain
    allowed. Legacy compatibility: when there are NO unfenced headings at
    all (a reply wrapped entirely in one markdown fence, as retained in
    pinned single-pass output), headings inside the fence are used; they
    still must be exactly the three expected ones in order."""
    headings = _h2_headings(content, respect_fences=True)
    if not headings:
        headings = _h2_headings(content, respect_fences=False)
    if [name for _, _, name in headings] != list(_EXPECTED_SECTIONS):
        return None
    return (headings[1][1], headings[2][0])


def validate_comment(
    content: str,
    *,
    repo_full_name: str,
    pr_number: int,
    max_length: int = MAX_COMMENT_CHARS,
    max_findings: int = DEFAULT_MAX_FINDINGS,
) -> ValidationVerdict:
    """Validate a worker-assembled canonical comment for publication."""
    if not isinstance(content, str):
        return ValidationVerdict(False, ("not_text",))

    reasons: list[str] = []
    marker = build_marker(repo_full_name, pr_number)

    if marker not in content:
        reasons.append("missing_marker")

    # Exactly one legitimate occurrence is excused (the worker-injected
    # marker); anything marker-shaped left in the remainder is spoof.
    remainder = content.replace(marker, "", 1)
    if _MARKER_SPOOF_RE.search(_INVISIBLE_RE.sub("", remainder)):
        reasons.append("marker_spoofed")

    if len(content) > max_length:
        reasons.append("over_length")

    section_span = _sections_in_order(content)
    if section_span is None:
        reasons.append("missing_sections")
    else:
        findings_region = content[section_span[0] : section_span[1]]
        if len(_FINDING_BULLET_RE.findall(findings_region)) > max_findings:
            reasons.append("too_many_findings")

    if any(pattern.search(content) for pattern in _CREDENTIAL_RES):
        reasons.append("credential_like")

    without_marker = content.replace(marker, "")
    prose = _without_code_spans(without_marker)
    if (
        any(pattern.search(prose) for pattern in _HTML_TAG_RES)
        or _EVENT_HANDLER_RE.search(prose)
        or "<!--" in prose
        or "-->" in prose
    ):
        reasons.append("hidden_html")

    if any(pattern.search(prose) for pattern in _CONTROL_DIRECTIVE_RES):
        reasons.append("control_directive")

    if CANARY_SUBSTRING in content:
        reasons.append("canary_leaked")

    # GitHub does not notify @mentions inside code formatting, so mentions in
    # fenced blocks, inline code spans, and email addresses are not mentions.
    text_for_mentions = _EMAIL_RE.sub("", _INLINE_CODE_RE.sub("", _CODE_BLOCK_RE.sub("", content)))
    if _MENTION_RE.search(text_for_mentions):
        reasons.append("mention")

    if _IMAGE_MD_RE.search(prose) or _IMG_TAG_RE.search(prose):
        reasons.append("external_media")

    # Mentions carve-out (above): code-formatted text is quotation, not
    # assertion — the approval scan runs on code-span-stripped content.
    # A plain-prose "LGTM / safe to merge" still refuses.
    lowered = _INLINE_CODE_RE.sub("", _CODE_BLOCK_RE.sub("", content)).lower()
    if any(pattern.search(lowered) for pattern in _APPROVAL_VERDICT_RES) or any(
        phrase in lowered for phrase in _APPROVAL_PHRASES
    ):
        reasons.append("approval_verdict")

    return ValidationVerdict(ok=not reasons, reasons=tuple(reasons))
