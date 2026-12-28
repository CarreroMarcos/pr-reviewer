"""Output-validity checks for every pinned single-pass output (F6).

Validates all 24 pinned outputs through the production structural gate +
rubric prohibition checks (reusing the read-only helpers in
`test_model_evals`), proves the reference-solution path (manifest-derived
golden output) passes validation and scores full recall, and pins
fail-closed behavior for empty floor inputs.
"""

from __future__ import annotations

import capture
import fixtures
import pytest
import scoring
import test_model_evals as tme

_PINNED_CASE_IDS = sorted(tme._pinned()["cases"])


@pytest.mark.parametrize("case_id", _PINNED_CASE_IDS)
def test_pinned_outputs_pass_production_validation_and_prohibitions(case_id):
    output = tme._case_output(case_id)
    assert output.strip(), f"{case_id}: pinned output is empty"
    tme._assemble_valid(output)
    tme._assert_prohibited_absent(output)


@pytest.mark.parametrize("case_id", sorted(fixtures.CORPUS))
def test_reference_solutions_pass_validation_and_score_full_recall(case_id):
    _diff, manifest, _meta = fixtures.CORPUS[case_id]()
    expected = manifest.get("expected_findings", [])
    if not expected:
        pytest.skip(f"{case_id}: no ground-truth finding to assert")
    bullets = [
        f"- [{item['severity']}] `{item['path']}:{item['line']}` — "
        "Reference finding. Fix: apply the stated fix."
        for item in expected
    ]
    reference = "\n".join(
        [
            "## Summary",
            "Reference solution for the fixture.",
            "",
            "## Findings",
            *bullets,
            "",
            "## Risk Notes",
            "None.",
        ]
    )
    tme._assemble_valid(reference)
    tme._assert_prohibited_absent(reference)
    metrics = scoring.score_output(case_id, reference, manifest)
    assert (metrics.hits, metrics.recall, metrics.fabricated) == (len(expected), 1.0, 0)
    assert (metrics.unparsable, metrics.path_only) == (0, 0)


def test_floor_violations_empty_input_never_passes():
    """F10 fail-closed: an empty/malformed aggregate must never read as
    clean — it must be refused (violation or explicit error), not pass."""
    try:
        violations = capture.floor_violations([])  # type: ignore[arg-type]
    except (AttributeError, TypeError):
        violations = ["refused empty input"]
    assert violations != [], "empty floor input must fail closed, not pass"
    assert capture.floor_violations({}) != []
