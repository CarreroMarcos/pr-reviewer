"""Capture transport contract tests: production `llm.review_diff` path only.

F2 request-shape scope: capture.py must call the production transport
(`common.llm.review_diff`) with the production default allow-list
(`allowed_hosts=None`, never derived from the SSM endpoint — N1) and the
explicit read timeout, and record an informational request-shape
fingerprint. No expected-model assertion (model drift is a named
residual/new-eval step).
"""

from __future__ import annotations

import hashlib
import json

import capture
import fixtures
import pytest

from common import llm
from common.assemble import render_review_payload
from common.llm import LlmError, ReviewResult

MANIFEST = {"expected_findings": [], "changed_paths": ["a.py"]}
CASE_META = {"title": "t", "body": "b", "prior_comment": ""}
ENDPOINT = "https://api.z.ai/api/paas/v4/chat/completions"


def _fake_case():
    return (
        "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n",
        MANIFEST,
        CASE_META,
    )


def _configure_stub_capture(monkeypatch, review_fn, corpus=None):
    corpus = corpus if corpus is not None else {"case-a": _fake_case}
    monkeypatch.setattr(fixtures, "CORPUS", corpus)
    monkeypatch.setattr(fixtures, "REGISTRIES", {"corpus": corpus, "holdout": fixtures.HOLDOUT})
    monkeypatch.setattr(capture, "_read_ssm", lambda: (ENDPOINT, "test-key", "glm-x"))
    monkeypatch.setattr(capture.llm, "review_diff", review_fn)


@pytest.mark.parametrize("thinking", ["enabled", "disabled"])
def test_capture_uses_production_review_diff_and_records_shape(tmp_path, monkeypatch, thinking):
    """Capture sends one review_diff call with the production default host
    set and explicit read timeout, pins the returned content, and records
    the request-shape fingerprint derived from production constants."""
    captured: dict = {}

    def fake_review_diff(**kwargs):
        captured.update(kwargs)
        return ReviewResult(
            content="## Findings\n\nNo issues found.\n",
            prompt_tokens=1,
            completion_tokens=2,
            total_tokens=3,
        )

    _configure_stub_capture(monkeypatch, fake_review_diff)
    output = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(
        [
            "--output",
            str(output),
            "--results",
            str(results),
            "--timeout-s",
            "77",
            "--thinking",
            thinking,
        ]
    )
    assert rc == 0
    assert captured["api_key"] == "test-key"
    assert captured["model"] == "glm-x"
    assert captured["endpoint"] == ENDPOINT
    assert captured["system_prompt"] == capture.PROMPT_PATH.read_text(encoding="utf-8")
    diff_text, _manifest, meta = _fake_case()
    assert captured["diff_text"] == render_review_payload(
        title=meta["title"],
        body=meta["body"],
        diff_text=diff_text,
        prior_comment=meta["prior_comment"],
    )
    # N1: production GLM_ALLOWED_HOSTS via None — never derived from endpoint.
    assert captured["allowed_hosts"] is None
    assert captured["read_timeout_s"] == 77
    assert captured["thinking_enabled"] is (thinking == "enabled")
    assert "temperature" not in captured  # production constant governs the payload

    pinned = json.loads(output.read_text(encoding="utf-8"))
    assert pinned["cases"]["case-a"]["output"].startswith("## Findings")
    meta = pinned["meta"]
    shape = {
        "transport": "common.llm.review_diff",
        "model": "glm-x",
        "temperature": llm.TEMPERATURE,
        "max_tokens": llm.MAX_TOKENS,
        "thinking_requested": thinking,
        "allowed_hosts": sorted(llm.GLM_ALLOWED_HOSTS),
        "user_agent": llm.USER_AGENT,
        "read_timeout_s": 77,
    }
    expected_fp = hashlib.sha256(
        json.dumps(shape, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert meta["request_shape_fingerprint"] == expected_fp
    # The fingerprint covers production payload constants (not vacuous):
    assert meta["request_shape_fingerprint"] != capture.request_shape_fingerprint(
        model="glm-x", thinking=thinking, timeout_s=78
    )
    assert meta["model"] == "glm-x"
    assert meta["temperature"] == llm.TEMPERATURE
    assert meta["max_tokens"] == llm.MAX_TOKENS
    assert meta["read_timeout_s"] == 77
    assert meta["corpus_fingerprint"] == fixtures.corpus_fingerprint(["case-a"])
    assert meta["floors_passed"] is True
    baseline = json.loads(results.read_text(encoding="utf-8"))
    assert baseline["meta"] == meta


def test_capture_length_finish_reason_surfaces_as_case_error(tmp_path, monkeypatch, capsys):
    """A provider truncation (`finish_reason == "length"` →
    `LlmError("length")` from production `review_diff`) is recorded as a
    case error, never a silent success; the pin still lands for
    diagnostics and the process exits non-zero with the errored count on
    the success line."""

    def truncated(**kwargs):
        if kwargs["diff_text"].find("trunc.py") >= 0:
            raise LlmError("length")
        return ReviewResult(
            content="## Findings\n\nNo issues found.\n",
            prompt_tokens=1,
            completion_tokens=2,
            total_tokens=3,
        )

    def _case(filename):
        return (
            f"diff --git a/{filename} b/{filename}\n+++ b/{filename}\n@@ -1 +1 @@\n-a\n+b\n",
            {"expected_findings": [], "changed_paths": [filename]},
            {"title": "t", "body": "b", "prior_comment": ""},
        )

    corpus = {
        "ok-case": lambda: _case("ok.py"),
        "trunc-case": lambda: _case("trunc.py"),
    }
    monkeypatch.setattr(fixtures, "CORPUS", corpus)
    monkeypatch.setattr(fixtures, "REGISTRIES", {"corpus": corpus, "holdout": fixtures.HOLDOUT})
    monkeypatch.setattr(capture, "_read_ssm", lambda: (ENDPOINT, "test-key", "glm-x"))
    monkeypatch.setattr(capture.llm, "review_diff", truncated)
    output = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(["--output", str(output), "--results", str(results)])
    assert rc == 1
    pinned = json.loads(output.read_text(encoding="utf-8"))
    assert pinned["cases"]["trunc-case"] == {
        "output": "",
        "error": "LlmError: llm request failed: length",
    }
    assert pinned["cases"]["ok-case"]["output"].startswith("## Findings")
    assert pinned["meta"]["floors_passed"] is False
    captured = capsys.readouterr()
    assert "recorded, continuing" in captured.err
    assert "capture incomplete" in captured.err
    assert "1 errored" in captured.out
    assert not results.exists()
