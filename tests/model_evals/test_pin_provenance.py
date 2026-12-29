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
import re
from pathlib import Path

import fixtures
import pytest

EVAL_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = EVAL_DIR / "results" / "multi-pin-manifest.json"
VETTING_RECORD_PATH = EVAL_DIR / "prompt_vetting_record.json"
GITIGNORE_PATH = EVAL_DIR.parent.parent / ".gitignore"

SOURCE_PIN_SHA256 = "e677894d8a0c21bcc3abe4f19eb340de6eff113924fd63a446a439b97463fec2"
_FANOUT_PROMPT_FILES = {
    "specialist_correctness": "specialist_correctness.md",
    "specialist_security": "specialist_security.md",
    "specialist_tests": "specialist_tests.md",
    "verifier": "verifier.md",
    "synthesizer": "synthesizer.md",
}
_EVAL_COMMAND_TOKEN_RE = re.compile(r"(?:^|[;&|\n])\s*eval(?:\s|$)", re.MULTILINE)
_PROFILE_PLACEHOLDER = "AWS_PROFILE=<capture-profile>"


def _assert_capture_command_safe(command: str, *, script: str) -> None:
    assert not _EVAL_COMMAND_TOKEN_RE.search(command), f"contains eval command token: {command!r}"
    assert "$(" not in command, "contains $( command substitution"
    assert "`" not in command, "contains backtick command substitution"
    assert "export-credentials" not in command, "exports creds via shell"
    assert _PROFILE_PLACEHOLDER in command, "missing explicit profile placeholder"
    assert script in command, f"missing expected capture script {script!r}"
    if script.endswith("capture.py"):
        assert "capture_multi_agent.py" not in command, "control command names multi-agent script"


def _assert_capture_policy(policy: str) -> None:
    assert re.search(r"\bauthorized operators\b", policy), "missing authorized-operators wording"
    assert re.search(r"\bCI never runs captures\b", policy), "missing word-boundary CI policy"
    assert re.search(r"\bcontributors must not\b", policy), "missing contributors-must-not wording"


def _manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _vetting_record() -> dict:
    return json.loads(VETTING_RECORD_PATH.read_text(encoding="utf-8"))


def test_vetting_record_binds_prompt_registry():
    """Vetting record pins the fresh 2026-12-29 source pin and the canonical
    prompt SHAs; every frozen trap's vetting snapshot equals the same
    registry values."""
    record = _vetting_record()
    assert record["source_pin_file"] == "pinned_multi_agent.json"
    assert record["source_pin_sha256"] == SOURCE_PIN_SHA256
    assert "2026-12-29" in record["note"]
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


def test_fanout_prompts_declare_prompt_version():
    """Every fan-out prompt carries its own non-empty `prompt_version:`
    header (new-eval prep; the single-pass system prompt stays v3)."""
    prompts_dir = EVAL_DIR.parent.parent / "prompts"
    for key, filename in _FANOUT_PROMPT_FILES.items():
        text = (prompts_dir / filename).read_text(encoding="utf-8")
        match = re.search(r"^`?prompt_version:\s*([^\s`]*)`?\s*$", text, re.MULTILINE)
        assert match is not None, f"{key}: {filename} missing prompt_version header"
        version = match.group(1)
        assert version, f"{key}: {filename} has empty prompt_version"
        assert re.fullmatch(r"v\d+", version), (
            f"{key}: {filename} prompt_version {version!r} is not a vN version"
        )


def test_manifest_pin_provenance_matches_vetting_record():
    """Manifest pointer integrity: pin sha256 equals the vetting record's
    source pin sha (fresh 2026-12-29 capture), corpus/case counts match
    CORPUS, invocation provenance matches the bound prompts, and the
    structured `kill_gate_ruling` fields pin the 2026-12-27 supersession
    of the old capture-dependent kills_checked claim (caveat N5)."""
    manifest = _manifest()
    record = _vetting_record()
    pin = manifest["pin"]
    assert manifest["tracked"] is False
    assert manifest["fixtures_commit"] == "0c05f4a"
    assert "0c05f4a" in manifest["pre_registration"]
    assert "non-inferiority" in manifest["pre_registration"]
    assert pin["sha256"] == record["source_pin_sha256"] == SOURCE_PIN_SHA256
    assert len(pin["sha256"]) == 64
    assert isinstance(pin["bytes"], int) and pin["bytes"] > 0
    assert pin["runs_errored"] == 0
    assert pin["prior_record"]["sha256"] == (
        "3a0c5a5ea4a38d1617d44043800ce63eb792026282d97c727dc6e85ea43f30a9"
    )
    assert pin["prior_record"]["bytes"] == 4687988
    invocations = manifest["meta_invocations"]
    assert len(invocations) == 1
    corpus_ids = set(fixtures.CORPUS)
    expected_runs_per_case = dict.fromkeys(fixtures.CORPUS, 0)
    covered_cases: set[str] = set()
    for invocation in invocations:
        cases = invocation["cases"]
        assert cases
        assert set(cases) == corpus_ids
        assert set(cases).isdisjoint(fixtures.HOLDOUT)
        assert invocation["runs_per_case"] == 3
        assert invocation["runs_completed"] == len(cases) * invocation["runs_per_case"]
        covered_cases.update(cases)
        for case_id in cases:
            expected_runs_per_case[case_id] = max(
                expected_runs_per_case[case_id], invocation["runs_per_case"]
            )
        assert invocation["effort"] == "low"
        assert invocation["model"] == "deepseek-v4.1-flash"
        assert invocation["read_timeout_s"] == 240
        assert invocation["max_tokens"] == 32768
        assert invocation["temperature"] == 0.2
        assert invocation["prompt_shas"] == record["bound_prompts"] == fixtures._PROMPT_SHAS
        assert len(invocation["corpus_fingerprint"]) == 64
        assert len(invocation["request_shape_fingerprint"]) == 64
    # Every CORPUS case is covered at 3 runs and the pin total equals the
    # sum of expected final runs per case.
    assert covered_cases == corpus_ids
    assert all(count == 3 for count in expected_runs_per_case.values())
    assert pin["runs_total"] == sum(expected_runs_per_case.values())
    assert pin["runs_total"] == len(fixtures.CORPUS) * 3
    ruling = manifest["kill_gate_ruling"]
    assert ruling == {
        "ruled_at": "2026-12-27",
        "ruling": "eval-harness-fixes ruling 3",
        "kills_checked_min": 3,
        "full_subtle_coverage_required": True,
        "r7_status": "inconclusive-pending-new-prompt-re-vet",
    }
    note = manifest["note"]
    assert note.strip()
    assert "precision fail" in note
    assert "needs-mars-ruling" in note
    assert "inconclusive" in note


def test_fresh_arms_share_provenance_fields():
    """Fresh both-arms provenance: the single-pass control pin meta and the
    multi-agent invocation pinned in the manifest must agree on the shared
    model/config fields (`corpus_fingerprint`, model, timeout, max_tokens,
    temperature); their per-arm `request_shape_fingerprint` values are
    valid 64-hex hashes and differ (the request shapes differ); the control
    prompt binding matches the live system prompt on disk."""
    import hashlib

    manifest = _manifest()
    record = _vetting_record()
    control = json.loads((EVAL_DIR / "pinned_outputs.json").read_text(encoding="utf-8"))["meta"]
    invocation = manifest["meta_invocations"][0]

    for field in ("corpus_fingerprint", "model", "read_timeout_s", "max_tokens", "temperature"):
        assert control[field] == invocation[field], (
            f"fresh arms disagree on {field}: single-pass={control[field]!r} "
            f"multi-agent={invocation[field]!r}"
        )
    assert control["floors_passed"] is True
    assert invocation["prompt_shas"] == record["bound_prompts"] == fixtures._PROMPT_SHAS

    control_shape = control["request_shape_fingerprint"]
    multi_shape = invocation["request_shape_fingerprint"]
    for label, value in (
        ("single-pass", control_shape),
        ("multi-agent", multi_shape),
    ):
        assert isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), (
            f"{label} request_shape_fingerprint is not a 64-char hex hash: {value!r}"
        )
    assert control_shape != multi_shape, "arms are expected to differ on request shape"

    system_prompt = EVAL_DIR.parent.parent / "prompts" / "system_prompt.md"
    assert control["prompt_version"] == "v3"
    assert control["prompt_sha256"] == hashlib.sha256(system_prompt.read_bytes()).hexdigest()


def test_manifest_reproduction_commands_are_eval_free():
    """Reproduction recipes avoid `eval "$(aws configure export-credentials)"`
    shell interpolation and use an explicit profile placeholder; only
    authorized operators run captures. Both fresh arms are covered."""
    manifest = _manifest()
    passes = manifest["reproduction"]
    assert set(passes) == {"full_corpus_pass", "single_pass_control"}
    _assert_capture_command_safe(
        passes["full_corpus_pass"]["command"], script="capture_multi_agent.py"
    )
    _assert_capture_command_safe(
        passes["single_pass_control"]["command"], script="tests/model_evals/capture.py"
    )
    control = passes["single_pass_control"]
    assert control["cases"] == len(fixtures.CORPUS)
    assert control["errored"] == 0
    assert control["floors_passed"] is True
    assert control["model"] == "deepseek-v4.1-flash"
    assert _assert_capture_policy(manifest["capture_authorization"]) is None


def test_capture_safety_and_policy_checks_reject_unsafe_variants():
    """The strengthened command/policy guards reject shell-eval, command
    substitution, missing profile placeholders, and weak CI wording."""
    bad_commands = (
        'eval "$(aws configure export-credentials --format env)" && '
        "uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "true; eval uv run --frozen python tests/model_evals/capture_multi_agent.py",
        " eval uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "\teval uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "\n  eval uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "true\n eval uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "AWS_PROFILE=<capture-profile> uv run --frozen python "
        "tests/model_evals/capture_multi_agent.py $(aws configure export-credentials)",
        "AWS_PROFILE=<capture-profile> uv run --frozen python "
        "tests/model_evals/capture_multi_agent.py `aws configure export-credentials`",
        "AWS_PROFILE=real-profile uv run --frozen python tests/model_evals/capture_multi_agent.py",
        "AWS_PROFILE=<capture-profile> uv run --frozen python "
        "tests/model_evals/capture_multi_agent.py && aws configure export-credentials",
    )
    for command in bad_commands:
        with pytest.raises(AssertionError):
            _assert_capture_command_safe(command, script="capture_multi_agent.py")
    # A control command must not also name the multi-agent capture script
    # (the single-pass arm and treatment arm are distinct targets).
    with pytest.raises(AssertionError, match="control command names multi-agent script"):
        _assert_capture_command_safe(
            "AWS_PROFILE=<capture-profile> uv run --frozen python "
            "tests/model_evals/capture.py && uv run --frozen python "
            "tests/model_evals/capture_multi_agent.py",
            script="tests/model_evals/capture.py",
        )
    bad_policies = (
        # "ci" inside "official" must not satisfy the word-boundary check.
        "authorized operators only: official pipeline never runs captures; "
        "contributors must not run them",
        "authorized operators only: CI never runs captures; anyone may run them",
        "CI never runs captures; contributors must not run them",
    )
    for policy in bad_policies:
        with pytest.raises(AssertionError):
            _assert_capture_policy(policy)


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
