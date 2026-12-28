"""Unit tests for the out-of-band t046 exit-report generator (offline).

Covers F3 (deterministic band resolution from explicit round records, no
trust in hand-added `band_resolution` blocks) and F10 t046-side checks
(pin integrity rejection, deterministic re-score of fixture records,
multi-round / ambiguous inputs never reading pass).
"""

from __future__ import annotations

import hashlib
import json

import pytest
import t046_exit_scoring as t046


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
    pin = {"meta": {"effort": "low", "runs_per_case": 3}, "cases": cases}
    base = {"cases": {"c1": {"output": _comment_for(c1, extra=1)}}}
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
        "band_resolution": {"resolved": True, "verdict": "pass"},
    }
    weak = t046.build_result(pin, base, prior_rounds=[weak_prior])
    assert weak["verdicts"]["precision"] == "fail"
    assert weak["verdicts"]["precision"] != "pass"


def test_build_result_multi_round_and_insufficient_inputs_never_pass():
    pin, base = _fixture_pin()
    prior = {"metrics": {"recall_d": 0.0, "precision_p": 0.10}}
    out = t046.build_result(pin, base, prior_rounds=[prior])
    assert out["band_resolution"]["resolved"] is True
    assert out["band_resolution"]["verdicts"] == {"recall": "pass", "precision": "pass"}
    assert out["band_resolution"]["means"]["precision"] == pytest.approx(0.1)
    assert out["verdicts"]["precision"] == "pass"
    assert out["effort"] == "needs-mars-ruling"  # no p95 default baseline
    bad_rounds = (
        [{"metrics": {}}],
        [prior, prior],
        [{"metrics": {"recall_d": 0.0, "precision_p": float("nan")}}],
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
        "meta": {"runs_per_case": 3},
        "cases": {"c1": {"manifest": manifest, "runs": []}},
    }
    with pytest.raises(SystemExit):
        t046.build_result(empty_runs, {"cases": {}})


def test_build_result_prior_round_inputs_always_pair_with_rounds():
    pin, base = _fixture_pin()
    prior = {"metrics": {"recall_d": 0.0, "precision_p": 0.10}}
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
