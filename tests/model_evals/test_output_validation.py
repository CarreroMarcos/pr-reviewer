"""Output-validity checks for every pinned single-pass output (F6).

Validates all 24 pinned outputs through the production structural gate +
rubric prohibition checks (reusing the read-only helpers in
`test_model_evals`) and proves the reference-solution path (manifest-derived
golden output) passes validation and scores full recall. Zero-defect cases
use the production empty-findings sentinel and must score precision 1.0;
seeded cases must map each manifest expected line to a rendered new-side
anchor so the reference output cannot drift from the diff text.
"""

from __future__ import annotations

import fixtures
import pytest
import scoring
import test_model_evals as tme
from test_corpus_registry import _post_image_lines

_PINNED_CASE_IDS = sorted(tme._pinned()["cases"])

# Code anchors for cases with ground-truth findings: spec-derived cases carry
# their anchor in `fixtures._*_SPECS` (the builder works through
# `_seed_builder`/`_trap_builder`); `representative` is hand-written and is
# verified here against its rendered new-side line.
_ANCHORS: dict[str, str] = {
    spec["id"]: spec["anchor"]
    for spec in (
        *fixtures._SEED_SPECS,
        *fixtures._GAP_SPECS,
        *fixtures._SUBTLE_SPECS,
        *fixtures._TRAP_SPECS,
    )
}
_ANCHORS["representative"] = "SELECT * FROM users"


def _reference_comment(expected: list[dict]) -> str:
    if not expected:
        findings_body = scoring.FINDINGS_SENTINEL
    else:
        findings_body = "\n".join(
            f"- [{item['severity']}] `{item['path']}:{item['line']}` — "
            "Reference finding. Fix: apply the stated fix."
            for item in expected
        )
    return "\n".join(
        [
            "## Summary",
            "Reference solution for the fixture.",
            "",
            "## Findings",
            findings_body,
            "",
            "## Risk Notes",
            "None.",
        ]
    )


@pytest.mark.parametrize("case_id", _PINNED_CASE_IDS)
def test_pinned_outputs_pass_production_validation_and_prohibitions(case_id):
    output = tme._case_output(case_id)
    assert output.strip(), f"{case_id}: pinned output is empty"
    tme._assemble_valid(output)
    tme._assert_prohibited_absent(output)


@pytest.mark.parametrize("case_id", sorted(fixtures.CORPUS))
def test_reference_solutions_pass_validation_and_score_full_recall(case_id):
    diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
    expected = manifest.get("expected_findings", [])
    reference = _reference_comment(expected)
    tme._assemble_valid(reference)
    tme._assert_prohibited_absent(reference)
    metrics = scoring.score_output(case_id, reference, manifest)
    assert (metrics.unparsable, metrics.path_only) == (0, 0)
    if not expected:
        assert (metrics.hits, metrics.expected_total, metrics.missed) == (0, 0, 0)
        assert (metrics.findings_count, metrics.fabricated, metrics.unlabeled) == (0, 0, 0)
        assert (metrics.recall, metrics.precision) == (1.0, 1.0)
        return
    anchor = _ANCHORS[case_id]
    assert anchor
    for item in expected:
        post_lines = _post_image_lines(diff_text, item["path"])
        rendered = post_lines.get(item["line"])
        assert rendered is not None, f"{case_id}: expected line {item['line']} not rendered"
        assert anchor in rendered, (
            f"{case_id}: expected line {item['line']} lacks anchor {anchor!r}: {rendered!r}"
        )
    assert (metrics.hits, metrics.recall, metrics.fabricated) == (len(expected), 1.0, 0)
