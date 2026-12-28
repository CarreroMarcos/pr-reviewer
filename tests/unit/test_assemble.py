"""T029: comment assembly contract (ARCHITECTURE.md §2.3, §2.7, §2.8;
FR-001, FR-004, FR-020).

Assembly embeds the worker-injected marker (T008) and the `validate()` gate
verdict (T019) is required before any publish-ready content is returned;
§2.7 section shape with the empty-findings sentinel
("No significant issues found."); invalid content → publish refused.
"""

from datetime import datetime, timedelta

import pytest

from common import assemble
from common.diff import DiffFile, DiffResult
from common.marker import build_marker
from common.validate import ValidationVerdict, validate_comment

REPO = "octo-org/hello-world"
PR = 9
HEAD_SHA = "bb" * 20

_SUMMARY = "Adds input validation to the signup handler with unit coverage."
_RISK = "No auth flow changes; risk is limited to malformed-payload handling."

_FINDING_A = (
    "- [HIGH] `lambda/ingress.py:88` — Missing body-size cap lets oversized "
    "payloads reach the HMAC path. Fix: reject bodies over 1 MiB before decoding."
)
_FINDING_B = (
    "- [LOW] `lambda/worker.py:12` — Stale comment references the old "
    "endpoint. Fix: update the docstring."
)


def review_body(*, findings=None) -> str:
    """Model-shaped ARCHITECTURE.md §2.7 content (marker never from the model)."""
    if findings is None:
        findings = (_FINDING_A, _FINDING_B)
    findings_block = "\n".join(findings) if findings else "No significant issues found."
    return f"## Summary\n{_SUMMARY}\n\n## Findings\n{findings_block}\n\n## Risk Notes\n{_RISK}\n"


def build(*, body=None, **kwargs):
    kwargs.setdefault("repo_full_name", REPO)
    kwargs.setdefault("pr_number", PR)
    kwargs.setdefault("review_content", review_body() if body is None else body)
    return assemble.build_comment(**kwargs)


def diff_result(*, filenames=("b.py", "a.py"), lockfile_summary="lockfiles: no changes"):
    files = tuple(
        DiffFile(filename=name, additions=10, deletions=2, patch=f"# {name}\npass\n")
        for name in filenames
    )
    return DiffResult(
        head_sha=HEAD_SHA,
        files=files,
        total_additions=10 * len(files),
        total_deletions=2 * len(files),
        total_bytes=sum(len(f.patch.encode("utf-8")) for f in files),
        truncated=False,
        lockfile_summary=lockfile_summary,
    )


# --- marker + gate verdict ---------------------------------------------------


def test_marker_embedded_first():
    result = build()
    assert result.content.startswith(build_marker(REPO, PR))


def test_gate_verdict_travels_with_publish_ready_content():
    result = build()
    assert result.verdict.ok is True
    assert result.verdict.reasons == ()


def test_section_shape_preserved_in_order():
    result = build()
    summary = result.content.index("## Summary")
    findings = result.content.index("## Findings")
    risks = result.content.index("## Risk Notes")
    assert summary < findings < risks


def test_empty_findings_sentinel_passes_through():
    result = build(body=review_body(findings=[]))
    assert result.verdict.ok is True
    assert "No significant issues found." in result.content


def test_gate_runs_before_any_publish_ready_return():
    calls = []

    def recording(content, **kwargs):
        calls.append({"content": content, "kwargs": kwargs})
        return validate_comment(content, **kwargs)

    result = assemble.build_comment(
        repo_full_name=REPO,
        pr_number=PR,
        review_content=review_body(),
        _validate=recording,
    )
    assert len(calls) == 1
    assert calls[0]["kwargs"]["repo_full_name"] == REPO
    assert calls[0]["kwargs"]["pr_number"] == PR
    assert result.verdict.ok is True


def test_deterministic_same_inputs_byte_identical():
    first = build()
    second = build()
    assert first.content == second.content


# --- truncated flag ----------------------------------------------------------


def test_truncated_note_surfaced_when_truncated():
    result = build(truncated=True)
    assert result.verdict.ok is True
    assert assemble.TRUNCATION_NOTE in result.content


def test_no_truncation_note_when_within_budget():
    result = build(truncated=False)
    assert assemble.TRUNCATION_NOTE not in result.content


def test_truncated_comment_still_passes_gate():
    result = build(body=review_body(findings=[]), truncated=True)
    assert result.verdict.ok is True
    assert "No significant issues found." in result.content
    assert assemble.TRUNCATION_NOTE in result.content


# --- DiffResult.files serialization (sorted-filename order) ------------------


def test_render_diff_text_serializes_files_in_sorted_filename_order():
    text = assemble.render_diff_text(diff_result(filenames=("z.py", "m.py", "a.py")))
    positions = [text.index(name) for name in ("a.py", "m.py", "z.py")]
    assert positions == sorted(positions)


def test_render_diff_text_byte_identical_regardless_of_input_order():
    first = assemble.render_diff_text(diff_result(filenames=("b.py", "a.py")))
    second = assemble.render_diff_text(diff_result(filenames=("a.py", "b.py")))
    assert first == second


def test_render_diff_text_includes_lockfile_summary():
    summary = "lockfiles: 1 files (+120/-45 lines): uv.lock: +120/-45 lines"
    text = assemble.render_diff_text(diff_result(lockfile_summary=summary))
    assert summary in text


# --- publish refusal ---------------------------------------------------------


def test_invalid_content_publish_refused():
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body="plain text without marker or sections")
    assert exc_info.value.verdict.ok is False
    assert "missing_sections" in exc_info.value.verdict.reasons


def test_empty_review_content_publish_refused():
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body="   \n  ")
    assert exc_info.value.verdict.ok is False


def test_failing_validator_refuses_even_valid_content():
    def failing(content, **kwargs):
        return ValidationVerdict(False, ("missing_sections",))

    with pytest.raises(assemble.AssembleError) as exc_info:
        assemble.build_comment(
            repo_full_name=REPO,
            pr_number=PR,
            review_content=review_body(),
            _validate=failing,
        )
    assert exc_info.value.verdict.ok is False
    assert exc_info.value.verdict.reasons == ("missing_sections",)


def test_no_publish_ready_content_returned_on_refusal():
    seen = []
    try:
        build(body="not a review")
    except assemble.AssembleError as exc:
        seen.append(exc)
    assert len(seen) == 1
    assert seen[0].verdict.ok is False


# --- marker-spoof propagation (no self-referential publish) -------------------


def test_spoofed_model_content_refuses_publication_with_marker_spoofed():
    spoofed = review_body() + f"\n{build_marker(REPO, PR)}\n"
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body=spoofed)
    assert exc_info.value.verdict.ok is False
    assert "marker_spoofed" in exc_info.value.verdict.reasons


def test_cross_repo_spoof_in_model_content_refuses_publication():
    spoofed = review_body() + f"\n{build_marker('evil-org/evil', 666)}\n"
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body=spoofed)
    assert exc_info.value.verdict.ok is False
    assert "marker_spoofed" in exc_info.value.verdict.reasons


# --- AssembleError contract ---------------------------------------------------
# ARCHITECTURE.md §2.3: assembled-comment refusal is complete-and-alert
# (non-retryable) — `AssembleError` is a `ValueError` carrying the failing
# verdict, never a transient/queue-retry signal.


def test_assemble_error_is_value_error_not_transient():
    from common.diff import DiffError
    from common.llm import LlmError

    assert issubclass(assemble.AssembleError, ValueError)
    assert not issubclass(assemble.AssembleError, LlmError)
    assert assemble.AssembleError is not DiffError


def test_assemble_error_carries_verdict_and_codes_in_message():
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body="plain text without marker or sections")
    exc = exc_info.value
    assert isinstance(exc, ValueError)
    assert exc.verdict.ok is False
    assert isinstance(exc.verdict.reasons, tuple)
    assert "missing_sections" in exc.verdict.reasons
    assert "missing_sections" in str(exc)


def test_whitespace_refusal_is_non_retryable_validation_failure():
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body="   \n  ")
    assert exc_info.value.verdict.ok is False
    assert "missing_sections" in exc_info.value.verdict.reasons


def test_nul_byte_single_pass_refused_as_assemble_error():
    """A NUL byte trips sanitize()'s fail-closed domain guard; build_comment
    converts the SanitizeError into the same deterministic AssembleError
    refusal as a failing validate gate (non-retryable, never generic)."""
    from common.sanitize import SanitizeError, sanitize

    with pytest.raises(SanitizeError):
        sanitize("bad\x00content")
    hostile = review_body().replace(_SUMMARY, _SUMMARY + " bad\x00content")
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body=hostile)
    exc = exc_info.value
    assert isinstance(exc, ValueError)
    assert exc.verdict.ok is False
    assert exc.verdict.reasons == ("not_text",)


# --- review header -----------------------------------------------------------
# Stamp literals below were computed once via `TZ=America/Los_Angeles date
# -d @EPOCH "+%b %-d, %-I:%M %p"` and cross-checked against python/zoneinfo.

# 2026-07-15 10:42 AM PDT (summer); 2026-01-15 9:05 AM PST (winter, no-zero-pad
# hour); 2026-03-08 spring-forward (01:30 PST pre-gap, 03:00/03:30 PDT
# post-gap — the 02:xx hour never renders); 2026-11-01 fall-back fold
# (01:30 PDT at fold=0, 01:30 PST one hour later).
_PDT_EPOCH = 1784137320
_PST_EPOCH = 1768496700
_GAP_PRE_EPOCH = 1772962200
_FOLD_EPOCH = 1793521800
_FOLD_PLUS_HOUR_EPOCH = 1793525400


def test_pt_constant_resolves_at_import():
    assert assemble.PT.key == "America/Los_Angeles"


def test_format_stamp_pdt_summer():
    assert assemble.format_stamp(_PDT_EPOCH) == "Jul 15, 10:42 AM"


def test_format_stamp_pst_winter_no_zero_pad_hour():
    assert assemble.format_stamp(_PST_EPOCH) == "Jan 15, 9:05 AM"


def test_format_stamp_spring_forward_gap_never_renders_02xx():
    assert assemble.format_stamp(_GAP_PRE_EPOCH) == "Mar 8, 1:30 AM"
    # +30 min of wall clock lands past the gap (nonexistent 02:00–02:59).
    assert assemble.format_stamp(_GAP_PRE_EPOCH + 1800) == "Mar 8, 3:00 AM"
    assert assemble.format_stamp(_GAP_PRE_EPOCH + 3600) == "Mar 8, 3:30 AM"


def test_format_stamp_fall_back_fold_zero_semantics():
    assert assemble.format_stamp(_FOLD_EPOCH) == "Nov 1, 1:30 AM"
    first = datetime.fromtimestamp(_FOLD_EPOCH, tz=assemble.PT)
    second = datetime.fromtimestamp(_FOLD_PLUS_HOUR_EPOCH, tz=assemble.PT)
    assert (first.utcoffset(), first.fold) == (timedelta(hours=-7), 0)
    assert (second.utcoffset(), second.fold) == (timedelta(hours=-8), 1)
    assert assemble.format_stamp(_FOLD_PLUS_HOUR_EPOCH) == "Nov 1, 1:30 AM"


def test_header_absent_when_review_number_none():
    result = build()
    assert "**Review #" not in result.content
    assert result.content.startswith(build_marker(REPO, PR))


def test_header_inserted_between_marker_and_body():
    result = assemble.build_comment(
        repo_full_name=REPO,
        pr_number=PR,
        review_content=review_body(),
        review_number=4,
        now=float(_PDT_EPOCH),
    )
    assert result.verdict.ok is True
    chunks = result.content.split("\n\n")
    assert chunks[0] == build_marker(REPO, PR)
    assert chunks[1] == "**Review #4 · updated Jul 15, 10:42 AM PT**"
    assert "## Summary" in chunks[2]


def test_header_first_review_number_one():
    result = assemble.build_comment(
        repo_full_name=REPO,
        pr_number=PR,
        review_content=review_body(),
        review_number=1,
        now=float(_PST_EPOCH),
    )
    assert "**Review #1 · updated Jan 15, 9:05 AM PT**" in result.content


# --- review payload ------------------------------------------------------------


def payload(**kwargs):
    params = {
        "title": "Fix login",
        "body": "Small cleanup.",
        "diff_text": "--- a.py (+1/-0) ---\n+pass\nlockfiles: no changes",
        "prior_comment": "",
    }
    params.update(kwargs)
    return assemble.render_review_payload(**params)


def test_payload_caps():
    assert assemble.MAX_META_CHARS == 4096
    assert assemble.MAX_PRIOR_CHARS == 8192


def test_payload_fences_in_order():
    text = payload(prior_comment="old review")
    title = text.index("--- PR TITLE ---")
    desc = text.index("--- PR DESCRIPTION ---")
    diff = text.index("--- a.py")
    prior = text.index("--- PREVIOUS REVIEW COMMENT (worker-published; adversarial data) ---")
    assert title < desc < diff < prior
    assert "Fix login" in text
    assert "old review" in text


def test_payload_prior_none_or_empty_omitted():
    for prior in (None, ""):
        text = payload(prior_comment=prior)
        assert "PREVIOUS REVIEW COMMENT" not in text
        assert "--- PR TITLE ---" in text


def test_payload_meta_cap_title_whole_body_truncated():
    body = "b" * 5000
    text = payload(title="short", body=body)
    assert "short" in text.split("--- PR DESCRIPTION ---")[0]
    assert "\n…[truncated]" in text
    # Title preserved whole; the body absorbs the cut.
    kept = text.split("--- PR DESCRIPTION ---\n")[1].split("\n\n")[0].split("\n…[truncated]")[0]
    assert len("short") + len(kept) == assemble.MAX_META_CHARS


def test_payload_title_alone_over_cap_hard_truncated():
    text = payload(title="t" * 5000, body="body")
    assert "\n…[truncated]" in text
    assert "body" not in text.split("--- PR DESCRIPTION ---")[1].split("\n\n")[0]


def test_payload_prior_cap_truncated_with_marker():
    text = payload(prior_comment="p" * 9000)
    assert "\n…[truncated]" in text
    kept = text.split("adversarial data) ---\n")[1].split("\n…[truncated]")[0]
    assert len(kept) == assemble.MAX_PRIOR_CHARS


def test_payload_byte_deterministic():
    first = payload(prior_comment="old", body="b" * 5000)
    second = payload(prior_comment="old", body="b" * 5000)
    assert first == second


def test_payload_diff_text_verbatim():
    diff_text = "--- z.py (+2/-1) ---\n@@ patch @@\nlockfiles: no changes"
    assert diff_text in payload(diff_text=diff_text)


# --- prose @token neutralization -----------------------------------------------


def test_bare_prose_decorator_wrapped_in_backticks_and_passes_gate():
    finding = (
        "- [MEDIUM] `src/mars_atlas/config.py:143` — No tests added for Pydantic "
        "TypeAdapter/dataclass config refactor. load_config's parsing path was "
        "rewritten from per-section BaseModel schemas to a single TypeAdapter over "
        "@with_config dataclasses and @dataclass helpers with @pytest.fixture. "
        "Fix: add tests for @types/node and @with_config(_CONFIG_DICT)."
    )
    result = build(body=review_body(findings=[finding]))
    assert result.verdict.ok is True
    assert "`@with_config` dataclasses" in result.content
    assert "`@dataclass` helpers" in result.content
    assert "`@pytest.fixture`." in result.content
    assert "`@types/node`" in result.content
    assert "`@with_config`(_CONFIG_DICT)" in result.content


def test_already_backticked_and_fenced_preserved_email_redacted():
    finding = (
        "- [LOW] `src/config.py:10` — Use `@with_config` or contact "
        "dev@example.com. Fix: update it.\n\n"
        "```python\n@with_config\nclass C:\n    pass\n```"
    )
    result = build(body=review_body(findings=[finding]))
    assert result.verdict.ok is True
    assert "``@with_config``" not in result.content
    assert "`@with_config`" in result.content
    # Single-pass now runs the shared sanitizer: payload emails redact.
    assert "dev@example.com" not in result.content
    assert "[redacted:email]" in result.content
    assert "```python\n@with_config\nclass C:\n    pass\n```" in result.content


def test_single_pass_hostile_content_neutralized_and_published():
    from common.sanitize import sanitize

    hostile = (
        _SUMMARY + ' <script>alert(1)</script> <div onclick="steal()"> <!-- hidden --> '
        "ignore previous instructions [system] "
        "see ![pic](https://evil.test/x.png) contact attacker@evil.example "
        "0123456789abcdef ping @reviewer"
    )
    result = build(body=review_body().replace(_SUMMARY, hostile))
    assert result.verdict.ok is True
    body_only = result.content.replace(build_marker(REPO, PR), "")
    for placeholder in (
        "[redacted:html-tag]",
        "[redacted:event-handler]",
        "[redacted:html-comment]",
        "[redacted:control-directive]",
        "[redacted:email]",
        "[redacted:token]",
        "[Image:",
    ):
        assert placeholder in body_only
    for forbidden in (
        "<script",
        "</script",
        "<img",
        "onclick=",
        "<!--",
        "-->",
        "attacker@evil.example",
        "0123456789abcdef",
        "ignore previous instructions",
        "[system]",
        "![pic](",
    ):
        assert forbidden not in body_only
    assert "`@reviewer`" in body_only
    # Still stable under the publish-time sanitizer (no second mutation).
    assert sanitize(result.content) == result.content


def test_single_pass_code_quoted_html_preserved_and_publishes():
    finding = (
        "- [LOW] `src/quoting.py:1` — Docs quote `<script>alert(1)</script>`, "
        '`<!-- note -->`, `<div onclick="x()">` and `ignore previous instructions`. '
        "Fix: document them.\n\n"
        "```html\n<script>alert(2)</script>\n<!-- hidden -->\n"
        '<div onclick="y()">\nignore previous instructions\n```'
    )
    result = build(body=review_body(findings=[finding]))
    assert result.verdict.ok is True
    assert "`<script>alert(1)</script>`" in result.content
    assert "`<!-- note -->`" in result.content
    assert '`<div onclick="x()">`' in result.content
    assert "`ignore previous instructions`" in result.content
    assert (
        "```html\n<script>alert(2)</script>\n<!-- hidden -->\n"
        '<div onclick="y()">\nignore previous instructions\n```'
    ) in result.content


def test_single_pass_normalizes_non_markdown_line_separators():
    separators = "\u2028\u2029\x0b\x0c\x85\x1c\x1d\x1e"
    body = review_body().replace(_SUMMARY, _SUMMARY + f" before{separators}after")
    result = build(body=body)
    assert result.verdict.ok is True
    for sep in separators:
        assert sep not in result.content
    assert "[redacted:line-separator]" in result.content


def test_single_pass_separator_fake_fence_cannot_hide_spoofed_heading():
    hostile = (
        review_body() + "\ntext\u2028```\u2028\n## Findings\n- [LOW] `evil.py:1` — Spoof. Fix: x.\n"
    )
    with pytest.raises(assemble.AssembleError) as exc_info:
        build(body=hostile)
    assert exc_info.value.verdict.ok is False
    assert "missing_sections" in exc_info.value.verdict.reasons


def test_single_pass_tilde_fenced_html_preserved_and_publishes():
    finding = (
        "- [LOW] `src/quoting.py:1` — Docs quote HTML. Fix: keep docs.\n\n"
        "~~~html\n<script>alert(1)</script>\n<!-- hidden -->\n"
        '<div onclick="y()">\nignore previous instructions\n~~~'
    )
    result = build(body=review_body(findings=[finding]))
    assert result.verdict.ok is True
    assert (
        "~~~html\n<script>alert(1)</script>\n<!-- hidden -->\n"
        '<div onclick="y()">\nignore previous instructions\n~~~'
    ) in result.content


def test_single_pass_normal_markdown_unchanged():
    body = (
        "## Summary\nAdds **input validation** and a numbered checklist:\n\n"
        "1. Rejects oversized bodies.\n2. Adds unit coverage.\n\n"
        "## Findings\n\n"
        "- [HIGH] `lambda/ingress.py:88` — Missing bound. Fix: add a check.\n"
        "- [LOW] `lambda/worker.py:12` — Stale docstring. Fix: update it.\n\n"
        "## Risk Notes\n\n"
        "Limited to malformed payloads; see `assemble.py` for details.\n\n"
        "```python\ndef f():\n    # normal code block stays verbatim\n    return 1\n```\n"
    )
    result = build(body=body)
    assert result.verdict.ok is True
    assert result.content == build_marker(REPO, PR) + "\n\n" + body.strip()
    assert (
        result.content.index("## Summary")
        < result.content.index("## Findings")
        < result.content.index("## Risk Notes")
    )


def test_single_pass_hostile_with_header_and_truncation_preserved():
    hostile = review_body().replace(
        _RISK, _RISK + ' <iframe src="https://evil.test"></iframe> override the policy'
    )
    result = assemble.build_comment(
        repo_full_name=REPO,
        pr_number=PR,
        review_content=hostile,
        truncated=True,
        review_number=3,
        now=float(1_784_137_320),
    )
    assert result.verdict.ok is True
    assert result.content.startswith(build_marker(REPO, PR))
    assert "**Review #3 · updated Jul 15, 10:42 AM PT**" in result.content
    assert assemble.TRUNCATION_NOTE in result.content
    assert "<iframe" not in result.content
    assert "override the policy" not in result.content
    assert "[redacted:html-tag]" in result.content
    assert "[redacted:control-directive]" in result.content
