"""Single-pass capture provenance, fidelity, floor-arm, and timeout tests.

Covers A2 (corpus/request provenance in capture meta), D3 (holdout
reachability through `--cases`), E1 (variant raw-evidence pin and full-case
scoring), E2 (eval-arm floor failure still writes a flagged pin), and E3
(production read-timeout default). All model/SSM seams are stubbed.
"""

from __future__ import annotations

import copy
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
    assert llm._read_timeout_s() == llm.DEFAULT_READ_TIMEOUT_S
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
    assert pin["meta"]["floors_passed"] is False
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


def test_variant_default_all_scores_seeded_vocabulary_only(tmp_path, monkeypatch):
    """PR review MEDIUM: default `--tag --cases all` variant scoring stays
    on the historical seeded aggregate (13 frozen ids), not every corpus
    case/trap."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    rc = capture.main(["--tag", "allarm"])
    assert rc == 1  # recall 0 quality violation still exits non-zero (eval-arm semantics)
    results = json.loads((tmp_path / "results" / "allarm.json").read_text(encoding="utf-8"))
    assert set(results["per_case"]) == set(fixtures.SEED_SCORING_IDS)
    assert results["aggregate"]["cases"] == len(fixtures.SEED_SCORING_IDS)
    assert results["aggregate"]["expected"] == sum(
        len(fixtures.CORPUS[cid]()[1]["expected_findings"]) for cid in fixtures.SEED_SCORING_IDS
    )
    assert results["aggregate"]["scored"] == len(fixtures.SEED_SCORING_IDS)
    assert results["meta"]["floors_passed"] is False
    variant_pin = json.loads((tmp_path / "results" / "allarm-pin.json").read_text(encoding="utf-8"))
    assert variant_pin["meta"]["floors_passed"] is False


def test_variant_floors_passed_true_when_scored_cases_pass(tmp_path, monkeypatch):
    """A variant run whose captured scored cases pass all quality floors
    records meta.floors_passed=true in results and pin."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(
        monkeypatch,
        lambda **kw: _result(_output_for_payload(kw["diff_text"])),
    )
    assert capture.main(["--tag", "goodarm", "--cases", "holdout"]) == 0
    results = json.loads((tmp_path / "results" / "goodarm.json").read_text(encoding="utf-8"))
    pin = json.loads((tmp_path / "results" / "goodarm-pin.json").read_text(encoding="utf-8"))
    assert results["meta"]["floors_passed"] is True
    assert pin["meta"]["floors_passed"] is True


def test_variant_and_baseline_holdout_capture_aggregates_match(tmp_path, monkeypatch):
    """Shared `_scorable_case_ids` selection: holdout variant and baseline
    captures produce identical scored aggregates."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(
        monkeypatch,
        lambda **kw: _result(_output_for_payload(kw["diff_text"])),
    )
    assert capture.main(["--tag", "holdoutarm", "--cases", "holdout"]) == 0
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    assert (
        capture.main(["--cases", "holdout", "--output", str(out), "--results", str(results)]) == 0
    )
    variant_results = json.loads(
        (tmp_path / "results" / "holdoutarm.json").read_text(encoding="utf-8")
    )
    baseline = json.loads(results.read_text(encoding="utf-8"))
    variant_aggregate = {
        key: value
        for key, value in variant_results["aggregate"].items()
        if key not in ("scored", "errors")
    }
    assert variant_aggregate == baseline["aggregate"]
    assert variant_results["aggregate"]["scored"] == len(fixtures.HOLDOUT)
    assert variant_results["aggregate"]["errors"] == 0
    for case_id in fixtures.HOLDOUT:
        variant_metrics = {
            key: value
            for key, value in variant_results["per_case"][case_id].items()
            if key != "latency_ms"
        }
        assert variant_metrics == baseline["per_case"][case_id]


def test_corpus_fingerprint_stub_only_fallback_and_mixed_refusal(monkeypatch):
    """Stub-corpus fallback works only for stub-only id sets; a mixed
    registered + stub-only set is refused with a clear error."""
    manifest = {"expected_findings": [], "changed_paths": ["a.py"]}
    meta = {"title": "t", "body": "b", "prior_comment": ""}
    diff = "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"

    def stub_case():
        return diff, manifest, meta

    original_representative = fixtures.CORPUS["representative"]
    monkeypatch.setattr(fixtures, "CORPUS", {"stub-case": stub_case})
    payload = render_review_payload(
        title=meta["title"],
        body=meta["body"],
        diff_text=diff,
        prior_comment=meta["prior_comment"],
    )
    expected = hashlib.sha256(
        f"stub-case:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}\n".encode()
    ).hexdigest()
    assert capture._corpus_fingerprint(["stub-case"]) == expected
    # Generator input must be materialized before the fallback loop.
    assert capture._corpus_fingerprint(cid for cid in ["stub-case"]) == expected

    monkeypatch.setattr(
        fixtures,
        "CORPUS",
        {"stub-case": stub_case, "representative": original_representative},
    )
    with pytest.raises(ValueError, match="mix"):
        capture._corpus_fingerprint(["representative", "stub-case"])
    with pytest.raises(fixtures.UnknownCaseError):
        capture._corpus_fingerprint(["not-in-either"])


def test_default_cases_and_explicit_all_select_same_corpus(tmp_path, monkeypatch):
    """Omitted `--cases` and explicit `--cases all` select the same live
    corpus and record the normalized `all` selector."""
    manifest = {"expected_findings": [], "changed_paths": ["a.py"]}
    meta = {"title": "t", "body": "b", "prior_comment": ""}

    def _case_builder():
        return (
            "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n",
            manifest,
            meta,
        )

    corpus = {"case-a": _case_builder, "case-b": _case_builder}
    monkeypatch.setattr(fixtures, "CORPUS", corpus)
    monkeypatch.setattr(fixtures, "REGISTRIES", {"corpus": corpus, "holdout": fixtures.HOLDOUT})
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out_default = tmp_path / "default.json"
    out_all = tmp_path / "all.json"
    assert (
        capture.main(
            [
                "--output",
                str(out_default),
                "--results",
                str(tmp_path / "default-results.json"),
            ]
        )
        == 0
    )
    assert (
        capture.main(
            [
                "--cases",
                "all",
                "--output",
                str(out_all),
                "--results",
                str(tmp_path / "all-results.json"),
            ]
        )
        == 0
    )
    default_pin = json.loads(out_default.read_text(encoding="utf-8"))
    all_pin = json.loads(out_all.read_text(encoding="utf-8"))
    assert set(default_pin["cases"]) == set(all_pin["cases"]) == {"case-a", "case-b"}
    assert default_pin["meta"]["payload"]["cases"] == "all"
    assert all_pin["meta"]["payload"]["cases"] == "all"
    assert default_pin["meta"]["corpus_fingerprint"] == all_pin["meta"]["corpus_fingerprint"]


def test_errored_case_marks_floors_passed_false_and_skips_baseline(tmp_path, monkeypatch):
    """Completeness: any errored case is a floor/completeness failure —
    meta.floors_passed is false, the diagnostics pin still lands (existing
    record-and-continue semantics), no baseline is written, and the run
    exits non-zero (default and --eval-arm alike)."""
    manifest = {"expected_findings": [], "changed_paths": ["a.py"]}
    case_meta = {"title": "t", "body": "b", "prior_comment": ""}

    def _builder(filename):
        def build():
            return (
                f"diff --git a/{filename} b/{filename}\n+++ b/{filename}\n@@ -1 +1 @@\n-a\n+b\n",
                manifest,
                case_meta,
            )

        return build

    corpus = {"ok-case": _builder("ok.py"), "bad-case": _builder("bad.py")}
    monkeypatch.setattr(fixtures, "CORPUS", corpus)
    monkeypatch.setattr(fixtures, "REGISTRIES", {"corpus": corpus, "holdout": fixtures.HOLDOUT})

    def review_diff(**kwargs):
        if "bad.py" in kwargs["diff_text"]:
            raise TimeoutError("GLM read timed out")
        return _result(_NO_FINDINGS)

    _patch_ssm(monkeypatch, review_diff)
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(["--output", str(out), "--results", str(results)])
    assert rc == 1
    assert out.exists()
    assert not results.exists()
    pinned = json.loads(out.read_text(encoding="utf-8"))
    assert pinned["meta"]["floors_passed"] is False
    assert "error" in pinned["cases"]["bad-case"]

    out2 = tmp_path / "pinned_eval_arm.json"
    results2 = tmp_path / "baseline_eval_arm.json"
    rc2 = capture.main(
        [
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
    assert json.loads(out2.read_text(encoding="utf-8"))["meta"]["floors_passed"] is False


@pytest.mark.parametrize(
    ("selector", "fragment"),
    [
        (42, "pin meta payload.cases is not a string selector"),
        ("no_such_selector", "pin meta payload.cases is not a resolvable selector"),
    ],
    ids=["non-string", "unresolvable"],
)
def test_rescore_refuses_malformed_or_unresolvable_selector(selector, fragment):
    """Review #3 (1): build_baseline_from_pin refuses malformed/unresolvable
    meta.payload.cases selectors with clear problems."""
    pin = {"meta": {"payload": {"cases": selector}}, "cases": {}}
    baseline, problems = capture.build_baseline_from_pin(pin)
    assert baseline is None
    assert any(fragment in problem for problem in problems)


def test_rescore_refuses_vacuous_non_default_selection():
    """Review #3 (2a): an explicit non-default selector resolving to a
    zero-ground-truth case is refused as a vacuous selection."""
    manifest = fixtures.resolve("injection")()[1]
    assert manifest["expected_findings"] == []
    pin = {
        "meta": {"payload": {"cases": "injection"}},
        "cases": {"injection": {"output": _NO_FINDINGS}},
    }
    baseline, problems = capture.build_baseline_from_pin(pin)
    assert baseline is None
    assert any("has no scorable cases (vacuous selection)" in problem for problem in problems)


def test_rescore_refuses_missing_selected_holdout_case():
    """Review #3 (2b): a holdout selector pin missing one selected case is
    refused naming the missing selected cases."""
    holdout_ids = list(fixtures.HOLDOUT)
    present = holdout_ids[:-1]
    pin = {
        "meta": {"payload": {"cases": "holdout"}},
        "cases": {case_id: {"output": _NO_FINDINGS} for case_id in present},
    }
    baseline, problems = capture.build_baseline_from_pin(pin)
    assert baseline is None
    assert any("pin is missing selected cases:" in problem for problem in problems)
    assert holdout_ids[-1] in " ".join(problems)


def test_non_default_empty_expected_capture_floor_fail(tmp_path, monkeypatch, capsys):
    """Review #3 (3): capturing an explicit non-default case whose manifest
    has no expected findings fails the `no scorable captured cases` floor;
    default refuses the pin, `--eval-arm` writes a flagged pin without a
    baseline."""
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out = tmp_path / "pinned_empty_expected.json"
    results = tmp_path / "baseline_empty_expected.json"
    rc = capture.main(["--cases", "injection", "--output", str(out), "--results", str(results)])
    assert rc == 1
    assert not out.exists()
    assert not results.exists()
    assert "no scorable captured cases" in capsys.readouterr().err

    out2 = tmp_path / "pinned_empty_expected_arm.json"
    results2 = tmp_path / "baseline_empty_expected_arm.json"
    rc2 = capture.main(
        [
            "--cases",
            "injection",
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
    assert "no scorable captured cases" in capsys.readouterr().err


def test_corpus_selector_zero_scorable_quality_gate_differs_from_holdout(
    tmp_path, monkeypatch, capsys
):
    """Default scoring selectors (omitted/`all`/`seeded`/`corpus`) get the
    ordinary quality-floor refusal without the non-default `no scorable
    captured cases` violation; `holdout` appends it."""
    monkeypatch.setattr(capture, "_select_cases", lambda selector: ["injection"])
    monkeypatch.setattr(fixtures, "CORPUS", {"injection": fixtures.CORPUS["injection"]})
    monkeypatch.setattr(capture, "floor_violations", lambda aggregate: ["forced floor"])
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    for extra, label in (
        ([], "omitted"),
        (["--cases", "all"], "all"),
        (["--cases", "seeded"], "seeded"),
        (["--cases", "corpus"], "corpus"),
    ):
        out = tmp_path / f"pinned_{label}_empty.json"
        results = tmp_path / f"baseline_{label}_empty.json"
        rc = capture.main(
            [
                *extra,
                "--eval-arm",
                "--output",
                str(out),
                "--results",
                str(results),
            ]
        )
        assert rc == 1, label
        assert out.exists(), label
        assert not results.exists(), label
        err = capsys.readouterr().err
        assert "quality floors failed (forced floor)" in err, label
        assert "no scorable captured cases" not in err, label

    out_holdout = tmp_path / "pinned_holdout_empty.json"
    results_holdout = tmp_path / "baseline_holdout_empty.json"
    rc2 = capture.main(
        [
            "--cases",
            "holdout",
            "--eval-arm",
            "--output",
            str(out_holdout),
            "--results",
            str(results_holdout),
        ]
    )
    assert rc2 == 1
    assert out_holdout.exists()
    assert not results_holdout.exists()
    holdout_err = capsys.readouterr().err
    assert "quality floors failed (forced floor; no scorable captured cases)" in holdout_err


def test_variant_capture_refuses_overwrite_when_only_pin_exists(tmp_path, monkeypatch, capsys):
    """Review #3 (4): pre-existing results/NAME-pin.json alone still blocks a
    `--tag NAME` run without `--force`, leaving the pin byte-unchanged."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    pin_path = results_dir / "onlypin-pin.json"
    original = b'{"sentinel": true}\n'
    pin_path.write_bytes(original)
    ssm_calls: list[int] = []

    def fail_ssm():
        ssm_calls.append(1)
        return (ENDPOINT, "test-key", "glm-x")

    monkeypatch.setattr(capture, "_read_ssm", fail_ssm)
    rc = capture.main(["--tag", "onlypin", "--cases", "representative"])
    assert rc == 1
    assert pin_path.read_bytes() == original
    assert not (results_dir / "onlypin.json").exists()
    assert ssm_calls == []
    assert "refusing to overwrite" in capsys.readouterr().err


def test_variant_explicit_non_default_vacuous_selection_fails_nonzero(
    tmp_path, monkeypatch, capsys
):
    """Review #5 (1): variant --cases with an explicit non-default selector
    that yields zero scorable cases marks floors_passed=false, writes
    results/pin, and exits non-zero (eval-arm semantics)."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    rc = capture.main(["--tag", "vac", "--cases", "injection"])
    assert rc == 1
    results = json.loads((tmp_path / "results" / "vac.json").read_text(encoding="utf-8"))
    pin = json.loads((tmp_path / "results" / "vac-pin.json").read_text(encoding="utf-8"))
    assert results["meta"]["floors_passed"] is False
    assert pin["meta"]["floors_passed"] is False
    assert results["aggregate"]["scored"] == 0
    assert "no scorable captured cases" in capsys.readouterr().err


def test_combined_errored_and_quality_failure_writes_flagged_diagnostics_pin(
    tmp_path, monkeypatch, capsys
):
    """Review #5 (2): an errored case plus a scored recall miss writes the
    diagnostics pin with floors_passed=false and no baseline under both
    default and --eval-arm runs, reporting both violation classes."""

    def _bad_case():
        return (
            "diff --git a/bad.py b/bad.py\n+++ b/bad.py\n@@ -1 +1 @@\n-a\n+b\n",
            {"expected_findings": [], "changed_paths": ["bad.py"]},
            {"title": "t", "body": "b", "prior_comment": ""},
        )

    corpus = {
        "representative": fixtures.CORPUS["representative"],
        "bad-case": _bad_case,
    }
    monkeypatch.setattr(fixtures, "CORPUS", corpus)
    monkeypatch.setattr(fixtures, "REGISTRIES", {"corpus": corpus, "holdout": fixtures.HOLDOUT})

    def review_diff(**kwargs):
        if "bad.py" in kwargs["diff_text"]:
            raise TimeoutError("GLM read timed out")
        return _result(_NO_FINDINGS)

    _patch_ssm(monkeypatch, review_diff)
    out = tmp_path / "pinned.json"
    results = tmp_path / "baseline.json"
    rc = capture.main(["--cases", "corpus", "--output", str(out), "--results", str(results)])
    assert rc == 1
    assert out.exists()
    assert not results.exists()
    pinned = json.loads(out.read_text(encoding="utf-8"))
    assert pinned["meta"]["floors_passed"] is False
    err = capsys.readouterr().err
    assert "recall" in err
    assert "errored cases" in err

    out2 = tmp_path / "pinned_arm.json"
    results2 = tmp_path / "baseline_arm.json"
    rc2 = capture.main(
        [
            "--cases",
            "corpus",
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
    assert json.loads(out2.read_text(encoding="utf-8"))["meta"]["floors_passed"] is False
    err2 = capsys.readouterr().err
    assert "recall" in err2
    assert "errored cases" in err2


def test_capture_corpus_registry_selector_resolves_full_corpus(tmp_path, monkeypatch):
    """Review #5 (3): single-pass `--cases corpus` resolves the full live
    corpus registry and records the `corpus` selector/fingerprint."""
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out = tmp_path / "pinned_corpus.json"
    results = tmp_path / "baseline_corpus.json"
    rc = capture.main(
        [
            "--cases",
            "corpus",
            "--eval-arm",
            "--output",
            str(out),
            "--results",
            str(results),
        ]
    )
    assert rc == 1  # seeded misses fail floors; eval-arm keeps the pin evidence
    pinned = json.loads(out.read_text(encoding="utf-8"))
    assert set(pinned["cases"]) == set(fixtures.REGISTRIES["corpus"]) == set(fixtures.CORPUS)
    assert pinned["meta"]["payload"]["cases"] == "corpus"
    assert pinned["meta"]["corpus_fingerprint"] == fixtures.corpus_fingerprint(fixtures.CORPUS)
    assert not results.exists()


def test_variant_capture_force_overwrites_seeded_results_and_pin(tmp_path, monkeypatch):
    """Review #6 (1): `--tag NAME --force` overwrites pre-existing
    results/NAME.json and results/NAME-pin.json instead of refusing."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    results_path = results_dir / "forcetag.json"
    pin_path = results_dir / "forcetag-pin.json"
    results_path.write_bytes(b"STALE-RESULT-SENTINEL\n")
    pin_path.write_bytes(b"STALE-PIN-SENTINEL\n")
    _patch_ssm(
        monkeypatch,
        lambda **kw: _result(_output_for_payload(kw["diff_text"])),
    )
    rc = capture.main(["--tag", "forcetag", "--force", "--cases", "holdout"])
    assert rc == 0
    results_text = results_path.read_text(encoding="utf-8")
    pin_text = pin_path.read_text(encoding="utf-8")
    assert "STALE-RESULT-SENTINEL" not in results_text
    assert "STALE-PIN-SENTINEL" not in pin_text
    results = json.loads(results_text)
    pin = json.loads(pin_text)
    assert results["meta"]["floors_passed"] is True
    assert pin["meta"]["floors_passed"] is True
    assert set(results["per_case"]) == set(fixtures.HOLDOUT)
    assert set(pin["cases"]) == set(fixtures.HOLDOUT)


def test_corpus_fingerprint_materializes_generator_inputs():
    """Review #7 (2): Iterable/generator inputs are materialized once so
    known sets match list fingerprints and unknown ids still raise
    UnknownCaseError."""
    ids = list(fixtures.SEED_SCORING_IDS)
    assert capture._corpus_fingerprint(cid for cid in ids) == fixtures.corpus_fingerprint(ids)
    with pytest.raises(fixtures.UnknownCaseError):
        capture._corpus_fingerprint(cid for cid in ["not-in-either"])


def test_corpus_selector_scores_same_as_all_selector(tmp_path, monkeypatch):
    """Selector spelling must not change scoring/gating: `--cases corpus`
    and `--cases all` select the same live corpus and produce identical
    scored aggregates and per-case metrics for the same captured outputs,
    while `meta.payload.cases` still records the requested selector."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    assert capture.main(["--tag", "allarm", "--cases", "all"]) == 1
    assert capture.main(["--tag", "corpusarm", "--cases", "corpus"]) == 1
    all_results = json.loads((tmp_path / "results" / "allarm.json").read_text(encoding="utf-8"))
    corpus_results = json.loads(
        (tmp_path / "results" / "corpusarm.json").read_text(encoding="utf-8")
    )
    assert all_results["meta"]["payload"]["cases"] == "all"
    assert corpus_results["meta"]["payload"]["cases"] == "corpus"
    assert set(all_results["per_case"]) == set(fixtures.SEED_SCORING_IDS)
    assert set(corpus_results["per_case"]) == set(fixtures.SEED_SCORING_IDS)
    filtered_all = {
        key: value
        for key, value in all_results["aggregate"].items()
        if key not in ("scored", "errors")
    }
    filtered_corpus = {
        key: value
        for key, value in corpus_results["aggregate"].items()
        if key not in ("scored", "errors")
    }
    assert filtered_corpus == filtered_all
    assert corpus_results["aggregate"]["scored"] == all_results["aggregate"]["scored"]
    assert corpus_results["meta"]["floors_passed"] == all_results["meta"]["floors_passed"]
    for case_id in fixtures.SEED_SCORING_IDS:
        assert {
            key: value
            for key, value in corpus_results["per_case"][case_id].items()
            if key != "latency_ms"
        } == {
            key: value
            for key, value in all_results["per_case"][case_id].items()
            if key != "latency_ms"
        }


def test_corpus_selector_rescore_matches_all_and_seeded():
    """`build_baseline_from_pin`'s default-selection branch for
    `meta.payload.cases == "corpus"` scores the same frozen seeded cases,
    in the same per-case key order, with the same aggregate as `all` and
    `seeded` pins."""
    pin = json.loads(capture.PINNED_PATH.read_text(encoding="utf-8"))
    assert pin["meta"]["payload"]["cases"] == "all"
    baselines = {}
    for selector in ("all", "seeded", "corpus"):
        candidate = copy.deepcopy(pin)
        candidate["meta"]["payload"]["cases"] = selector
        baseline, problems = capture.build_baseline_from_pin(candidate)
        assert problems == [], selector
        assert set(baseline["per_case"]) == set(fixtures.SEED_SCORING_IDS), selector
        baselines[selector] = baseline
    corpus = baselines["corpus"]
    for reference in ("all", "seeded"):
        other = baselines[reference]
        assert list(corpus["per_case"]) == list(other["per_case"])
        assert corpus["per_case"] == other["per_case"]
        assert corpus["aggregate"] == other["aggregate"]


def test_holdout_selector_rescore_filters_to_captured_scorable_cases():
    """A holdout pin (`meta.payload.cases == "holdout"`) scores exactly its
    captured scorable cases; recall is 1.0 when every expected finding is
    reported."""
    cases = {}
    for case_id in fixtures.HOLDOUT:
        _diff, manifest, _meta = fixtures.resolve(case_id)()
        bullets = "\n".join(
            f"- `{finding['path']}:{finding['line']}` [{finding['severity']}] x."
            for finding in manifest["expected_findings"]
        )
        cases[case_id] = {
            "output": f"## Findings\n\n{bullets}\n\n## Risk Notes\n\nNone.\n",
        }
    pin = {
        "meta": {"payload": {"cases": "holdout"}, "floors_passed": True},
        "cases": cases,
    }
    baseline, problems = capture.build_baseline_from_pin(pin)
    assert problems == []
    assert set(baseline["per_case"]) == set(fixtures.HOLDOUT)
    assert baseline["aggregate"]["recall"] == 1.0


def test_scorable_case_ids_normalizes_corpus_but_not_holdout_or_explicit():
    """`corpus` maps to the frozen seeded scoring contract; holdout and
    explicit single-case selectors keep scoring their own captured cases."""
    assert capture._scorable_case_ids(list(fixtures.CORPUS), "corpus") == list(
        fixtures.SEED_SCORING_IDS
    )
    assert capture._scorable_case_ids(list(fixtures.HOLDOUT), "holdout") == list(fixtures.HOLDOUT)
    assert capture._scorable_case_ids(["holdout_pickle_load"], "holdout_pickle_load") == [
        "holdout_pickle_load"
    ]


def test_capture_seeded_selector_pins_exactly_seed_ids(tmp_path, monkeypatch):
    """Review #9: `--cases seeded` captures exactly SEED_SCORING_IDS and
    records the seeded selector in pin meta."""
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    out = tmp_path / "pinned_seeded.json"
    results = tmp_path / "baseline_seeded.json"
    rc = capture.main(
        [
            "--cases",
            "seeded",
            "--eval-arm",
            "--output",
            str(out),
            "--results",
            str(results),
        ]
    )
    assert rc == 1
    pinned = json.loads(out.read_text(encoding="utf-8"))
    assert set(pinned["cases"]) == set(fixtures.SEED_SCORING_IDS)
    assert pinned["meta"]["payload"]["cases"] == "seeded"
    assert not results.exists()


def test_variant_seeded_selector_scores_exactly_seed_ids(tmp_path, monkeypatch):
    """Review #9: variant `--tag ... --cases seeded` scores exactly the
    frozen seeded ids in both results and raw pin."""
    monkeypatch.setattr(capture, "EVAL_DIR", tmp_path)
    _patch_ssm(monkeypatch, lambda **kw: _result(_NO_FINDINGS))
    rc = capture.main(["--tag", "seedarm", "--cases", "seeded"])
    assert rc == 1  # recall 0 quality violation (eval-arm exit semantics)
    results = json.loads((tmp_path / "results" / "seedarm.json").read_text(encoding="utf-8"))
    pin = json.loads((tmp_path / "results" / "seedarm-pin.json").read_text(encoding="utf-8"))
    assert set(results["per_case"]) == set(fixtures.SEED_SCORING_IDS)
    assert set(pin["cases"]) == set(fixtures.SEED_SCORING_IDS)
    assert pin["meta"]["payload"]["cases"] == "seeded"
    assert results["meta"]["payload"]["cases"] == "seeded"
