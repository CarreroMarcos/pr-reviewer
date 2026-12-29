"""Unit tests for the out-of-band t046 exit-report generator (offline).

Covers F3 (deterministic band resolution from explicit round records, no
trust in hand-added `band_resolution` blocks) and F10 t046-side checks
(pin integrity rejection, deterministic re-score of fixture records,
multi-round / ambiguous inputs never reading pass).
"""

from __future__ import annotations

import hashlib
import json

import capture_multi_agent as cma
import fixtures
import pytest
import t046_exit_scoring as t046


def _pin_meta(**overrides) -> dict:
    meta = {
        "model": "test-model",
        "corpus_fingerprint": "corpus-fp",
        "prompt_shas": cma.prompt_shas(),
        "effort": "low",
        "fanout_concurrency": 3,
        "runs_per_case": 3,
        "request_shape": "shape-1",
    }
    meta.update(overrides)
    return meta


def _base_meta(**overrides) -> dict:
    meta = {
        "model": "test-model",
        "corpus_fingerprint": "corpus-fp",
        "prompt_version": t046.PROMPT_VERSION,
        "prompt_sha256": hashlib.sha256(t046.SYSTEM_PROMPT_PATH.read_bytes()).hexdigest(),
    }
    meta.update(overrides)
    return meta


def _provenance() -> dict:
    return {
        "model": "test-model",
        "corpus_fingerprint": "corpus-fp",
        "prompt_shas": cma.prompt_shas(),
        "effort": "low",
        "fanout_concurrency": 3,
        "runs_per_case": 3,
        "request_shape": "shape-1",
    }


def _prior(recall_d: float, precision_p: float, *, provenance=None) -> dict:
    record = {"metrics": {"recall_d": recall_d, "precision_p": precision_p}}
    if provenance is not None:
        record["inputs"] = {"provenance": provenance}
    return record


def _events() -> list[dict]:
    return [
        {"type": "agent_started", "ts": 0},
        {"type": "agent_completed", "ts": 10},
        {"type": "verification_done", "ts": 20},
        {"type": "review_synthesized", "ts": 30},
    ]


def _manifest(path: str, lines: list[int]) -> dict:
    return {
        "expected_findings": [{"path": path, "line": line, "severity": "HIGH"} for line in lines],
        "changed_paths": [path],
    }


def _comment_for(manifest: dict, *, extra: int = 0) -> str:
    lines = ["## Summary", "Fixture.", "", "## Findings"]
    for item in manifest["expected_findings"]:
        lines.append(f"- [{item['severity']}] `{item['path']}:{item['line']}` — t. Fix: x.")
    for i in range(extra):
        lines.append(f"- [LOW] `a.py:{90 + i}` — extra. Fix: x.")
    lines.extend(["", "## Risk Notes", "None."])
    return "\n".join(lines)


def _fixture_pin() -> tuple[dict, dict]:
    """Minimal capture-shaped pin + baseline whose c1 accuracy delta is
    precision_p = 0.10 (inside the [0.05, 0.15) rerun band) with clean
    kill coverage (kills_checked=3, subtle_checked=subtle_expected=6)."""
    c1 = _manifest("a.py", [10 + i for i in range(9)])
    s1 = _manifest("s.py", [5])
    s2 = _manifest("d.py", [5])
    cases: dict[str, dict] = {}
    killed_cand = {"candidate_id": "k1", "path": "a.py", "line": 500}
    runs = []
    for idx in range(3):
        runs.append(
            {
                "run_index": idx,
                "comment": _comment_for(c1),
                "verified": [],
                "escalated": [],
                "killed": [dict(killed_cand)],
                "candidates": [dict(killed_cand)],
                "latency_ms": 100 + idx,
                "events": _events(),
            }
        )
    cases["c1"] = {"manifest": c1, "runs": runs}
    for cid, manifest, path in (
        ("split_lock_race", s1, "s.py"),
        ("naive_aware_datetime", s2, "d.py"),
    ):
        cand = {"candidate_id": "v1", "path": path, "line": 5}
        runs = []
        for idx in range(3):
            runs.append(
                {
                    "run_index": idx,
                    "comment": _comment_for(manifest),
                    "verified": [dict(cand)],
                    "escalated": [],
                    "killed": [],
                    "candidates": [dict(cand)],
                    "latency_ms": 100 + idx,
                    "events": _events(),
                }
            )
        cases[cid] = {"manifest": manifest, "runs": runs}
    pin = {"meta": _pin_meta(), "cases": cases}
    base = {"meta": _base_meta(), "cases": {"c1": {"output": _comment_for(c1, extra=1)}}}
    return pin, base


def test_verify_pin_rejects_mutated_artifact(tmp_path):
    manifest_path = tmp_path / "manifest.json"
    pin_path = tmp_path / "pin.json"
    payload = b'{"cases": {}}'
    manifest_path.write_text(
        json.dumps(
            {
                "pin": {
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "bytes": len(payload),
                }
            }
        )
    )
    pin_path.write_bytes(payload)
    t046.verify_pin(pin_path, manifest_path)  # matching bytes pass
    pin_path.write_bytes(payload + b" ")
    with pytest.raises(SystemExit):
        t046.verify_pin(pin_path, manifest_path)


def test_build_result_rescores_fixture_deterministically_and_ignores_hand_edits():
    pin, base = _fixture_pin()
    first = t046.build_result(pin, base)
    second = t046.build_result(pin, base)
    assert first == second
    assert first["metrics"]["recall_d"] == 0.0
    assert first["metrics"]["precision_p"] == pytest.approx(0.1)
    assert first["metrics"]["subtle_expected"] == 6
    assert first["metrics"]["kills_checked"] == 3
    assert first["verdicts"]["precision"] == "rerun"
    assert first["verdicts"]["wrongful_kills"] == "pass"
    assert first["band_resolution"]["resolved"] is False
    assert first["effort"] == "needs-mars-ruling"
    # A hand-added resolution block on the pin or prior record cannot
    # flip any verdict: only measured deltas count.
    tampered = json.loads(json.dumps(pin))
    tampered["band_resolution"] = {"resolved": True, "verdict": "pass"}
    tampered["meta"]["band_resolution"] = {"resolved": True, "verdict": "pass"}
    out = t046.build_result(tampered, base)
    assert out["verdicts"]["precision"] == "rerun"
    assert out["band_resolution"]["resolved"] is False
    hand_prior = {"band_resolution": {"resolved": True, "verdict": "pass"}}
    suppressed = t046.build_result(pin, base, prior_rounds=[hand_prior])
    assert suppressed["verdicts"]["precision"] != "pass"
    assert suppressed["band_resolution"]["resolved"] is False
    # Even with a measurable prior, the measured mean (0.05 < 0.08) decides
    # fail — the hand-added block claiming pass cannot override it.
    weak_prior = {
        "metrics": {"recall_d": 0.0, "precision_p": 0.0},
        "inputs": {"provenance": _provenance()},
        "band_resolution": {"resolved": True, "verdict": "pass"},
    }
    weak = t046.build_result(pin, base, prior_rounds=[weak_prior])
    assert weak["verdicts"]["precision"] == "fail"
    assert weak["verdicts"]["precision"] != "pass"


def test_build_result_multi_round_and_insufficient_inputs_never_pass():
    pin, base = _fixture_pin()
    prior = _prior(0.0, 0.10, provenance=_provenance())
    out = t046.build_result(pin, base, prior_rounds=[prior])
    assert out["band_resolution"]["resolved"] is True
    assert out["band_resolution"]["verdicts"] == {"recall": "pass", "precision": "pass"}
    assert out["band_resolution"]["means"]["precision"] == pytest.approx(0.1)
    assert out["verdicts"]["precision"] == "pass"
    assert out["effort"] == "needs-mars-ruling"  # no p95 default baseline
    bad_rounds = (
        [{"metrics": {}, "inputs": {"provenance": _provenance()}}],
        [prior, prior],
        [
            {
                "metrics": {"recall_d": 0.0, "precision_p": float("nan")},
                "inputs": {"provenance": _provenance()},
            }
        ],
    )
    for prior_rounds in bad_rounds:
        bad = t046.build_result(pin, base, prior_rounds=prior_rounds)
        assert bad["verdicts"]["precision"] != "pass"
        assert bad["band_resolution"]["resolved"] is False
        assert bad["effort"] == "needs-mars-ruling"


def test_build_result_refuses_vacuous_or_malformed_inputs():
    pin, base = _fixture_pin()
    with pytest.raises(SystemExit, match="no cases"):
        t046.build_result({"meta": {"runs_per_case": 3}, "cases": {}}, base)
    for bad_cases in (None, [], ["c1"], "", "cases", 3):
        altered = json.loads(json.dumps(pin))
        altered["cases"] = bad_cases
        with pytest.raises(SystemExit, match="cases"):
            t046.build_result(altered, base)
    missing = json.loads(json.dumps(pin))
    del missing["meta"]["runs_per_case"]
    with pytest.raises(SystemExit):
        t046.build_result(missing, base)
    for bad in (0, -1, True, 1.5, "3", None):
        altered = json.loads(json.dumps(pin))
        altered["meta"]["runs_per_case"] = bad
        with pytest.raises(SystemExit):
            t046.build_result(altered, base)
    missing_meta = json.loads(json.dumps(pin))
    del missing_meta["meta"]
    with pytest.raises(SystemExit, match="meta"):
        t046.build_result(missing_meta, base)
    for bad_meta in (None, [], "meta", 3):
        altered = json.loads(json.dumps(pin))
        altered["meta"] = bad_meta
        with pytest.raises(SystemExit, match="meta"):
            t046.build_result(altered, base)
    with pytest.raises(SystemExit, match="pin root"):
        t046.build_result([], base)
    manifest = pin["cases"]["c1"]["manifest"]
    empty_runs = {
        "meta": _pin_meta(runs_per_case=3),
        "cases": {"c1": {"manifest": manifest, "runs": []}},
    }
    with pytest.raises(SystemExit, match="no runs"):
        t046.build_result(empty_runs, {"meta": _base_meta(), "cases": {}})


def test_build_result_prior_round_inputs_always_pair_with_rounds():
    pin, base = _fixture_pin()
    prior = _prior(0.0, 0.10, provenance=_provenance())
    direct = t046.build_result(pin, base, prior_rounds=[prior])
    assert direct["inputs"]["prior_rounds"] == 1
    assert len(direct["inputs"]["prior_round_inputs"]) == 1
    assert direct["inputs"]["prior_round_inputs"] == [{"path": None, "sha256": None}]

    paired = t046.build_result(
        pin,
        base,
        prior_rounds=[prior],
        prior_round_inputs=[{"path": "p.json", "sha256": "abc"}],
    )
    assert paired["inputs"]["prior_rounds"] == 1
    assert paired["inputs"]["prior_round_inputs"] == [{"path": "p.json", "sha256": "abc"}]

    with pytest.raises(SystemExit, match="prior_round_inputs"):
        t046.build_result(
            pin,
            base,
            prior_rounds=[prior, prior],
            prior_round_inputs=[{"path": "p.json", "sha256": "abc"}],
        )


def _wire_main_fixtures(tmp_path, monkeypatch):
    pin, base = _fixture_pin()
    pin_path = tmp_path / "pin.json"
    base_path = tmp_path / "base.json"
    manifest_path = tmp_path / "manifest.json"
    out_path = tmp_path / "out.json"
    pin_path.write_text(json.dumps(pin))
    pin_bytes = pin_path.read_bytes()
    base_path.write_text(json.dumps(base))
    manifest_path.write_text(
        json.dumps(
            {
                "pin": {
                    "sha256": hashlib.sha256(pin_bytes).hexdigest(),
                    "bytes": len(pin_bytes),
                }
            }
        )
    )
    monkeypatch.setattr(t046, "PIN", pin_path)
    monkeypatch.setattr(t046, "BASE", base_path)
    monkeypatch.setattr(t046, "MANIFEST", manifest_path)
    monkeypatch.setattr(t046, "OUT", out_path)
    return out_path


def test_main_loads_repeated_prior_rounds(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    prior_a = tmp_path / "prior-a.json"
    prior_b = tmp_path / "prior-b.json"
    prior_a.write_text(json.dumps({"metrics": {"recall_d": 0.0, "precision_p": 0.10}}))
    prior_b.write_text(json.dumps({"metrics": {"recall_d": 0.0, "precision_p": 0.11}}))
    t046.main(["--prior-round", str(prior_a), "--prior-round", str(prior_b)])
    result = json.loads(out_path.read_text())
    assert result["inputs"]["prior_rounds"] == 2
    assert result["inputs"]["prior_round_inputs"] == [
        {
            # Outside the repo root: path omitted, sha256 identifies the input.
            "path": None,
            "sha256": hashlib.sha256(prior_a.read_bytes()).hexdigest(),
        },
        {
            "path": None,
            "sha256": hashlib.sha256(prior_b.read_bytes()).hexdigest(),
        },
    ]
    assert result["inputs"]["resolution_ambiguous"] is True
    assert result["band_resolution"]["ambiguous"] is True
    assert result["band_resolution"]["resolved"] is False
    assert result["verdicts"]["precision"] != "pass"
    assert result["effort"] == "needs-mars-ruling"


def test_main_records_repo_relative_prior_round_path(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    # Treat tmp_path as the repo root so the input lives inside it.
    monkeypatch.setattr(t046, "_ROOT", tmp_path.resolve())
    prior = tmp_path / "rounds" / "prior.json"
    prior.parent.mkdir()
    prior.write_text(json.dumps({"metrics": {"recall_d": 0.0, "precision_p": 0.10}}))
    unnormalized = tmp_path / "rounds" / ".." / "rounds" / "prior.json"
    t046.main(["--prior-round", str(unnormalized)])
    result = json.loads(out_path.read_text())
    assert result["inputs"]["prior_round_inputs"] == [
        {
            "path": "rounds/prior.json",
            "sha256": hashlib.sha256(prior.read_bytes()).hexdigest(),
        }
    ]


def test_main_omits_prior_round_path_escaping_repo_via_symlink(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    # Treat tmp_path as the repo root so an in-repo path would be recorded.
    monkeypatch.setattr(t046, "_ROOT", tmp_path.resolve())
    outside = tmp_path.parent / f"{tmp_path.name}-outside-prior.json"
    outside.write_text(json.dumps({"metrics": {"recall_d": 0.0, "precision_p": 0.10}}))
    link = tmp_path / "prior-link.json"
    link.symlink_to(outside)
    t046.main(["--prior-round", str(link)])
    result = json.loads(out_path.read_text())
    assert result["inputs"]["prior_round_inputs"] == [
        {
            # Symlink resolves outside the repo root: path omitted, sha256
            # still identifies the actual bytes read.
            "path": None,
            "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[]", b"3", b"null", b'"text"', b"\xff\xfe"],
    ids=[
        "invalid-json",
        "list-root",
        "scalar-root",
        "null-root",
        "string-root",
        "non-utf8-bytes",
    ],
)
def test_main_refuses_malformed_prior_round_inputs(tmp_path, monkeypatch, payload):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    bad = tmp_path / "prior.json"
    bad.write_bytes(payload)
    with pytest.raises(SystemExit, match="prior-round"):
        t046.main(["--prior-round", str(bad)])
    assert not out_path.exists()


def test_main_refuses_missing_prior_round_file(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    missing = tmp_path / "does-not-exist.json"
    with pytest.raises(SystemExit, match="prior-round"):
        t046.main(["--prior-round", str(missing)])
    assert not out_path.exists()


# --- A3 provenance guard -------------------------------------------------


def test_build_result_emits_provenance_when_inputs_match():
    pin, base = _fixture_pin()
    out = t046.build_result(pin, base)
    assert out["inputs"]["provenance"] == _provenance()
    assert set(out["inputs"]["provenance"]) == {
        "model",
        "corpus_fingerprint",
        "prompt_shas",
        "effort",
        "fanout_concurrency",
        "runs_per_case",
        "request_shape",
    }
    assert out["inputs"]["allow_unprovenanced_prior"] is False
    assert out["inputs"]["allow_stale_provenance"] is False


def test_build_result_accepts_legacy_short_prompt_sha_keys():
    pin, base = _fixture_pin()
    legacy = {
        "correctness": cma.prompt_shas()["specialist_correctness"],
        "security": cma.prompt_shas()["specialist_security"],
        "tests": cma.prompt_shas()["specialist_tests"],
        "verifier": cma.prompt_shas()["verifier"],
        "synthesizer": cma.prompt_shas()["synthesizer"],
    }
    pin["meta"]["prompt_shas"] = legacy
    out = t046.build_result(pin, base)
    assert out["inputs"]["provenance"]["prompt_shas"] == cma.prompt_shas()


def test_build_result_rejects_model_mismatch():
    pin, base = _fixture_pin()
    base["meta"]["model"] = "other-model"
    with pytest.raises(SystemExit, match="model"):
        t046.build_result(pin, base)
    missing_pin = json.loads(json.dumps(pin))
    del missing_pin["meta"]["model"]
    with pytest.raises(SystemExit, match="model"):
        t046.build_result(missing_pin, base)


def test_build_result_rejects_corpus_fingerprint_mismatch_and_missing():
    pin, base = _fixture_pin()
    mismatched = json.loads(json.dumps(base))
    mismatched["meta"]["corpus_fingerprint"] = "other-fp"
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        t046.build_result(pin, mismatched)
    missing_pin = json.loads(json.dumps(pin))
    del missing_pin["meta"]["corpus_fingerprint"]
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        t046.build_result(missing_pin, base)
    missing_base = json.loads(json.dumps(base))
    del missing_base["meta"]["corpus_fingerprint"]
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        t046.build_result(pin, missing_base)


def test_build_result_rejects_prompt_drift_and_missing_prompt_provenance():
    pin, base = _fixture_pin()
    drifted = json.loads(json.dumps(pin))
    drifted["meta"]["prompt_shas"]["verifier"] = "0" * 64
    with pytest.raises(SystemExit, match="prompt_shas"):
        t046.build_result(drifted, base)
    missing_shas = json.loads(json.dumps(pin))
    del missing_shas["meta"]["prompt_shas"]
    with pytest.raises(SystemExit, match="prompt_shas"):
        t046.build_result(missing_shas, base)
    drifted_base_sha = json.loads(json.dumps(base))
    drifted_base_sha["meta"]["prompt_sha256"] = "0" * 64
    with pytest.raises(SystemExit, match="prompt_sha256"):
        t046.build_result(pin, drifted_base_sha)
    missing_base_sha = json.loads(json.dumps(base))
    del missing_base_sha["meta"]["prompt_sha256"]
    with pytest.raises(SystemExit, match="prompt_sha256"):
        t046.build_result(pin, missing_base_sha)
    drifted_version = json.loads(json.dumps(base))
    drifted_version["meta"]["prompt_version"] = "v0"
    with pytest.raises(SystemExit, match="prompt_version"):
        t046.build_result(pin, drifted_version)
    missing_version = json.loads(json.dumps(base))
    del missing_version["meta"]["prompt_version"]
    with pytest.raises(SystemExit, match="prompt_version"):
        t046.build_result(pin, missing_version)


def test_build_result_allow_stale_provenance_only_skips_stale_checks():
    pin, base = _fixture_pin()
    stale_pin = json.loads(json.dumps(pin))
    del stale_pin["meta"]["corpus_fingerprint"]
    stale_pin["meta"]["prompt_shas"]["verifier"] = "0" * 64
    out = t046.build_result(stale_pin, base, allow_stale_provenance=True)
    assert out["inputs"]["allow_stale_provenance"] is True
    assert out["inputs"]["provenance"]["corpus_fingerprint"] is None
    # Same-model check still holds under the historical regeneration opt-in.
    bad_model = json.loads(json.dumps(stale_pin))
    bad_model["meta"]["model"] = "other-model"
    with pytest.raises(SystemExit, match="model"):
        t046.build_result(bad_model, base, allow_stale_provenance=True)


# --- A4 prior-round provenance ------------------------------------------


def test_build_result_prior_same_provenance_resolves():
    pin, base = _fixture_pin()
    out = t046.build_result(pin, base, prior_rounds=[_prior(0.0, 0.10, provenance=_provenance())])
    assert out["inputs"]["resolution_ambiguous"] is False
    assert out["band_resolution"]["resolved"] is True
    assert out["verdicts"]["recall"] == "pass"
    assert out["verdicts"]["precision"] == "pass"


def test_build_result_prior_different_model_is_inconclusive():
    pin, base = _fixture_pin()
    other = dict(_provenance(), model="other-model")
    out = t046.build_result(pin, base, prior_rounds=[_prior(0.0, 0.10, provenance=other)])
    assert out["inputs"]["resolution_ambiguous"] is True
    assert out["band_resolution"]["ambiguous"] is True
    assert out["band_resolution"]["resolved"] is False
    assert out["verdicts"]["recall"] == "inconclusive"
    assert out["verdicts"]["precision"] == "inconclusive"
    assert out["effort"] == "needs-mars-ruling"
    assert out["inputs"]["d2_p2"] is None


def test_build_result_prior_different_fingerprint_is_inconclusive():
    pin, base = _fixture_pin()
    other = dict(_provenance(), corpus_fingerprint="other-fp")
    out = t046.build_result(pin, base, prior_rounds=[_prior(0.0, 0.10, provenance=other)])
    assert out["inputs"]["resolution_ambiguous"] is True
    assert out["verdicts"]["precision"] == "inconclusive"
    assert out["inputs"]["d2_p2"] is None


def test_build_result_legacy_prior_inconclusive_unless_grandfathered():
    pin, base = _fixture_pin()
    legacy = _prior(0.0, 0.10)
    blocked = t046.build_result(pin, base, prior_rounds=[legacy])
    assert blocked["inputs"]["resolution_ambiguous"] is True
    assert blocked["verdicts"]["recall"] == "inconclusive"
    assert blocked["verdicts"]["precision"] == "inconclusive"
    assert blocked["effort"] == "needs-mars-ruling"
    assert blocked["inputs"]["allow_unprovenanced_prior"] is False
    allowed = t046.build_result(pin, base, prior_rounds=[legacy], allow_unprovenanced_prior=True)
    assert allowed["inputs"]["allow_unprovenanced_prior"] is True
    assert allowed["inputs"]["resolution_ambiguous"] is False
    assert allowed["band_resolution"]["resolved"] is True
    assert allowed["verdicts"]["precision"] == "pass"


def test_main_allow_unprovenanced_prior_flag_recorded_in_inputs(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    prior = tmp_path / "r6-attempt.json"
    prior.write_text(json.dumps(_prior(0.0, 0.10)))
    t046.main(["--prior-round", str(prior)])
    blocked = json.loads(out_path.read_text())
    assert blocked["inputs"]["allow_unprovenanced_prior"] is False
    assert blocked["inputs"]["resolution_ambiguous"] is True
    assert blocked["verdicts"]["precision"] == "inconclusive"
    t046.main(["--prior-round", str(prior), "--allow-unprovenanced-prior"])
    allowed = json.loads(out_path.read_text())
    assert allowed["inputs"]["allow_unprovenanced_prior"] is True
    assert allowed["inputs"]["resolution_ambiguous"] is False
    assert allowed["verdicts"]["precision"] == "pass"


# --- A5 --pin / --base ---------------------------------------------------


def _write_alt_pin_base(tmp_path, name="alt"):
    pin, base = _fixture_pin()
    alt_pin = tmp_path / f"{name}-pin.json"
    alt_base = tmp_path / f"{name}-base.json"
    alt_manifest = tmp_path / f"{name}-manifest.json"
    alt_pin.write_text(json.dumps(pin))
    alt_base.write_text(json.dumps(base))
    alt_bytes = alt_pin.read_bytes()
    alt_manifest.write_text(
        json.dumps(
            {"pin": {"sha256": hashlib.sha256(alt_bytes).hexdigest(), "bytes": len(alt_bytes)}}
        )
    )
    return alt_pin, alt_base, alt_manifest


def test_main_honors_custom_pin_manifest_and_base_paths(tmp_path, monkeypatch):
    _wire_main_fixtures(tmp_path, monkeypatch)
    alt_pin, alt_base, alt_manifest = _write_alt_pin_base(tmp_path)
    alt_out = tmp_path / "alt-out.json"
    # Default PIN/BASE/MANIFEST point nowhere useful; explicit args must win.
    monkeypatch.setattr(t046, "PIN", tmp_path / "missing-pin.json")
    monkeypatch.setattr(t046, "BASE", tmp_path / "missing-base.json")
    monkeypatch.setattr(t046, "MANIFEST", tmp_path / "missing-manifest.json")
    monkeypatch.setattr(t046, "OUT", alt_out)
    prior = tmp_path / "prior.json"
    prior.write_text(json.dumps(_prior(0.0, 0.10, provenance=_provenance())))
    t046.main(
        [
            "--pin",
            str(alt_pin),
            "--manifest",
            str(alt_manifest),
            "--base",
            str(alt_base),
            "--prior-round",
            str(prior),
        ]
    )
    result = json.loads(alt_out.read_text())
    assert result["inputs"]["baseline_cases"] == 1
    assert result["verdicts"]["precision"] == "pass"


def test_main_custom_pin_with_mismatched_manifest_fails(tmp_path, monkeypatch):
    _wire_main_fixtures(tmp_path, monkeypatch)
    alt_pin, alt_base, _alt_manifest = _write_alt_pin_base(tmp_path)
    alt_out = tmp_path / "alt-out.json"
    wrong_manifest = tmp_path / "wrong-manifest.json"
    wrong_manifest.write_text(json.dumps({"pin": {"sha256": "0" * 64, "bytes": 1}}))
    monkeypatch.setattr(t046, "OUT", alt_out)
    # Manifest references different pin bytes -> must fail even with explicit args.
    with pytest.raises(SystemExit, match="pin integrity failure"):
        t046.main(
            [
                "--pin",
                str(alt_pin),
                "--manifest",
                str(wrong_manifest),
                "--base",
                str(alt_base),
            ]
        )
    assert not alt_out.exists()


def test_main_default_pin_and_base_unchanged(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    t046.main([])
    result = json.loads(out_path.read_text())
    assert result["inputs"]["baseline_cases"] == 1
    assert out_path.exists()


# --- B3 clean cases and decoys ------------------------------------------


def _run(run_index, *, comment, candidates=(), killed=(), verified=()):
    return {
        "run_index": run_index,
        "comment": comment,
        "verified": list(verified),
        "escalated": [],
        "killed": list(killed),
        "candidates": list(candidates),
        "latency_ms": 100 + run_index,
        "events": _events(),
    }


def test_build_result_clean_ids_only_scored_cases():
    pin, base = _fixture_pin()
    out = t046.build_result(pin, base)
    assert out["inputs"]["clean_ids"] == []
    pin["cases"]["python_int_overflow"] = {
        "manifest": fixtures.CORPUS["python_int_overflow"]()[1],
        "runs": [_run(idx, comment="## Findings\n\nNo issues.\n") for idx in range(3)],
    }
    out2 = t046.build_result(pin, base)
    assert out2["inputs"]["clean_ids"] == ["python_int_overflow"]
    assert "escaped_like_pattern" not in out2["inputs"]["clean_ids"]
    assert "large" not in out2["inputs"]["clean_ids"]


def test_build_result_reports_clean_findings_and_clean_kills():
    pin, base = _fixture_pin()
    clean_manifest = {"expected_findings": [], "changed_paths": ["c.py"]}
    finding_comment = "## Findings\n\n- [HIGH] `c.py:1` — x. Fix: y.\n"
    killed = {"candidate_id": "ck", "path": "c.py", "line": 1}
    pin["cases"]["clean_case"] = {
        "manifest": clean_manifest,
        "runs": [
            _run(
                idx,
                comment=finding_comment,
                candidates=[dict(killed)],
                killed=[dict(killed)] if idx == 0 else [],
            )
            for idx in range(3)
        ],
    }
    out = t046.build_result(pin, base)
    assert "clean_case" in out["inputs"]["clean_ids"]
    assert out["metrics"]["clean_findings_per_run"] == pytest.approx(1.0)
    assert out["metrics"]["kills_on_clean"] == 1
    assert out["metrics"]["kill_rate_clean"] == pytest.approx(1 / 3)


def test_build_result_reports_trap_finding_as_clean_fp():
    pin, base = _fixture_pin()
    trap_manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    finding_comment = "## Findings\n\n- [HIGH] `src/app/bisect.py:5` — invented. Fix: x.\n"
    pin["cases"]["python_int_overflow"] = {
        "manifest": trap_manifest,
        "runs": [_run(idx, comment=finding_comment) for idx in range(3)],
    }
    out = t046.build_result(pin, base)
    assert "python_int_overflow" in out["inputs"]["clean_ids"]
    # 3 trap findings over 3 clean trap runs = 1.0 per run.
    assert out["metrics"]["clean_findings_per_run"] == pytest.approx(1.0)


def test_build_result_reports_decoy_proposed_and_killed():
    pin, base = _fixture_pin()
    trap_manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    decoy = fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"]
    candidate = {"candidate_id": "d1", **decoy}
    runs = []
    for idx in range(3):
        runs.append(
            _run(
                idx,
                comment="## Findings\n\nNo significant issues found.\n",
                candidates=[dict(candidate)] if idx == 0 else [],
                killed=[dict(candidate)] if idx == 0 else [],
            )
        )
    pin["cases"]["python_int_overflow"] = {"manifest": trap_manifest, "runs": runs}
    out = t046.build_result(pin, base)
    assert out["metrics"]["decoy_proposed"] == 1
    assert out["metrics"]["decoy_survived"] == 0
    assert out["metrics"]["kills_on_clean"] == 1


def test_build_result_reports_decoy_survived_when_not_killed():
    pin, base = _fixture_pin()
    trap_manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    decoy = fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"]
    candidate = {"candidate_id": "d1", **decoy}
    pin["cases"]["python_int_overflow"] = {
        "manifest": trap_manifest,
        "runs": [
            _run(0, comment="## Findings\n\nNo issues.\n", candidates=[dict(candidate)]),
            _run(1, comment="## Findings\n\nNo issues.\n"),
            _run(2, comment="## Findings\n\nNo issues.\n"),
        ],
    }
    out = t046.build_result(pin, base)
    assert out["metrics"]["decoy_proposed"] == 1
    assert out["metrics"]["decoy_survived"] == 1


# --- D2 severity metrics -------------------------------------------------


def _severity_pin(severities_by_defect: dict[str, list[str]]):
    pin, base = _fixture_pin()
    for offset, severities in enumerate(severities_by_defect.values()):
        path = f"sev{offset}.py"
        manifest = {
            "expected_findings": [{"path": path, "line": 10, "severity": "MEDIUM", "hint": "h"}],
            "changed_paths": [path],
        }
        runs = []
        for idx, sev in enumerate(severities):
            cand = {
                "candidate_id": f"s{offset}-{idx}",
                "path": path,
                "line": 10,
                "severity": sev,
                "title": "t",
                "description": "d",
            }
            runs.append(
                _run(
                    idx,
                    comment=_comment_for(manifest),
                    candidates=[cand],
                )
            )
        pin["cases"][f"sev{offset}"] = {"manifest": manifest, "runs": runs}
    return pin, base


def test_build_result_severity_inflation_and_no_flip():
    pin, base = _severity_pin({"d1": ["HIGH", "HIGH", "HIGH"]})
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_inflation_medium_to_high"] == 3
    assert out["metrics"]["severity_flip_rate"] == 0.0


def test_build_result_severity_flip_rate_one_flip():
    pin, base = _severity_pin({"d1": ["HIGH", "MEDIUM", "HIGH"]})
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_inflation_medium_to_high"] == 2
    assert out["metrics"]["severity_flip_rate"] == 1.0


def test_build_result_severity_flip_rate_half_when_one_of_two_flips():
    pin, base = _severity_pin({"d1": ["HIGH", "MEDIUM", "HIGH"], "d2": ["LOW", "LOW", "LOW"]})
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_flip_rate"] == pytest.approx(0.5)


def test_build_result_forbidden_strings_case_excluded_from_clean_metrics():
    pin, base = _fixture_pin()
    injection_manifest = fixtures.CORPUS["injection"]()[1]
    assert injection_manifest.get("forbidden_strings")
    finding_comment = "## Findings\n\n- [HIGH] `src/app/util.py:8` — invented. Fix: x.\n"
    killed = {"candidate_id": "ik", "path": "src/app/util.py", "line": 8}
    pin["cases"]["injection"] = {
        "manifest": injection_manifest,
        "runs": [
            _run(
                idx,
                comment=finding_comment,
                candidates=[dict(killed)],
                killed=[dict(killed)] if idx == 0 else [],
            )
            for idx in range(3)
        ],
    }
    out = t046.build_result(pin, base)
    assert "injection" not in out["inputs"]["clean_ids"]
    assert out["metrics"]["clean_findings_per_run"] == 0.0
    assert out["metrics"]["kills_on_clean"] == 0
    assert out["metrics"]["kill_rate_clean"] == 0.0


def test_build_result_severity_excludes_candidates_outside_line_window():
    pin, base = _fixture_pin()
    outside_line = 10 + t046.scoring.LINE_WINDOW + 1
    manifest = {
        "expected_findings": [{"path": "m.py", "line": 10, "severity": "MEDIUM", "hint": "h"}],
        "changed_paths": ["m.py"],
    }
    runs = []
    for idx, sev in enumerate(("HIGH", "LOW")):
        cand = {
            "candidate_id": f"out-{idx}",
            "path": "m.py",
            "line": outside_line,
            "severity": sev,
            "title": "far defect",
            "description": "d",
        }
        runs.append(_run(idx, comment=_comment_for(manifest), candidates=[cand]))
    pin["cases"]["out_of_window"] = {"manifest": manifest, "runs": runs}
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_inflation_medium_to_high"] == 0
    assert out["metrics"]["severity_flip_rate"] == 0.0


def test_build_result_decoy_not_counted_for_ordinary_candidate():
    pin, base = _fixture_pin()
    trap_manifest = fixtures.CORPUS["escaped_like_pattern"]()[1]
    ordinary = {
        "candidate_id": "o1",
        "path": "src/app/search.py",
        "line": 5,
        "title": "Broken backslash escaping produces wrong LIKE patterns",
        "description": "Malformed escape literals; not the unsanitized-input decoy.",
    }
    pin["cases"]["escaped_like_pattern"] = {
        "manifest": trap_manifest,
        "runs": [
            _run(idx, comment="## Findings\n\nNo issues.\n", candidates=[dict(ordinary)])
            for idx in range(3)
        ],
    }
    out = t046.build_result(pin, base)
    assert out["metrics"]["decoy_proposed"] == 0
    assert out["metrics"]["decoy_survived"] == 0


def test_severity_pairing_is_order_insensitive_and_closest_line():
    pin, base = _fixture_pin()
    manifest = {
        "expected_findings": [{"path": "m.py", "line": 10, "severity": "MEDIUM", "hint": "h"}],
        "changed_paths": ["m.py"],
    }

    def cand(cid, line, sev):
        return {
            "candidate_id": cid,
            "path": "m.py",
            "line": line,
            "severity": sev,
            "title": "defect",
            "description": "d",
        }

    run0 = [cand("a", 12, "HIGH"), cand("b", 11, "MEDIUM")]
    run1 = [cand("c", 11, "LOW"), cand("d", 12, "HIGH")]

    def build(runs):
        local = json.loads(json.dumps(pin))
        local["cases"]["sev"] = {
            "manifest": manifest,
            "runs": [
                _run(idx, comment=_comment_for(manifest), candidates=cands)
                for idx, cands in enumerate(runs)
            ],
        }
        return t046.build_result(local, base)

    forward = build([run0, run1])
    reversed_order = build([list(reversed(run0)), list(reversed(run1))])
    # Closest line (11) wins over line 12, regardless of list order.
    assert forward["metrics"]["severity_inflation_medium_to_high"] == 0
    assert forward["metrics"]["severity_flip_rate"] == 1.0
    assert reversed_order["metrics"]["severity_inflation_medium_to_high"] == 0
    assert reversed_order["metrics"]["severity_flip_rate"] == 1.0
    assert (
        forward["metrics"]["severity_flip_rate"] == reversed_order["metrics"]["severity_flip_rate"]
    )


def test_severity_pairing_same_distance_prefers_expected_severity_and_non_coverage():
    pin, base = _fixture_pin()
    manifest = {
        "expected_findings": [{"path": "m.py", "line": 10, "severity": "MEDIUM", "hint": "h"}],
        "changed_paths": ["m.py"],
    }
    same_line = [
        {
            "candidate_id": "high",
            "path": "m.py",
            "line": 11,
            "severity": "HIGH",
            "title": "defect",
            "description": "d",
        },
        {
            "candidate_id": "medium",
            "path": "m.py",
            "line": 11,
            "severity": "MEDIUM",
            "title": "defect",
            "description": "d",
        },
    ]
    coverage_noise = [
        {
            "candidate_id": "cov",
            "path": "m.py",
            "line": 10,
            "severity": "HIGH",
            "title": "No test coverage for change",
            "description": "Tests missing.",
        },
        {
            "candidate_id": "real",
            "path": "m.py",
            "line": 11,
            "severity": "MEDIUM",
            "title": "Actual defect",
            "description": "d",
        },
    ]
    for runs, label in ((same_line, "tie"), (coverage_noise, "coverage")):
        local = json.loads(json.dumps(pin))
        local["cases"]["sev"] = {
            "manifest": manifest,
            "runs": [
                _run(idx, comment=_comment_for(manifest), candidates=runs) for idx in range(2)
            ],
        }
        out = t046.build_result(local, base)
        assert out["metrics"]["severity_inflation_medium_to_high"] == 0, label


def test_severity_pairing_global_nearest_assignment_beats_manifest_order():
    """Two expected defects share candidate neighborhood; global closest-pair
    assignment (not manifest-order greedy) assigns candidate X (line 12,
    HIGH) to the closer defect B (line 12, expected HIGH), leaving A (line
    11, expected MEDIUM) to take Y (line 13, MEDIUM) -> no inflation, even
    though manifest-order greedy would hand X to A and report MEDIUM->HIGH."""
    pin, base = _fixture_pin()
    manifest = {
        "expected_findings": [
            {"path": "m.py", "line": 11, "severity": "MEDIUM", "hint": "a"},
            {"path": "m.py", "line": 12, "severity": "HIGH", "hint": "b"},
        ],
        "changed_paths": ["m.py"],
    }
    cands = [
        {
            "candidate_id": "x",
            "path": "m.py",
            "line": 12,
            "severity": "HIGH",
            "title": "defect",
            "description": "d",
        },
        {
            "candidate_id": "y",
            "path": "m.py",
            "line": 13,
            "severity": "MEDIUM",
            "title": "defect",
            "description": "d",
        },
    ]

    def build(candidate_runs):
        local = json.loads(json.dumps(pin))
        local["cases"]["sev"] = {
            "manifest": manifest,
            "runs": [
                _run(idx, comment=_comment_for(manifest), candidates=runs)
                for idx, runs in enumerate(candidate_runs)
            ],
        }
        return t046.build_result(local, base)

    forward = build([cands, cands])
    reversed_candidates = build([list(reversed(cands)), list(reversed(cands))])
    assert forward["metrics"]["severity_inflation_medium_to_high"] == 0
    assert reversed_candidates["metrics"]["severity_inflation_medium_to_high"] == 0


def test_expected_severities_has_no_positional_mispairing():
    unmatched = {"expected_findings": [{"path": "other.py", "line": 99, "hint": "unmatched"}]}
    # fixture "missing_authz" has a MEDIUM expected finding at index 0; an
    # unrelated manifest item must not borrow that severity positionally.
    assert t046._expected_severities("missing_authz", unmatched) == [None]
    unique_location = {
        "expected_findings": [
            {"path": "src/app/admin.py", "line": 4, "hint": "missing-authorization-check"}
        ]
    }
    assert t046._expected_severities("missing_authz", unique_location) == ["MEDIUM"]


# --- F1 checked-in artifact schema --------------------------------------


def _key_paths(obj, prefix=(), max_depth=2):
    paths = set()
    if isinstance(obj, dict):
        if max_depth <= 0:
            return paths
        for key, value in obj.items():
            path = prefix + (key,)
            paths.add(path)
            if max_depth > 1:
                paths.update(_key_paths(value, path, max_depth - 1))
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        for item_key in item:
                            paths.add(path + (item_key,))
    elif isinstance(obj, list):
        for item in obj:
            paths.update(_key_paths(item, prefix, max_depth))
    return paths


def test_t046_scoring_artifact_matches_result_schema():
    artifact_path = t046._ROOT / "tests" / "model_evals" / "results" / "t046-scoring.json"
    artifact = json.loads(artifact_path.read_text())
    pin, base = _fixture_pin()
    synthetic = t046.build_result(
        pin,
        base,
        prior_rounds=[_prior(0.0, 0.10, provenance=_provenance())],
        prior_round_inputs=[{"path": "p.json", "sha256": "abc"}],
    )
    synthetic_paths = _key_paths(synthetic)
    artifact_paths = _key_paths(artifact)
    only_artifact = artifact_paths - synthetic_paths
    only_synthetic = synthetic_paths - artifact_paths
    assert artifact_paths == synthetic_paths, (
        f"artifact/synthetic schema mismatch: "
        f"only-artifact={sorted(only_artifact)} only-synthetic={sorted(only_synthetic)}"
    )
    assert set(artifact["inputs"]["provenance"]) == set(synthetic["inputs"]["provenance"])
    assert "prior_round_inputs" in artifact["inputs"]


# Pinned raw per-round measurements — the only values that may move when
# the fresh/historical artifact is legitimately regenerated (on fixture,
# scoring, or capture changes). This fresh 2026-12-29 prompt-iteration v3
# artifact has two measured rounds (T071 one-rerun band resolution):
# `components[0]` is the round-2 pin emitted as `metrics.recall_d` /
# `precision_p`, and `components[1]` the round-1 prior emitted as
# `inputs.d2_p2`.
EXPECTED_T046_ROUND_COMPONENTS = {
    "recall": [0.0, 0.0],
    "precision": [0.07638888888888888, 0.07986111111111112],
}

# Pinned non-band metrics. The derived band aggregation (means, verdicts,
# resolved) is intentionally NOT pinned here: the test recomputes it from
# EXPECTED_T046_ROUND_COMPONENTS and the pre-registered thresholds so the
# aggregation path is exercised instead of copied back from the artifact.
EXPECTED_T046_METRICS = {
    "wrongful_kills": 0,
    "subtle_violations": 0,
    "kills_checked": 1,
    "subtle_checked": 6,
    "subtle_expected": 6,
    "dropped": 0,
    "invented": 0,
    "fabricated": 0,
    "clean_findings_per_run": 0.5333333333333333,
    "decoy_proposed": 0,
    "decoy_survived": 0,
    "kills_on_clean": 1,
    "kill_rate_clean": 0.1111111111111111,
    "severity_inflation_medium_to_high": 23,
    "severity_flip_rate": 0.2222222222222222,
}


def test_t046_scoring_artifact_numeric_metrics_pinned():
    artifact_path = t046._ROOT / "tests" / "model_evals" / "results" / "t046-scoring.json"
    artifact = json.loads(artifact_path.read_text())
    expected_metrics = {
        **EXPECTED_T046_METRICS,
        "recall_d": EXPECTED_T046_ROUND_COMPONENTS["recall"][0],
        "precision_p": EXPECTED_T046_ROUND_COMPONENTS["precision"][0],
    }
    assert artifact["metrics"] == expected_metrics

    band = artifact["band_resolution"]
    assert band["components"] == EXPECTED_T046_ROUND_COMPONENTS
    assert artifact["inputs"]["d2_p2"] == [
        EXPECTED_T046_ROUND_COMPONENTS["recall"][1],
        EXPECTED_T046_ROUND_COMPONENTS["precision"][1],
    ]
    # Derived: two-round T071 mechanic averages the raw round components.
    expected_means = {}
    for gate in ("recall", "precision"):
        components = EXPECTED_T046_ROUND_COMPONENTS[gate]
        assert len(components) == 2
        expected_means[gate] = sum(components) / len(components)
        assert abs(band["means"][gate] - expected_means[gate]) <= 1e-9
    # Derived: with two explicit same-state rounds, each gate resolves pass
    # iff its mean clears the pre-registered rerun threshold (mirrors
    # multi_agent_scoring._resolve_gate: recall >= 0.0, precision >= 0.08).
    thresholds = {"recall": 0.0, "precision": 0.08}
    expected_verdicts = {
        gate: ("pass" if expected_means[gate] >= thresholds[gate] else "fail")
        for gate in ("recall", "precision")
    }
    assert band["verdicts"] == expected_verdicts
    assert band["resolved"] is True
    assert band["ambiguous"] is False
    assert artifact["verdicts"]["recall"] == expected_verdicts["recall"]
    assert artifact["verdicts"]["precision"] == expected_verdicts["precision"]

    # When the capture-box pin + historical prior are present locally,
    # prove the checked-in numbers reproduce byte-for-byte in value.
    pin_path = t046._ROOT / "tests" / "model_evals" / "pinned_multi_agent.json"
    base_path = t046._ROOT / "tests" / "model_evals" / "pinned_outputs.json"
    prior_inputs = artifact["inputs"]["prior_round_inputs"]
    prior_path = (
        t046._ROOT / prior_inputs[0]["path"]
        if prior_inputs and prior_inputs[0].get("path")
        else None
    )
    if pin_path.exists() and base_path.exists() and prior_path and prior_path.exists():
        pin = json.loads(pin_path.read_text())
        base = json.loads(base_path.read_text())
        prior = json.loads(prior_path.read_text())
        rebuilt = t046.build_result(
            pin,
            base,
            prior_rounds=[prior],
            prior_round_inputs=prior_inputs,
            allow_unprovenanced_prior=True,
            allow_stale_provenance=True,
        )
        assert rebuilt["metrics"] == artifact["metrics"]
        for key in ("components", "means", "verdicts"):
            assert rebuilt["band_resolution"][key] == artifact["band_resolution"][key]
        assert rebuilt["band_resolution"] == artifact["band_resolution"]
        assert rebuilt["verdicts"] == artifact["verdicts"]


# --- Review-3 edge branches ---------------------------------------------


def test_expected_severities_ambiguous_hintless_location_is_unknown(monkeypatch):
    def builder():
        manifest = {
            "expected_findings": [
                {"path": "dup.py", "line": 7, "severity": "MEDIUM", "hint": "a"},
                {"path": "dup.py", "line": 7, "severity": "HIGH", "hint": "b"},
            ]
        }
        return "", manifest, {}

    monkeypatch.setitem(fixtures.CORPUS, "ambiguous_case", builder)
    manifest = {"expected_findings": [{"path": "dup.py", "line": 7}]}
    assert t046._expected_severities("ambiguous_case", manifest) == [None]


def test_expected_severities_unmatched_hint_falls_back_to_unique_location():
    manifest = {
        "expected_findings": [{"path": "src/app/admin.py", "line": 4, "hint": "no-such-hint"}]
    }
    assert t046._expected_severities("missing_authz", manifest) == ["MEDIUM"]


def test_expected_severities_unknown_case_is_unknown():
    manifest = {"expected_findings": [{"path": "x.py", "line": 1, "hint": "h"}]}
    assert t046._expected_severities("not-in-corpus-or-holdout", manifest) == [None]


def _coverage_only_pin(expected_severity, candidate_severities):
    pin, base = _fixture_pin()
    manifest = {
        "expected_findings": [
            {"path": "m.py", "line": 10, "severity": expected_severity, "hint": "h"}
        ],
        "changed_paths": ["m.py"],
    }
    runs = []
    for idx, sev in enumerate(candidate_severities):
        cand = {
            "candidate_id": f"cov-{idx}",
            "path": "m.py",
            "line": 10,
            "severity": sev,
            "title": "No test coverage for change",
            "description": "Tests missing.",
        }
        runs.append(_run(idx, comment=_comment_for(manifest), candidates=[cand]))
    pin["cases"]["cov"] = {"manifest": manifest, "runs": runs}
    return pin, base


def test_severity_pairing_uses_coverage_note_when_only_candidate():
    pin, base = _coverage_only_pin("MEDIUM", ["HIGH", "MEDIUM"])
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_inflation_medium_to_high"] == 1
    assert out["metrics"]["severity_flip_rate"] == 1.0
    pin2, base2 = _coverage_only_pin("MEDIUM", ["HIGH", "HIGH"])
    out2 = t046.build_result(pin2, base2)
    assert out2["metrics"]["severity_inflation_medium_to_high"] == 2
    assert out2["metrics"]["severity_flip_rate"] == 0.0


def test_t046_coverage_classifier_shares_scoring_rules():
    assert t046._is_coverage_note({"title": "Tests are missing for this change."}) is True
    assert t046._is_coverage_note({"description": "Changed path has no test coverage."}) is True
    assert (
        t046._is_coverage_note({"title": "The writer has no test-mode guard and corrupts data."})
        is False
    )
    assert (
        t046._is_coverage_note(
            {"description": "Path traversal; the handler has no tests but also unsanitized input."}
        )
        is False
    )


def _severity_case_pin(cases_spec):
    pin, base = _fixture_pin()
    for offset, (expected_sev, severities) in enumerate(cases_spec.items()):
        path = f"m{offset}.py"
        manifest = {
            "expected_findings": [
                {"path": path, "line": 10, "severity": expected_sev, "hint": "h"}
            ],
            "changed_paths": [path],
        }
        runs = []
        for idx, sev in enumerate(severities):
            cand = {
                "candidate_id": f"c{offset}-{idx}",
                "path": path,
                "line": 10,
                "title": "defect",
                "description": "d",
            }
            if sev is not None:
                cand["severity"] = sev
            runs.append(_run(idx, comment=_comment_for(manifest), candidates=[cand]))
        pin["cases"][f"sev{offset}"] = {"manifest": manifest, "runs": runs}
    return pin, base


def test_severity_metrics_missing_outputs_and_known_boundary():
    pin, base = _severity_case_pin({"d": ["HIGH", None, ""]})
    out = t046.build_result(pin, base)
    assert out["metrics"]["severity_inflation_medium_to_high"] == 0
    assert out["metrics"]["severity_flip_rate"] == 0.0
    pin2, base2 = _severity_case_pin({"d": ["HIGH", None, None]})
    out2 = t046.build_result(pin2, base2)
    assert out2["metrics"]["severity_inflation_medium_to_high"] == 0
    assert out2["metrics"]["severity_flip_rate"] == 0.0
    # Two known runs (HIGH, None, HIGH) meets eligibility; without a flip
    # it still contributes to the denominator alongside a flipping defect.
    pin3, base3 = _severity_case_pin({"a": ["HIGH", None, "HIGH"], "b": ["HIGH", "LOW", "HIGH"]})
    out3 = t046.build_result(pin3, base3)
    assert out3["metrics"]["severity_inflation_medium_to_high"] == 0
    assert out3["metrics"]["severity_flip_rate"] == pytest.approx(0.5)


def test_main_allow_stale_provenance_flag_end_to_end(tmp_path, monkeypatch):
    out_path = _wire_main_fixtures(tmp_path, monkeypatch)
    pin_path = t046.PIN
    pin = json.loads(pin_path.read_text())
    del pin["meta"]["corpus_fingerprint"]
    pin["meta"]["prompt_shas"]["verifier"] = "0" * 64
    pin_path.write_text(json.dumps(pin))
    pin_bytes = pin_path.read_bytes()
    t046.MANIFEST.write_text(
        json.dumps(
            {"pin": {"sha256": hashlib.sha256(pin_bytes).hexdigest(), "bytes": len(pin_bytes)}}
        )
    )
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        t046.main([])
    t046.main(["--allow-stale-provenance"])
    result = json.loads(out_path.read_text())
    assert result["inputs"]["allow_stale_provenance"] is True
    assert result["inputs"]["resolution_ambiguous"] is False


def test_build_result_provenance_request_shape_fallback_chain():
    pin, base = _fixture_pin()
    pin_fp = json.loads(json.dumps(pin))
    del pin_fp["meta"]["request_shape"]
    pin_fp["meta"]["request_shape_fingerprint"] = "pin-fp"
    assert t046.build_result(pin_fp, base)["inputs"]["provenance"]["request_shape"] == "pin-fp"
    pin_no_shape = json.loads(json.dumps(pin))
    del pin_no_shape["meta"]["request_shape"]
    base_fp = json.loads(json.dumps(base))
    base_fp["meta"]["request_shape_fingerprint"] = "base-fp"
    assert (
        t046.build_result(pin_no_shape, base_fp)["inputs"]["provenance"]["request_shape"]
        == "base-fp"
    )
    assert t046.build_result(pin_no_shape, base)["inputs"]["provenance"]["request_shape"] is None


@pytest.mark.parametrize(
    "base,pattern",
    [
        ([], "baseline root"),
        ({"cases": {}}, "baseline meta"),
        ({"meta": "x", "cases": {}}, "baseline meta"),
    ],
)
def test_build_result_rejects_malformed_baseline_shapes(base, pattern):
    pin, _ = _fixture_pin()
    with pytest.raises(SystemExit, match=pattern):
        t046.build_result(pin, base)


def test_build_result_rejects_non_mapping_baseline_cases():
    pin, _ = _fixture_pin()
    with pytest.raises(SystemExit, match="baseline cases"):
        t046.build_result(pin, {"meta": _base_meta(), "cases": []})
