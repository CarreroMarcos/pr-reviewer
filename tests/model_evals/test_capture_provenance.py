"""Single-pass capture provenance, fidelity, floor-arm, and timeout tests.

Covers A2 (corpus/request provenance in capture meta), D3 (holdout
reachability through `--cases`), E1 (variant raw-evidence pin and full-case
scoring), E2 (eval-arm floor failure still writes a flagged pin), and E3
(production read-timeout default). All model/SSM seams are stubbed.
"""

from __future__ import annotations

import hashlib
import json

import capture
import fixtures
import pytest

from common import llm
from common.assemble import render_review_payload
from common.llm import ReviewResult

ENDPOINT = "https://api.z.ai/api/paas/v4/chat/completions"
REP_HIT = (
    "## Findings\n\n- `src/app/db.py:14` [HIGH] SQL string building.\n\n## Risk Notes\n\nNone.\n"
)
_NO_FINDINGS = "## Findings\n\nNo significant issues found.\n\n## Risk Notes\n\nNone.\n"
_HOLDOUT_FINDINGS = {
    "src/app/api/routes.py": ("src/app/api/routes.py", 11, "HIGH"),
    "src/app/integrations/webhook.py": ("src/app/integrations/webhook.py", 7, "HIGH"),
    "src/app/jobs/loader.py": ("src/app/jobs/loader.py", 8, "HIGH"),
}


def _result(content: str) -> ReviewResult:
    return ReviewResult(content=content, prompt_tokens=1, completion_tokens=2, total_tokens=3)


def _patch_ssm(monkeypatch, review_fn, model: str = "glm-x") -> None:
    monkeypatch.setattr(capture, "_read_ssm", lambda: (ENDPOINT, "test-key", model))
    monkeypatch.setattr(capture.llm, "review_diff", review_fn)


def _output_for_payload(payload: str) -> str:
    for path, (want_path, line, severity) in _HOLDOUT_FINDINGS.items():
        if path in payload:
            return (
                f"## Findings\n\n- `{want_path}:{line}` [{severity}] Fixture defect.\n\n"
                "## Risk Notes\n\nNone.\n"
            )
    return _NO_FINDINGS


def test_capture_meta_records_corpus_fingerprint_and_request_config(tmp_path, monkeypatch):
    """A2: pin meta records the corpus fingerprint over the captured case
    ids plus resolved model/config fields and the request-shape fingerprint."""
    _patch_ssm(monkeypatch, lambda **kw: _result(REP_HIT))
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(
        [
            "--cases",
            "representative",
            "--timeout-s",
            "77",
            "--output",
            str(out),
            "--results",
            str(results),
        ]
    )
    assert rc == 0
    meta = json.loads(out.read_text(encoding="utf-8"))["meta"]
    assert meta["corpus_fingerprint"] == fixtures.corpus_fingerprint(["representative"])
    assert meta["model"] == "glm-x"
    assert meta["temperature"] == llm.TEMPERATURE
    assert meta["max_tokens"] == llm.MAX_TOKENS
    assert meta["read_timeout_s"] == 77
    assert meta["request_shape_fingerprint"] == capture.request_shape_fingerprint(
        model="glm-x", thinking="disabled", timeout_s=77
    )
    assert meta["floors_passed"] is True
    assert json.loads(results.read_text(encoding="utf-8"))["meta"] == meta


def test_capture_timeout_defaults_to_production_resolution(tmp_path, monkeypatch):
    """E3: `--timeout-s` resolves through production
    `llm._read_timeout_s()` (proved with a sentinel distinct from the 240
    default) and the resolved value is recorded/passed; explicit CLI
    override still wins."""
    monkeypatch.delenv(llm.READ_TIMEOUT_ENV_VAR, raising=False)
    assert llm._read_timeout_s() == llm.DEFAULT_READ_TIMEOUT_S == 240
    sentinel = 313
    monkeypatch.setattr(llm, "_read_timeout_s", lambda: sentinel)
    calls: list[dict] = []

    def fake_review_diff(**kwargs):
        calls.append(kwargs)
        return _result(REP_HIT)

    _patch_ssm(monkeypatch, fake_review_diff)
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(
        [
            "--cases",
            "representative",
            "--output",
            str(out),
            "--results",
            str(results),
        ]
    )
    assert rc == 0
    assert sentinel != llm.DEFAULT_READ_TIMEOUT_S
    assert calls[-1]["read_timeout_s"] == sentinel
    meta = json.loads(out.read_text(encoding="utf-8"))["meta"]
    assert meta["read_timeout_s"] == sentinel
    assert meta["payload"]["timeout_s"] == sentinel
    assert meta["request_shape_fingerprint"] == capture.request_shape_fingerprint(
        model="glm-x", thinking="disabled", timeout_s=sentinel
    )

    out2 = tmp_path / "pinned_override.json"
    results2 = tmp_path / "baseline_override.json"
    rc2 = capture.main(
        [
            "--cases",
            "representative",
            "--timeout-s",
            "92",
            "--output",
            str(out2),
            "--results",
            str(results2),
        ]
    )
    assert rc2 == 0
    assert calls[-1]["read_timeout_s"] == 92
    meta2 = json.loads(out2.read_text(encoding="utf-8"))["meta"]
    assert meta2["read_timeout_s"] == 92
    assert meta2["payload"]["timeout_s"] == 92
    assert meta2["request_shape_fingerprint"] == capture.request_shape_fingerprint(
        model="glm-x", thinking="disabled", timeout_s=92
    )


def test_capture_holdout_selection_and_unknown_refusal(tmp_path, monkeypatch):
    """D3: `--cases holdout` selects exactly the holdout registry ids and
    explicit holdout ids resolve; unknown ids are refused without writes."""
    _patch_ssm(
        monkeypatch,
        lambda **kw: _result(_output_for_payload(kw["diff_text"])),
    )
    out = tmp_path / "pinned_holdout.json"
    results = tmp_path / "baseline_holdout.json"
    rc = capture.main(["--cases", "holdout", "--output", str(out), "--results", str(results)])
    assert rc == 0
    pinned = json.loads(out.read_text(encoding="utf-8"))
    assert set(pinned["cases"]) == set(fixtures.HOLDOUT)
    assert pinned["meta"]["corpus_fingerprint"] == fixtures.corpus_fingerprint(fixtures.HOLDOUT)
    baseline = json.loads(results.read_text(encoding="utf-8"))
    assert set(baseline["per_case"]) == set(fixtures.HOLDOUT)
    assert baseline["aggregate"]["cases"] == len(fixtures.HOLDOUT)
    assert baseline["aggregate"]["recall"] == 1.0
    assert baseline["meta"]["floors_passed"] is True
    rebuilt, problems = capture.build_baseline_from_pin(pinned)
    assert problems == []
    assert rebuilt == baseline

    explicit = tmp_path / "pinned_explicit.json"
    explicit_results = tmp_path / "baseline_explicit.json"
    rc2 = capture.main(
        [
            "--cases",
            "holdout_pickle_load",
            "--output",
            str(explicit),
            "--results",
            str(explicit_results),
        ]
    )
    assert rc2 == 0
    assert set(json.loads(explicit.read_text(encoding="utf-8"))["cases"]) == {"holdout_pickle_load"}
    explicit_baseline = json.loads(explicit_results.read_text(encoding="utf-8"))
    assert set(explicit_baseline["per_case"]) == {"holdout_pickle_load"}
    assert explicit_baseline["aggregate"]["cases"] == 1
    assert explicit_baseline["aggregate"]["recall"] == 1.0

    unknown = tmp_path / "pinned_unknown.json"
    with pytest.raises(SystemExit, match="unknown case id"):
        capture.main(
            [
                "--cases",
                "no_such_case",
                "--output",
                str(unknown),
                "--results",
                str(tmp_path / "baseline_unknown.json"),
            ]
        )
    assert not unknown.exists()


def test_capture_holdout_unknown_refused_before_ssm(tmp_path, monkeypatch):
    """D3: unknown case ids are refused before touching SSM credentials."""
    monkeypatch.setattr(capture, "_read_ssm", lambda: pytest.fail("unknown case id reached SSM"))
    with pytest.raises(SystemExit, match="unknown case id"):
        capture.main(
            [
                "--cases",
                "no_such_case",
                "--output",
                str(tmp_path / "pinned.json"),
                "--results",
                str(tmp_path / "baseline.json"),
            ]
        )


def test_variant_capture_writes_raw_pin_and_scores_non_seeded(tmp_path, monkeypatch):
    """E1: a `--tag` variant run persists `<tag>-pin.json` with per-case
    output/error and payload_sha256, and scores every captured case (not
    only SEED_SCORING_IDS)."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)

    def fake_review_diff(**kwargs):
        payload = kwargs["diff_text"]
        if "src/app/jobs/loader.py" in payload:
            raise TimeoutError("GLM read timed out")
        return _result(_output_for_payload(payload))

    _patch_ssm(monkeypatch, fake_review_diff)
    rc = capture.main(["--tag", "armx", "--cases", "holdout"])
    assert rc == 1  # one errored case still writes evidence and exits non-zero
    results_path = tmp_path / "results" / "armx.json"
    pin_path = tmp_path / "results" / "armx-pin.json"
    assert results_path.exists()
    assert pin_path.exists()

    pin = json.loads(pin_path.read_text(encoding="utf-8"))
    assert set(pin["cases"]) == set(fixtures.HOLDOUT)
    for case_id, entry in pin["cases"].items():
        diff_text, _manifest, meta = fixtures.resolve(case_id)()
        payload = render_review_payload(
            title=meta["title"],
            body=meta["body"],
            diff_text=diff_text,
            prior_comment=meta["prior_comment"],
        )
        assert entry["payload_sha256"] == hashlib.sha256(payload.encode("utf-8")).hexdigest()
        assert "output" in entry
    failed = pin["cases"]["holdout_pickle_load"]
    assert failed["output"] == ""
    assert "error" in failed
    for case_id in ("holdout_route_authz", "holdout_tls_verify"):
        assert pin["cases"][case_id]["output"].startswith("## Findings")
        assert "error" not in pin["cases"][case_id]

    results = json.loads(results_path.read_text(encoding="utf-8"))
    # Holdout ids are all non-seeded; every succeeded capture is scored.
    assert results["aggregate"]["cases"] == 2
    assert results["per_case"]["holdout_route_authz"]["recall"] == 1.0
    assert results["per_case"]["holdout_tls_verify"]["recall"] == 1.0
    assert "error" in results["per_case"]["holdout_pickle_load"]
    assert results["aggregate"]["errors"] == 1


def test_floor_failure_refused_by_default_and_eval_arm_writes_flag(tmp_path, monkeypatch):
    """E2: recall < 1 refuses the pin by default; `--eval-arm` still writes
    the pin with meta.floors_passed=false (no baseline) and exits non-zero,
    and `build_baseline_from_pin` refuses that pin for promotion."""
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(["--cases", "seeded", "--output", str(out), "--results", str(results)])
    assert rc == 1
    assert not out.exists()
    assert not results.exists()

    out2 = tmp_path / "pinned_eval_arm.json"
    results2 = tmp_path / "baseline_eval_arm.json"
    rc2 = capture.main(
        [
            "--cases",
            "seeded",
            "--eval-arm",
            "--output",
            str(out2),
            "--results",
            str(results2),
        ]
    )
    assert rc2 == 1
    assert out2.exists()
    assert not results2.exists()
    pinned = json.loads(out2.read_text(encoding="utf-8"))
    assert pinned["meta"]["floors_passed"] is False
    baseline, problems = capture.build_baseline_from_pin(pinned)
    assert baseline is None
    assert any("quality floors failed" in problem for problem in problems)
    assert any("floors_passed=false" in problem for problem in problems)


def test_capture_holdout_recall_floor_is_enforced(tmp_path, monkeypatch):
    """A holdout capture that misses its expected findings must not pass
    vacuously: recall gates on the captured holdout cases (refused by
    default; `--eval-arm` writes a floors_passed=false pin only)."""
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out = tmp_path / "pinned_holdout.json"
    results = tmp_path / "baseline_holdout.json"
    rc = capture.main(["--cases", "holdout", "--output", str(out), "--results", str(results)])
    assert rc == 1
    assert not out.exists()
    assert not results.exists()

    out2 = tmp_path / "pinned_holdout_arm.json"
    results2 = tmp_path / "baseline_holdout_arm.json"
    rc2 = capture.main(
        [
            "--cases",
            "holdout",
            "--eval-arm",
            "--output",
            str(out2),
            "--results",
            str(results2),
        ]
    )
    assert rc2 == 1
    assert out2.exists()
    assert not results2.exists()
    pinned = json.loads(out2.read_text(encoding="utf-8"))
    assert pinned["meta"]["floors_passed"] is False
    baseline, problems = capture.build_baseline_from_pin(pinned)
    assert baseline is None
    assert any("quality floors failed" in problem for problem in problems)
    assert any("recall" in problem for problem in problems)
