"""Pin provenance + prompt vetting record + capture-artifact hygiene (F4/F8/F9).

Binds the durable manifest pointer (`results/multi-pin-manifest.json`) and
the prompt vetting record (`prompt_vetting_record.json`) to the in-repo
prompt registry constants (`fixtures._PROMPT_SHAS`). Per caveat N6 this
compares in-repo constants only — live prompt-byte drift remains guarded by
`test_corpus_registry.py::test_trap_prompts_undegraded`, so a prompt edit
fails there (forcing re-vet) without duplicating a live-bytes red test here.
"""

from __future__ import annotations

import json
from pathlib import Path

import fixtures

EVAL_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = EVAL_DIR / "results" / "multi-pin-manifest.json"
VETTING_RECORD_PATH = EVAL_DIR / "prompt_vetting_record.json"
GITIGNORE_PATH = EVAL_DIR.parent.parent / ".gitignore"

SOURCE_PIN_SHA256 = "3a0c5a5ea4a38d1617d44043800ce63eb792026282d97c727dc6e85ea43f30a9"


def _manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _vetting_record() -> dict:
    return json.loads(VETTING_RECORD_PATH.read_text(encoding="utf-8"))


def test_vetting_record_binds_prompt_registry():
    """Vetting record pins the r7 source pin and the canonical prompt SHAs;
    every frozen trap's vetting snapshot equals the same registry values."""
    record = _vetting_record()
    assert record["source_pin_file"] == "multi-run-20260929-t073-r7-pin.json"
    assert record["source_pin_sha256"] == SOURCE_PIN_SHA256
    assert record["bound_prompts"] == fixtures._PROMPT_SHAS
    assert set(record["bound_prompts"]) == {
        "specialist_correctness",
        "specialist_security",
        "specialist_tests",
        "verifier",
        "synthesizer",
    }
    assert record["source_pin_meta_key_map"] == {
        "specialist_correctness": "correctness",
        "specialist_security": "security",
        "specialist_tests": "tests",
        "verifier": "verifier",
        "synthesizer": "synthesizer",
    }
    for case_id in fixtures.TRAP_IDS:
        assert fixtures.TRAP_VETTING[case_id]["prompts"] == record["bound_prompts"]


def test_manifest_pin_provenance_matches_vetting_record():
    """Manifest pointer integrity: pin sha256 equals the vetting record's
    source pin sha (r7), corpus/case counts match CORPUS, and the
    structured `kill_gate_ruling` fields pin the 2026-12-27 supersession
    of the old capture-dependent kills_checked claim (caveat N5)."""
    manifest = _manifest()
    record = _vetting_record()
    pin = manifest["pin"]
    assert manifest["tracked"] is False
    assert manifest["fixtures_commit"] == "8b11b53"
    assert pin["sha256"] == record["source_pin_sha256"] == SOURCE_PIN_SHA256
    assert len(pin["sha256"]) == 64
    assert isinstance(pin["bytes"], int) and pin["bytes"] > 0
    first_invocation = manifest["meta_invocations"][0]
    assert set(first_invocation["cases"]) == set(fixtures.CORPUS)
    assert len(first_invocation["cases"]) == len(fixtures.CORPUS)
    assert first_invocation["runs_per_case"] == 3
    assert pin["runs_total"] == len(fixtures.CORPUS) * 3
    ruling = manifest["kill_gate_ruling"]
    assert ruling == {
        "ruled_at": "2026-12-27",
        "ruling": "eval-harness-fixes ruling 3",
        "kills_checked_min": 3,
        "full_subtle_coverage_required": True,
        "r7_status": "inconclusive-pending-new-prompt-re-vet",
    }
    assert manifest["note"].strip()


def test_manifest_reproduction_commands_are_eval_free():
    """Reproduction recipes avoid `eval "$(aws configure export-credentials)"`
    shell interpolation and use an explicit profile placeholder; only
    authorized operators run captures."""
    manifest = _manifest()
    passes = manifest["reproduction"]
    assert set(passes) == {"full_corpus_pass", "topup_pass"}
    for name in sorted(passes):
        command = passes[name]["command"]
        assert "eval " not in command, f"{name}: contains eval"
        assert "$(" not in command, f"{name}: contains command substitution"
        assert "export-credentials" not in command, f"{name}: exports creds via shell"
        assert "AWS_PROFILE=<capture-profile>" in command
        assert "capture_multi_agent.py" in command
    policy = manifest["capture_authorization"].lower()
    assert "authorized" in policy
    assert "ci" in policy


def test_gitignore_durably_covers_capture_artifacts():
    """Raw multi-agent pin + checkpoints are durable-gitignored, not only
    excluded via a local `.git/info/exclude`."""
    lines = {
        line.strip()
        for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "/tests/model_evals/pinned_multi_agent.json" in lines
    assert "/tests/model_evals/results/multi-checkpoint.json" in lines
    assert "*.checkpoint.json" in lines
