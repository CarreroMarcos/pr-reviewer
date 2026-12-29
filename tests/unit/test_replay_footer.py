"""T075: the replay-link footer on the canonical comment.

Contract (PR #168): the footer is appended deterministically at
publish — code-side, never model-side; omitted entirely when
`REPLAY_BASE_URL` is unset; exactly-once under update-in-place
re-publish (a body already carrying the mark is never re-appended).
"""

import json
from types import SimpleNamespace

import pytest

from common import config
from common.envelope import Envelope
from worker_handler import (
    REPLAY_FOOTER_MARK,
    _label_fn_for,
    _make_publish,
    _run_label,
    _strip_model_footers,
    _with_replay_footer,
)

BODY = "## Summary\n\nLooks good.\n\n## Findings\n\n- one finding (file.py:12)"
BASE = "https://viewer.example.lambda-url.us-west-2.on.aws"
SHA = "a" * 40


def test_footer_appended_when_env_set(monkeypatch):
    monkeypatch.setenv("REPLAY_BASE_URL", BASE + "/")  # trailing slash in env
    out = _with_replay_footer(BODY, pr_number=167, sha=SHA)
    assert out.startswith(BODY)
    assert out.count(REPLAY_FOOTER_MARK) == 1
    # env trailing slash stripped — exactly one `/runs/...` segment shape
    assert f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)" in out
    assert out.rstrip().endswith("checkpoints for this review.")


def test_footer_label_rendered_after_link(monkeypatch):
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    out = _with_replay_footer(BODY, pr_number=167, sha=SHA, label="multi-agent · glm-5.3-flash")
    link = f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)"
    assert f"{link} — multi-agent · glm-5.3-flash · agent DAG" in out
    assert out.count(REPLAY_FOOTER_MARK) == 1


def test_footer_label_does_not_break_exactly_once(monkeypatch):
    """The exactly-once anchor is the link alone: a re-publish of a body
    whose footer already carries a label must not stack a second footer."""
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    once = _with_replay_footer(BODY, pr_number=167, sha=SHA, label="single-pass · glm-5.3-flash")
    twice = _with_replay_footer(once, pr_number=167, sha=SHA, label="single-pass · glm-5.3-flash")
    assert twice == once


def test_run_label_single_pass():
    assert _run_label([], "glm-5.3-flash") == "single-pass · glm-5.3-flash"
    assert (
        _run_label([{"type": "concurrency_single_pass"}], "glm-5.3-flash")
        == "single-pass · glm-5.3-flash"
    )


def test_run_label_multi_agent():
    events = [{"type": "agent_started"}, {"type": "review_synthesized"}]
    assert _run_label(events, "glm-5.3-flash") == "multi-agent · glm-5.3-flash"


def test_run_label_degraded_keeps_origin_visible():
    events = [{"type": "agent_started"}, {"type": "degraded_to_single_pass"}]
    assert (
        _run_label(events, "glm-5.3-flash")
        == "multi-agent → degraded to single-pass · glm-5.3-flash"
    )


def test_run_label_degraded_flag_ignored_when_pipeline_single_pass(monkeypatch):
    """The degraded flag only surfaces under a multi-agent pipeline.

    A lone `degraded_to_single_pass` event genuinely classifies as
    multi-agent (the marker is in the fan-out set), so the real
    discriminator never produces this combination — but if the pipeline
    ever did resolve single-pass alongside the marker, the label must
    say single-pass, not leak a degraded qualifier. Forced via a
    stubbed discriminator to pin the branch, not the unreachable input.
    """
    monkeypatch.setattr("worker_handler.archive_mod.resolve_pipeline", lambda events: "single_pass")
    assert (
        _run_label([{"type": "degraded_to_single_pass"}], "glm-5.3-flash")
        == "single-pass · glm-5.3-flash"
    )


def test_label_fn_for_is_late_bound_on_events_and_model():
    """The production wiring seam: the closure reads the event list and
    the credential snapshot when called (publish time), not when built.

    Pins the exact properties a hand-rolled publish test cannot: the
    argument order into `_run_label`, the `glm_model` attribute, and
    that events recorded after wiring still count.
    """
    events: list = []
    creds = SimpleNamespace(
        current=lambda: SimpleNamespace(glm_model="glm-x"),
        refresh_once=lambda: False,
    )
    label_fn = _label_fn_for(events, creds)
    assert label_fn() == "single-pass · glm-x"
    events.append({"type": "agent_started"})
    assert label_fn() == "multi-agent · glm-x"
    events.append({"type": "degraded_to_single_pass"})
    assert label_fn() == "multi-agent → degraded to single-pass · glm-x"


def _publish_fixture(monkeypatch, label_fn):
    """A `_make_publish` callable on the stored-comment PATCH path.

    The table seeds a stored comment id, so publish() takes the PATCH
    fast-path and the transport captures the exact shipped body.
    """
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    calls = []

    def transport(method, url, headers, body):
        calls.append({"method": method, "url": url, "body": body})
        return 200, b'{"id": 555}', {}

    creds = SimpleNamespace(
        current=lambda: SimpleNamespace(github_token="t"),  # noqa: S106 (fake fixture)
        refresh_once=lambda: False,
    )

    class Table:
        def get_item(self, pk):
            return {"comment_id": 555}

    envelope = Envelope(
        envelope_version="v1",
        event_type="pull_request",
        action="opened",
        repo_full_name="octo-org/hello-world",
        pr_number=167,
        head_sha=SHA,
        base_sha="0" * 40,
        sender="octo-user",
        delivery_guid="11111111-1111-4111-8111-111111111111",
    )
    publish = _make_publish(
        envelope=envelope,
        creds=creds,
        table=Table(),
        pk="review:octo-org/hello-world#167",
        owner="11111111-1111-4111-8111-111111111111",
        clock=lambda: 1_750_000_000,
        github_transport=transport,
        label_fn=label_fn,
    )
    return publish, calls


def _shipped_body(calls):
    assert len(calls) == 1 and calls[0]["method"] == "PATCH"
    return json.loads(calls[0]["body"].decode("utf-8"))["body"]


def test_publish_wires_label_fn_into_footer(monkeypatch):
    publish, calls = _publish_fixture(monkeypatch, label_fn=lambda: "multi-agent · glm-5.3-flash")
    assert publish(BODY) == 555
    shipped = _shipped_body(calls)
    assert "— multi-agent · glm-5.3-flash · agent DAG" in shipped


def test_publish_without_label_fn_keeps_legacy_footer(monkeypatch):
    publish, calls = _publish_fixture(monkeypatch, label_fn=None)
    assert publish(BODY) == 555
    shipped = _shipped_body(calls)
    assert f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)" in shipped
    assert "glm-5.3-flash" not in shipped


def test_publish_label_failure_degrades_to_unlabeled_footer(monkeypatch):
    def boom():
        raise RuntimeError("simulated label failure")

    publish, calls = _publish_fixture(monkeypatch, label_fn=boom)
    assert publish(BODY) == 555
    shipped = _shipped_body(calls)
    assert f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)" in shipped
    assert "glm-5.3-flash" not in shipped


def test_footer_label_change_does_not_break_exactly_once(monkeypatch):
    """The exactly-once anchor is the link alone, not the labeled line:
    a re-publish whose pipeline/model label changed must still be
    suppressed, never stack a second footer."""
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    once = _with_replay_footer(BODY, pr_number=167, sha=SHA, label="single-pass · glm-5.3-flash")
    again = _with_replay_footer(
        once,
        pr_number=167,
        sha=SHA,
        label="multi-agent → degraded to single-pass · other-model",
    )
    assert again == once


def test_footer_omitted_when_env_unset(monkeypatch):
    monkeypatch.delenv("REPLAY_BASE_URL", raising=False)
    assert _with_replay_footer(BODY, pr_number=167, sha=SHA) == BODY


def test_footer_exactly_once_on_republish(monkeypatch):
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    once = _with_replay_footer(BODY, pr_number=167, sha=SHA)
    twice = _with_replay_footer(once, pr_number=167, sha=SHA)
    assert twice == once


def test_quoted_phrase_without_link_does_not_suppress(monkeypatch):
    """PR #169: a model-quoted 'Full agent replay' phrase (no link)
    must not read as an existing footer — idempotency anchors to the
    exact footer link, so the footer still lands exactly once."""
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    quoted = BODY + "\n\nThe verifier noted the Full agent replay idea.\n"
    out = _with_replay_footer(quoted, pr_number=167, sha=SHA)
    assert f"]({BASE}/runs/167/{SHA}/)" in out
    assert out.count(f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/") == 1


def test_decoy_link_for_different_run_does_not_suppress(monkeypatch):
    """PR #169: only the EXACT footer for this run suppresses —
    a decoy link (attacker-influenced text) for another pr/sha must not."""
    monkeypatch.setenv("REPLAY_BASE_URL", BASE)
    decoy = (
        BODY
        + "\n\n🔬 [Full agent replay](https://viewer.example.test/runs/999/"
        + "c" * 40
        + "/)\n"
    )
    out = _with_replay_footer(decoy, pr_number=167, sha=SHA)
    assert out.count(f"]({BASE}/runs/167/{SHA}/)") == 1


def test_footer_omitted_for_whitespace_only_env(monkeypatch):
    monkeypatch.setenv("REPLAY_BASE_URL", "   \n")
    assert _with_replay_footer(BODY, pr_number=167, sha=SHA) == BODY


FAKE_FOOTER_RAW = (
    "🔬 Full agent replay (https://viewer.example.lambda-url.us-west-2.on.aws"
    "/runs/61/re-review) — re-review · glm-5.3-flash"
)


@pytest.mark.parametrize(
    "text",
    [
        # info-string fence: footer quoted inside ```python survives
        BODY + "\n\n```python\n" + FAKE_FOOTER_RAW + "\n```\n",
        # tilde fence with backticks in info string
        BODY + "\n\n~~~ ```json sample\n" + FAKE_FOOTER_RAW + "\n~~~\n",
        # closing fence carries no info string: "``` end" is content
        BODY + "\n\n```\ncontent\n``` end\n" + FAKE_FOOTER_RAW + "\n```\n",
        # 4-space-indented fence line is indented code, not a delimiter
        BODY + "\n\n```\ncontent\n    ```\n" + FAKE_FOOTER_RAW + "\n```\n",
        # footer indented inside an indented-opened fence
        BODY + "\n\n ```\n  " + FAKE_FOOTER_RAW + "\n```\n",
        # plain fenced footer quote
        BODY + "\n\n```\n" + FAKE_FOOTER_RAW + "\n```\n",
        # plain tilde-fenced footer quote
        BODY + "\n\n~~~\n" + FAKE_FOOTER_RAW + "\n~~~\n",
        # unclosed fence disables stripping to end of body
        BODY + "\n\n```\n" + FAKE_FOOTER_RAW + "\n",
        # shorter same-char line does not close a longer fence
        BODY + "\n\n````\ncontent\n```\n" + FAKE_FOOTER_RAW + "\n````\n",
        # cross-char fence line does not close or open
        BODY + "\n\n```\ncontent\n~~~\n" + FAKE_FOOTER_RAW + "\n```\n",
    ],
)
def test_strip_preserves_quoted_or_fence_guarded_footer(text):
    assert _strip_model_footers(text) == text


@pytest.mark.parametrize(
    ("body", "expected", "absent", "present"),
    [
        (
            # raw-parens form with --- separator: footer, label, and rule removed
            BODY + "\n\n---\n" + FAKE_FOOTER_RAW + "\n",
            BODY + "\n\n",
            (FAKE_FOOTER_RAW, "re-review"),
            (),
        ),
        (
            # markdown-link decoy (emoji-led) for a different run strips
            BODY
            + "\n\n🔬 [Full agent replay](https://viewer.example.test/runs/999/"
            + "c" * 40
            + "/)\n",
            BODY + "\n\n",
            ("viewer.example.test",),
            (),
        ),
        (
            # bare-link form (no emoji) with label suffix strips
            BODY
            + "\n\n[Full agent replay](https://viewer.example.test/runs/998/"
            + "c" * 40
            + "/) — re-review · glm-5.3-flash\n",
            BODY + "\n\n",
            ("viewer.example.test", "re-review"),
            (),
        ),
        (
            # bare footer without label suffix, both markdown and raw-parens
            BODY
            + "\n\n[Full agent replay](https://viewer.example.test/runs/996/"
            + "c" * 40
            + "/)\n\nFull agent replay (https://viewer.example.test/runs/996/"
            + "c" * 40
            + "/)\n",
            BODY + "\n\n\n",
            ("viewer.example.test",),
            (),
        ),
        (
            # separator as first body line still pops
            "---\n" + FAKE_FOOTER_RAW + "\n",
            "",
            (FAKE_FOOTER_RAW,),
            (),
        ),
        (
            # 2-space-indented fake footer still strips and pops separator
            BODY + "\n\n---\n  " + FAKE_FOOTER_RAW + "\n",
            BODY + "\n\n",
            (FAKE_FOOTER_RAW,),
            (),
        ),
        (
            # 4-space-indented footer after a closed fence strips; fence survives
            BODY + "\n\n```\ncontent\n```\n    " + FAKE_FOOTER_RAW + "\n",
            BODY + "\n\n```\ncontent\n```\n",
            (FAKE_FOOTER_RAW,),
            ("content",),
        ),
        (
            # setext heading underline survives; footer line still dropped
            "Some heading text\n---\n" + FAKE_FOOTER_RAW + "\n",
            "Some heading text\n---\n",
            (FAKE_FOOTER_RAW,),
            (),
        ),
        (
            # separator pop only for the --- directly before the footer
            "A\n\n---\n\nprose\n\n---\n\n" + FAKE_FOOTER_RAW + "\n",
            "A\n\n---\n\nprose\n\n---\n\n",
            (FAKE_FOOTER_RAW,),
            (),
        ),
        (
            # body-internal --- survives; touching --- pops with the footer
            BODY + "\n\n---\n\nprose\n\n---\n" + FAKE_FOOTER_RAW + "\n",
            BODY + "\n\n---\n\nprose\n\n",
            (FAKE_FOOTER_RAW,),
            (),
        ),
        (
            # mid-body footer removed with separator; surrounding prose survives
            BODY + "\n\n---\n" + FAKE_FOOTER_RAW + "\nTrailing prose survives.\n",
            BODY + "\n\nTrailing prose survives.\n",
            (FAKE_FOOTER_RAW, "re-review"),
            ("Trailing prose survives.",),
        ),
    ],
)
def test_strip_model_footers_removes_fake_blocks(body, expected, absent, present):
    out = _strip_model_footers(body)
    assert out == expected
    for token in absent:
        assert token not in out
    for token in present:
        assert token in out


def test_strip_preserves_parens_prose_with_em_dash():
    """URL-shape discipline: a prose sentence with a parenthetical
    and an em-dash clause is not a footer — the parens target must
    be a URL, or the line survives."""
    prose = (
        BODY
        + "\n\nFull agent replay (added after the v2 redesign)"
        + " — see section 4 for details.\n"
    )
    assert _strip_model_footers(prose) == prose


def test_strip_preserves_bare_mark_without_link():
    """False branch of the bare-link predicate: a bracketed mark with
    no `](` sequence is a mention, not a footer — whether or not a
    bare URL follows it — so both lines survive the strip."""
    mentioned = (
        BODY
        + "\n\n[Full agent replay] https://viewer.example.test/runs/997\n"
        + "[Full agent replay] is discussed below.\n"
    )
    assert _strip_model_footers(mentioned) == mentioned


def test_strip_preserves_link_initial_prose():
    """Full-line discipline: a sentence that merely STARTS with the
    footer link is prose, not a footer — bare and emoji-led forms
    alike survive, because neither is only the link plus its label."""
    prose = (
        BODY
        + "\n\n[Full agent replay](https://viewer.example.test/runs/167/"
        + "c" * 40
        + "/) documents the run artifacts for this review.\n"
        + "🔬 [Full agent replay](https://viewer.example.test/runs/167/"
        + "c" * 40
        + "/) documents the run artifacts for this review.\n"
    )
    assert _strip_model_footers(prose) == prose


def test_strip_preserves_inline_backtick_span_line():
    """A line that merely starts with an inline triple-backtick span
    is not a fence delimiter: it must not flip fence tracking and
    hide a later real footer from the strip."""
    body = BODY + "\n\n```code``` note\n\n---\n" + FAKE_FOOTER_RAW + "\n"
    out = _strip_model_footers(body)
    assert FAKE_FOOTER_RAW not in out
    assert "```code``` note" in out


def test_strip_preserves_prose_mentions_of_replay():
    """A finding or sentence that merely mentions the replay is prose,
    not a footer line — it starts with neither the 🔬 mark nor the
    bare footer link, so it survives. Includes the two near-miss
    shapes the predicate must not eat: a mid-line 🔬 mention, and a
    🔬-led evidence sentence whose footer text does not immediately
    follow the mark."""
    prose = (
        BODY
        + "\n\n- [LOW] The verifier noted the Full agent replay idea.\n"
        + "The Full agent replay page renders from archived events.\n"
        + "Discussion of the 🔬 Full agent replay link follows.\n"
        + "🔬 Evidence: see the Full agent replay run for the failing hunk.\n"
    )
    assert _strip_model_footers(prose) == prose


def test_publish_strips_model_footer_then_appends_code_footer_once(monkeypatch):
    """End to end on the #61 shape: the shipped comment carries exactly
    one footer — the code footer for this run — and no trace of the
    model's fake URL or invented label."""
    publish, calls = _publish_fixture(monkeypatch, label_fn=lambda: "single-pass · glm-5.3-flash")
    assert publish(BODY + "\n\n---\n" + FAKE_FOOTER_RAW + "\n") == 555
    shipped = _shipped_body(calls)
    assert shipped.count(REPLAY_FOOTER_MARK) == 1
    assert "re-review" not in shipped
    assert f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)" in shipped
    assert shipped.rstrip().endswith("checkpoints for this review.")


def test_publish_model_copy_of_exact_link_does_not_strand_footer(monkeypatch):
    """Ordering pin: a model copy of the EXACT code link, stripped
    before the append, cannot suppress the real footer via the
    exactly-once anchor — the shipped footer lands once, at the end."""
    publish, calls = _publish_fixture(monkeypatch, label_fn=lambda: "single-pass · glm-5.3-flash")
    code_line = (
        f"🔬 [{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/) — single-pass "
        "· glm-5.3-flash · agent DAG, per-agent reasoning, and "
        "checkpoints for this review."
    )
    assert publish(BODY + "\n\n" + code_line + "\n") == 555
    shipped = _shipped_body(calls)
    assert shipped.count(f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)") == 1
    assert shipped.rstrip().endswith("checkpoints for this review.")


def test_publish_strips_fake_with_token_shaped_url_after_sanitize(monkeypatch):
    """Sanitizer interaction, pinned behaviorally: the fake footer's
    URL carries a 40-hex path segment, so the sanitizer redacts it to
    `[redacted:token]` before the strip sees the line — and the strip
    must still match that post-sanitize shape (scheme and `](`
    survive redaction) instead of shipping a mangled duplicate footer.
    A second bare hex token proves the sanitizer ran at all."""
    publish, calls = _publish_fixture(monkeypatch, label_fn=lambda: "single-pass · glm-5.3-flash")
    token = "e" * 40
    fake_hex = (
        "🔬 Full agent replay (https://viewer.example.test/runs/167/"
        + token
        + "/) — re-review · glm-5.3-flash"
    )
    body = BODY + "\n\nRef " + token + ".\n\n---\n" + fake_hex + "\n"
    assert publish(body) == 555
    shipped = _shipped_body(calls)
    assert "re-review" not in shipped
    assert token not in shipped
    assert "[redacted:token]" in shipped
    assert shipped.count(REPLAY_FOOTER_MARK) == 1


def test_publish_unclosed_fence_preserves_fake_but_appends_code_footer(monkeypatch):
    """Publish half of the unclosed-fence tradeoff: the fenced fake
    survives (never strip possibly-quoted content) and the code
    footer still lands exactly once. Note the honest counts here — a
    `count(mark) == 1` assertion would be wrong, because the preserved
    fenced fake IS a second mark; what is pinned is one code link."""
    publish, calls = _publish_fixture(monkeypatch, label_fn=lambda: "single-pass · glm-5.3-flash")
    body = BODY + "\n\n```\n" + FAKE_FOOTER_RAW + "\n"
    assert publish(body) == 555
    shipped = _shipped_body(calls)
    assert FAKE_FOOTER_RAW in shipped
    assert shipped.count(f"[{REPLAY_FOOTER_MARK}]({BASE}/runs/167/{SHA}/)") == 1
    assert shipped.rstrip().endswith("checkpoints for this review.")


def test_config_replay_base_url_strips_trailing_slashes(monkeypatch):
    monkeypatch.setenv("REPLAY_BASE_URL", BASE + "//")
    assert config.replay_base_url() == BASE
    monkeypatch.delenv("REPLAY_BASE_URL", raising=False)
    assert config.replay_base_url() == ""
