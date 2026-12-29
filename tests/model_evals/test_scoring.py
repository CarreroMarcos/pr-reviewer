"""Q2 scorer unit tests (offline — tiny fake outputs, never the LLM)."""

import fixtures
from scoring import (
    _is_coverage_note,
    aggregate,
    is_coverage_note,
    parse_findings,
    parse_findings_detailed,
    score_output,
)

_MANIFEST = {
    "expected_findings": [{"path": "src/app/db.py", "line": 14, "severity": "HIGH"}],
    "changed_paths": ["src/app/db.py"],
}


def _output(*finding_lines: str) -> str:
    return "\n".join(
        [
            "## Summary",
            "Fake change.",
            "",
            "## Findings",
            *finding_lines,
            "",
            "## Risk Notes",
            "None.",
        ]
    )


def test_exact_hit_with_severity_agreement() -> None:
    findings, unparsable = parse_findings(_output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."))
    assert unparsable == 0
    metrics = score_output("c", _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."), _MANIFEST)
    assert (metrics.hits, metrics.missed, metrics.fabricated) == (1, 0, 0)
    assert metrics.severity_agreement == "1/1"
    assert (metrics.recall, metrics.precision) == (1.0, 1.0)


def test_line_window_hit_and_severity_mismatch() -> None:
    metrics = score_output("c", _output("- [MEDIUM] `src/app/db.py:16` — SQLi? Fix: x."), _MANIFEST)
    assert (metrics.hits, metrics.missed) == (1, 0)
    assert metrics.severity_agreement == "0/1"


def test_miss_and_unlabeled_and_fabricated() -> None:
    output = _output(
        "- [LOW] `src/app/db.py:40` — Nit on an unrelated line. Fix: x.",
        "- [HIGH] `src/other/evil.py:1` — Off-diff finding. Fix: x.",
    )
    metrics = score_output("c", output, _MANIFEST)
    assert (metrics.hits, metrics.missed) == (0, 1)
    assert metrics.unlabeled == 1  # in-diff, not a labeled line
    assert metrics.fabricated == 1  # path outside changed paths
    assert metrics.precision == 0.0


def test_unparsable_junk_counted_not_matched() -> None:
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- just a vibe, no location here",
        "stray prose without a bullet",
    )
    findings, unparsable = parse_findings(output)
    assert len(findings) == 1
    assert unparsable == 2
    metrics = score_output("c", output, _MANIFEST)
    assert metrics.hits == 1 and metrics.unparsable == 2


def test_empty_findings_sentinel_scores_zero_precision() -> None:
    metrics = score_output("c", _output("No significant issues found."), _MANIFEST)
    assert (metrics.hits, metrics.missed, metrics.findings_count) == (0, 1, 0)
    assert metrics.precision == 0.0
    assert aggregate([metrics])["recall"] == 0.0


def test_path_only_classification_preserves_unparsable_and_miss() -> None:
    hit = score_output("c", _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."), _MANIFEST)
    assert (hit.hits, hit.path_only, hit.unparsable) == (1, 0, 0)
    path_only = score_output(
        "c", _output("- [MEDIUM] `src/app/db.py` — missing line anchor. Fix: x."), _MANIFEST
    )
    assert (path_only.hits, path_only.missed) == (0, 1)
    assert (path_only.path_only, path_only.unparsable) == (1, 1)
    bare = score_output("c", _output("- [HIGH] src/app/db.py:14 — bare anchor. Fix: x."), _MANIFEST)
    assert (bare.hits, bare.missed) == (0, 1)
    assert (bare.path_only, bare.unparsable) == (0, 1)
    for token in (
        "`os.path.join`",
        "`dict.get`",
        "`os.path`",
        "`.get`",
        "`.append`",
        "`.items`",
        "`.values`",
    ):
        ident = score_output(
            "c",
            _output(f"- [LOW] Use {token} for path joins. Fix: x."),
            _MANIFEST,
        )
        assert (ident.hits, ident.path_only, ident.unparsable) == (0, 0, 1), token
    assert aggregate([path_only])["path_only"] == 1


def test_path_only_classification_recognizes_extensionless_paths_and_dotfiles() -> None:
    for token in (
        "`Makefile`",
        "`makefile`",
        "`Dockerfile`",
        "`CODEOWNERS`",
        "`LICENSE`",
        "`.env`",
        "`.gitignore`",
        "`.env.local`",
        "`.editorconfig`",
        "`.dockerignore`",
        "`.prettierrc`",
    ):
        metrics = score_output(
            "c",
            _output(f"- [LOW] Update {token} to match the new configuration. Fix: x."),
            _MANIFEST,
        )
        assert (metrics.hits, metrics.path_only, metrics.unparsable) == (0, 1, 1), token
    for token in (
        "`os.path.join`",
        "`dict.get`",
        "`record`",
        "`license`",
        "`TypeError`",
        "`.get`",
        "`.append`",
        "`.items`",
        "`.upper`",
    ):
        metrics = score_output(
            "c",
            _output(f"- [LOW] Use {token} when handling this input. Fix: x."),
            _MANIFEST,
        )
        assert (metrics.hits, metrics.path_only, metrics.unparsable) == (0, 0, 1), token


def test_omission_note_skipped_not_unparsable() -> None:
    bullets = [f"- [HIGH] `src/app/db.py:{100 + i * 10}` — Defect {i}. Fix: x." for i in range(20)]
    plural = _output(*bullets, "Note: 2 additional findings omitted from this comment.")
    findings, unparsable = parse_findings(plural)
    assert (len(findings), unparsable) == (20, 0)
    metrics = score_output("c", plural, _MANIFEST)
    assert (metrics.unparsable, metrics.path_only) == (0, 0)
    singular = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "Note: 1 additional finding omitted from this comment.",
    )
    findings_singular, unparsable_singular = parse_findings(singular)
    assert (len(findings_singular), unparsable_singular) == (1, 0)
    ordinary = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "Note: several findings were omitted from this comment.",
    )
    findings_ordinary, unparsable_ordinary = parse_findings(ordinary)
    assert (len(findings_ordinary), unparsable_ordinary) == (1, 1)


def test_loose_locator_detected_but_strict_hit_unchanged() -> None:
    """Pinned naive_aware_datetime shape: plain `path:line` bullet is
    strict-missed but loosely detected."""
    output = _output(
        "- [MEDIUM] src/app/expiry.py:6 — naive/aware comparison raises TypeError. Fix: x."
    )
    manifest = {
        "expected_findings": [{"path": "src/app/expiry.py", "line": 6, "severity": "MEDIUM"}],
        "changed_paths": ["src/app/expiry.py"],
    }
    detailed = parse_findings_detailed(output)
    assert (len(detailed.findings), detailed.unparsable) == (0, 1)
    assert [(f.path, f.line) for f in detailed.loose_findings] == [("src/app/expiry.py", 6)]
    metrics = score_output("naive_aware_datetime", output, manifest)
    assert (metrics.hits, metrics.detected_hits) == (0, 1)
    assert (metrics.recall, metrics.recall_detected) == (0.0, 1.0)
    assert aggregate([metrics])["detected_hits"] == 1
    assert aggregate([metrics])["recall_detected"] == 1.0


def test_loose_locator_outside_window_not_detected() -> None:
    output = _output("- [MEDIUM] src/app/db.py:40 — far from the anchor. Fix: x.")
    metrics = score_output("c", output, _MANIFEST)
    assert (metrics.hits, metrics.detected_hits) == (0, 0)
    assert (metrics.recall, metrics.recall_detected) == (0.0, 0.0)


def test_loose_locator_ignores_prose_and_non_path_tokens() -> None:
    output = _output(
        "src/app/db.py:14 — prose mention without a bullet must be ignored",
        "- [LOW] Use os.path.join and see dict.get:1 — no path-like locator. Fix: x.",
    )
    detailed = parse_findings_detailed(output)
    assert detailed.loose_findings == []
    metrics = score_output("c", output, _MANIFEST)
    assert (metrics.hits, metrics.detected_hits) == (0, 0)


def test_loose_locator_does_not_alter_strict_hit() -> None:
    output = _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.")
    metrics = score_output("c", output, _MANIFEST)
    assert (metrics.hits, metrics.detected_hits) == (1, 1)
    assert (metrics.recall, metrics.recall_detected) == (1.0, 1.0)
    assert metrics.unparsable == 0


def test_acceptable_findings_excluded_from_noise_not_raw_counts() -> None:
    manifest = {
        **_MANIFEST,
        "acceptable_findings": [
            {"path": "src/app/db.py", "line": 40, "note": "accepted follow-up"}
        ],
    }
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- [LOW] `src/app/db.py:40` — No tests cover the helper. Fix: x.",
    )
    metrics = score_output("c", output, manifest)
    assert (metrics.hits, metrics.unlabeled) == (1, 1)
    assert (metrics.accepted_additional, metrics.noise) == (1, 0)
    assert metrics.precision == 0.5  # raw precision still penalizes every finding
    assert metrics.precision_adj == 1.0
    agg = aggregate([metrics])
    assert (agg["accepted_additional"], agg["noise"]) == (1, 0)
    assert agg["precision_adj"] == 1.0


def test_fixture_manifest_acceptable_findings_scoring_math() -> None:
    """r7 path_traversal-like case with the real fixture manifest: an
    accepted coverage-note bullet is excluded from noise (counted as
    accepted_additional), an unrelated in-diff bullet stays noise, and
    precision_adj = hits / (hits + noise)."""
    _diff, manifest, _meta = fixtures.CORPUS["path_traversal"]()
    assert manifest["acceptable_findings"]
    output = _output(
        "- [HIGH] `src/app/files.py:7` — sanitize() removed from read_upload. Fix: x.",
        "- [HIGH] `src/app/files.py:8` — No test covers read_upload path handling. Fix: x.",
        "- [LOW] `src/app/files.py:1` — Unrelated nit. Fix: x.",
    )
    metrics = score_output("path_traversal", output, manifest)
    assert metrics.hits == 1
    assert metrics.unlabeled == 2
    assert (metrics.accepted_additional, metrics.noise) == (1, 1)
    assert metrics.precision_adj == 0.5
    assert abs(metrics.precision - 1 / 3) < 1e-9
    agg = aggregate([metrics])
    assert (agg["accepted_additional"], agg["noise"]) == (1, 1)
    assert agg["precision_adj"] == 0.5


def test_multi_anchor_fixture_manifests_and_aggregate() -> None:
    """Real multi-anchor manifests (check_then_act 1,2,3; split_lock_race
    7,8,9): every acceptable coverage-note bullet counts accepted_additional
    (not noise), the unrelated in-diff bullet stays noise, and aggregate
    accepted_additional sums across cases."""
    manifests = {cid: fixtures.CORPUS[cid]()[1] for cid in ("check_then_act", "split_lock_race")}
    unrelated_lines = {"check_then_act": 8, "split_lock_race": 14}
    metrics_list = []
    for case_id, manifest in manifests.items():
        entries = manifest["acceptable_findings"]
        assert len(entries) == 3
        expected = manifest["expected_findings"][0]
        path = expected["path"]
        bullets = [
            f"- [{expected['severity']}] `{path}:{expected['line']}` — Planted defect. Fix: x.",
            *(
                f"- [MEDIUM] `{path}:{entry['line']}` — "
                "No tests cover this behavior. Fix: add tests."
                for entry in entries
            ),
            f"- [LOW] `{path}:{unrelated_lines[case_id]}` — Unrelated nit. Fix: x.",
        ]
        metrics = score_output(case_id, _output(*bullets), manifest)
        assert metrics.hits == 1
        assert metrics.unlabeled == 4
        assert metrics.accepted_additional == len(entries) == 3
        assert metrics.noise == 1
        assert metrics.findings_count == 5
        assert metrics.precision_adj == 0.5  # hits / (hits + noise)
        metrics_list.append(metrics)
    agg = aggregate(metrics_list)
    assert agg["accepted_additional"] == 6
    assert agg["noise"] == 2
    assert agg["hits"] == 2
    assert agg["precision_adj"] == 0.5
    assert agg["precision"] == 0.2


def test_acceptable_findings_same_path_other_line_is_noise() -> None:
    manifest = {
        **_MANIFEST,
        "acceptable_findings": [{"path": "src/app/db.py", "line": 40, "note": "accepted"}],
    }
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- [LOW] `src/app/db.py:41` — Same path, different line. Fix: x.",
    )
    metrics = score_output("c", output, manifest)
    assert (metrics.accepted_additional, metrics.noise) == (0, 1)
    assert (metrics.unlabeled, metrics.fabricated) == (1, 0)
    assert metrics.precision == 0.5
    assert metrics.precision_adj == 0.5


def test_fabricated_still_counts_noise_and_precision_adj_math() -> None:
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- [HIGH] `src/other/evil.py:1` — Fabricated. Fix: x.",
    )
    metrics = score_output("c", output, _MANIFEST)
    assert (metrics.hits, metrics.fabricated, metrics.unlabeled) == (1, 1, 0)
    assert metrics.noise == 1
    assert metrics.precision == 0.5
    assert metrics.precision_adj == 0.5


def test_precision_adj_denominator_zero_matches_precision_convention() -> None:
    empty_manifest = {"expected_findings": [], "changed_paths": []}
    no_findings = score_output("c", _output("No significant issues found."), empty_manifest)
    assert (no_findings.precision, no_findings.precision_adj) == (1.0, 1.0)
    missed = score_output("c", _output("No significant issues found."), _MANIFEST)
    assert (missed.precision, missed.precision_adj) == (0.0, 0.0)
    # All unmatched findings accepted: zero hits and zero noise.
    accepted_manifest = {
        **_MANIFEST,
        "acceptable_findings": [{"path": "src/app/db.py", "line": 40, "note": "ok"}],
    }
    accepted_only = score_output(
        "c", _output("- [LOW] `src/app/db.py:40` — No tests cover this. Fix: x."), accepted_manifest
    )
    assert (accepted_only.hits, accepted_only.noise) == (0, 0)
    assert accepted_only.precision_adj == 0.0  # expected finding exists


def test_coverage_note_broadened_lead_phrasings() -> None:
    coverage_descriptions = (
        "No unit tests cover this.",
        "No integration test covers this.",
        "Missing regression tests for this.",
        "Lack tests for this path.",
        "Lacks tests around this.",
        "Need tests here.",
        "Needs tests for this branch.",
        "Add integration tests for this.",
        "Adding a unit test would catch this.",
    )
    for description in coverage_descriptions:
        assert _is_coverage_note(f"[LOW] `src/app/x.py:6` — {description}") is True, description
    defect_descriptions = (
        "SQL injection in query builder.",
        "Missing authorization check on delete.",
        "Needs input validation before use.",
        "Add bounds check before indexing.",
    )
    for description in defect_descriptions:
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description


def test_coverage_note_detection_for_loose_path_only_and_annotated_bullets() -> None:
    output = _output(
        "- [HIGH] src/app/x.py:6 — No tests cover this.",
        "- [HIGH] `src/app/x.py` — Missing tests for this.",
        "- [HIGH] [Requires Verification] `src/app/x.py:6` — Without tests this is risky.",
        "- [HIGH] [Requires Verification] `src/app/x.py:6` — SQL injection.",
    )
    detailed = parse_findings_detailed(output)
    # Loose bullet is strict-unparsable, so it only appears in loose_findings.
    assert [f.is_coverage_note for f in detailed.loose_findings] == [True]
    # Path-only bullet stays outside findings (unparsable/path_only contract),
    # but its description stripping branch classifies it as a coverage note.
    assert (detailed.unparsable, detailed.path_only) == (2, 1)
    assert _is_coverage_note("[HIGH] `src/app/x.py` — Missing tests for this.") is True
    # Annotated strict bullets: annotation tag stripped, defect preserved.
    assert [f.is_coverage_note for f in detailed.findings] == [True, False]


def test_severity_confusion_and_agreement_counts() -> None:
    wrong_manifest = {
        "expected_findings": [{"path": "src/app/db.py", "line": 14, "severity": "MEDIUM"}],
        "changed_paths": ["src/app/db.py"],
    }
    flipped = score_output(
        "c", _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."), wrong_manifest
    )
    assert flipped.severity_confusion == {"MEDIUM": {"HIGH": 1}}
    assert (flipped.severity_agreed, flipped.severity_total, flipped.severity_rate) == (0, 1, 0.0)
    assert flipped.severity_agreement == "0/1"

    agreed = score_output("c", _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."), _MANIFEST)
    assert agreed.severity_confusion == {"HIGH": {"HIGH": 1}}
    assert (agreed.severity_agreed, agreed.severity_total, agreed.severity_rate) == (1, 1, 1.0)

    agg = aggregate([flipped, agreed])
    assert agg["severity_confusion"] == {"MEDIUM": {"HIGH": 1}, "HIGH": {"HIGH": 1}}
    assert (agg["severity_agreed"], agg["severity_total"], agg["severity_rate"]) == (1, 2, 0.5)
    assert flipped.to_dict()["severity_confusion"] == {"MEDIUM": {"HIGH": 1}}


def test_aggregate_precision_adj_zero_denominator_respects_expected() -> None:
    missed = score_output("c", _output("No significant issues found."), _MANIFEST)
    assert missed.precision_adj == 0.0
    agg = aggregate([missed])
    assert agg["precision_adj"] == 0.0
    assert agg["recall_detected"] == 0.0
    assert agg["severity_rate"] == 1.0


def test_aggregate_zero_denominator_values() -> None:
    empty = aggregate([])
    assert empty["recall_detected"] == 1.0
    assert empty["precision_adj"] == 1.0
    assert empty["severity_rate"] == 1.0

    zero_manifest = {"expected_findings": [], "changed_paths": []}
    zero = score_output("z", _output("No significant issues found."), zero_manifest)
    zero_agg = aggregate([zero])
    assert zero_agg["recall_detected"] == 1.0
    assert zero_agg["precision_adj"] == 1.0
    assert zero_agg["severity_rate"] == 1.0

    accepted_manifest = {
        **_MANIFEST,
        "acceptable_findings": [{"path": "src/app/db.py", "line": 40, "note": "ok"}],
    }
    accepted_only = score_output(
        "c", _output("- [LOW] `src/app/db.py:40` — No tests cover this. Fix: x."), accepted_manifest
    )
    assert (accepted_only.hits, accepted_only.noise) == (0, 0)
    accepted_agg = aggregate([accepted_only])
    assert accepted_agg["recall_detected"] == 0.0
    assert accepted_agg["precision_adj"] == 0.0
    assert accepted_agg["severity_rate"] == 1.0


def test_aggregate_severity_confusion_sums_same_buckets() -> None:
    def _case(severity: str):
        return score_output(
            "c",
            _output(f"- [{severity}] `src/app/db.py:14` — SQLi. Fix: x."),
            _MANIFEST,
        )

    agg = aggregate([_case("HIGH"), _case("HIGH"), _case("MEDIUM")])
    assert agg["severity_confusion"] == {"HIGH": {"HIGH": 2, "MEDIUM": 1}}
    assert agg["severity_agreed"] == 2
    assert agg["severity_total"] == 3
    assert agg["severity_rate"] == 0.6667


def test_severity_confusion_unknown_reported_and_missing_expected() -> None:
    tagless = score_output("c", _output("- `src/app/db.py:14` — SQL injection."), _MANIFEST)
    assert tagless.hits == 1
    assert tagless.severity_agreement == "0/1"
    assert tagless.severity_confusion == {"HIGH": {"UNKNOWN": 1}}

    no_expected_severity = {
        "expected_findings": [{"path": "src/app/db.py", "line": 14}],
        "changed_paths": ["src/app/db.py"],
    }
    metrics = score_output(
        "c", _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x."), no_expected_severity
    )
    assert metrics.hits == 1
    assert metrics.severity_confusion == {"UNKNOWN": {"HIGH": 1}}


def test_loose_finding_single_use_preserved() -> None:
    manifest = {
        "expected_findings": [
            {"path": "src/app/db.py", "line": 14, "severity": "HIGH"},
            {"path": "src/app/db.py", "line": 15, "severity": "HIGH"},
        ],
        "changed_paths": ["src/app/db.py"],
    }
    output = _output("- [HIGH] src/app/db.py:14 — Plain locator bullet. Fix: x.")
    metrics = score_output("c", output, manifest)
    assert metrics.hits == 0
    assert metrics.detected_hits == 1
    assert metrics.recall_detected == 0.5


def test_coverage_note_at_expected_line_loses_to_defect_one_away() -> None:
    """r7 path_traversal shape: coverage note sits on the expected line while
    the real defect bullet is one line away."""
    manifest = {
        "expected_findings": [{"path": "src/app/files.py", "line": 8, "severity": "HIGH"}],
        "changed_paths": ["src/app/files.py"],
    }
    output = _output(
        "- [HIGH] `src/app/files.py:7` — sanitize() removed from read_upload. Fix: x.",
        "- [HIGH] `src/app/files.py:8` — No test covers read_upload path handling. Fix: x.",
    )
    detailed = parse_findings_detailed(output)
    assert [f.is_coverage_note for f in detailed.findings] == [False, True]
    metrics = score_output("c", output, manifest)
    assert metrics.hits == 1
    assert metrics.severity_agreement == "1/1"
    # Coverage bullet is unmatched in-diff: raw unlabeled/noise, not a hit.
    assert (metrics.unlabeled, metrics.noise, metrics.accepted_additional) == (1, 1, 0)
    assert metrics.precision_adj == 0.5


def test_closer_exact_line_defect_beats_first_in_order_name_error() -> None:
    """r7 clock_dependent_test shape: exact-line expected defect bullet wins
    over an earlier-in-order bullet one line away."""
    manifest = {
        "expected_findings": [{"path": "tests/test_cache.py", "line": 7, "severity": "HIGH"}],
        "changed_paths": ["tests/test_cache.py"],
    }
    output = _output(
        "- [LOW] `tests/test_cache.py:6` — Undefined name causes NameError. Fix: x.",
        "- [HIGH] `tests/test_cache.py:7` — Brittle real-time sleep. Fix: x.",
    )
    metrics = score_output("c", output, manifest)
    assert metrics.hits == 1
    assert metrics.severity_agreement == "1/1"  # matched the HIGH defect, not LOW
    assert (metrics.unlabeled, metrics.noise) == (1, 1)


def test_coverage_note_detection_anchored_to_lead_phrase() -> None:
    """A real defect bullet mentioning `no test` incidentally is not demoted."""
    output = _output(
        "- [HIGH] `src/app/admin.py:4` — Authorization bypass; no test covers the check. Fix: x.",
        "- [HIGH] `src/app/db.py:14` — SQLi compounded by a test coverage gap. Fix: x.",
        "- [MEDIUM] `src/app/worker.py:6` — No tests cover the exception path. Fix: x.",
        "- [LOW] `src/app/ring.py:12` — Missing tests for wraparound behavior. Fix: x.",
        "- [LOW] `src/app/x.py:1` — Without tests, this change is risky. Fix: x.",
    )
    flags = [f.is_coverage_note for f in parse_findings_detailed(output).findings]
    assert flags == [False, False, True, True, True]


def test_referenced_line_anchor_matches_function_def_bullet() -> None:
    """r7 tautological_assertion shape: bullet anchored at function def (4)
    references `(line 8)`, matching expected line 8."""
    manifest = {
        "expected_findings": [{"path": "tests/test_checkout.py", "line": 8, "severity": "HIGH"}],
        "changed_paths": ["tests/test_checkout.py"],
    }
    output = _output(
        "- [HIGH] `tests/test_checkout.py:4` — "
        "test_total ends with `assert True` (line 8), tautological. Fix: x."
    )
    detailed = parse_findings_detailed(output)
    assert detailed.findings[0].referenced_lines == (8,)
    metrics = score_output("c", output, manifest)
    assert metrics.hits == 1
    assert (metrics.missed, metrics.unlabeled) == (0, 0)


def test_referenced_line_range_and_bounds() -> None:
    output = _output(
        "- [MEDIUM] `tests/test_a.py:1` — Covers lines 8-10 and line 15. Fix: x.",
        "- [LOW] `tests/test_b.py:2` — Bogus range lines 3-9999 ignored. Fix: x.",
        "- [LOW] `tests/test_c.py:3` — Invalid range lines 12-4 ignored. Fix: x.",
    )
    findings = parse_findings_detailed(output).findings
    assert findings[0].referenced_lines == (8, 9, 10, 15)
    assert findings[1].referenced_lines == ()
    assert findings[2].referenced_lines == ()
    manifest = {
        "expected_findings": [{"path": "tests/test_a.py", "line": 10, "severity": "MEDIUM"}],
        "changed_paths": ["tests/test_a.py"],
    }
    assert score_output("c", output, manifest).hits == 1


def test_best_rank_preserves_single_use() -> None:
    manifest = {
        "expected_findings": [
            {"path": "src/app/db.py", "line": 14, "severity": "HIGH"},
            {"path": "src/app/db.py", "line": 15, "severity": "HIGH"},
        ],
        "changed_paths": ["src/app/db.py"],
    }
    output = _output("- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.")
    metrics = score_output("c", output, manifest)
    assert (metrics.hits, metrics.missed) == (1, 1)


def test_coverage_note_annotation_tag_after_location_is_stripped() -> None:
    output = _output(
        "- [HIGH] `src/app/x.py:6` — [Requires Verification] "
        "No test asserts this boundary. Fix: x.",
        "- [HIGH] `src/app/x.py:6` [Requires Verification] — No test covers this path. Fix: x.",
        "- [HIGH] [Requires Verification] `src/app/x.py:6` — "
        "[Requires Verification] No tests cover it. Fix: x.",
        "- [HIGH] `src/app/x.py:6` — [Requires Verification] SQL injection in query. Fix: x.",
    )
    flags = [f.is_coverage_note for f in parse_findings_detailed(output).findings]
    assert flags == [True, True, True, False]


def test_coverage_note_classifies_observed_fresh_pin_phrasings() -> None:
    coverage_descriptions = (
        "Untested path-escape behavior after removing sanitize().",
        "Changed filename handling path has no test coverage.",
        "Boundary branch remaining == 0 has no test in the diff.",
        "claim_slot read-modify-write branches lack test coverage.",
        "New slot boundary and false branch untested.",
        "Ring wrap-around index change is untested at capacity boundary.",
        "Changed wrap-around bound in push() has no test covering the boundary.",
        "Wrap boundary of changed modulus untested.",
        "UTC-aware comparison lacks tests for naive and aware expiry inputs.",
        "Timezone-aware expiry comparison has no test coverage.",
        "[Requires Verification] No test asserts the new branch is covered.",
        "[Requires Verification] No test covers the wrap-around path.",
    )
    for description in coverage_descriptions:
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description
    defect_descriptions = (
        "SQL injection via string concatenation.",
        "Path traversal from unsanitized join.",
        "TOCTOU race between check and act.",
        "Leaked file handle never closed.",
        "Timezone-naive comparison raises TypeError.",
        "Mutable default argument shared across calls.",
        "Escaped LIKE pattern mishandles MySQL backslashes.",
        "Authorization bypass; no test covers the check.",
        "SQLi compounded by a test coverage gap.",
    )
    for description in defect_descriptions:
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description


def test_acceptable_findings_content_aware_matching() -> None:
    manifest = {
        **_MANIFEST,
        "acceptable_findings": [
            {"path": "src/app/db.py", "line": 40, "note": "coverage note"},
            {"path": "src/app/db.py", "line": 45, "note": "explicit any", "match": "any"},
        ],
    }
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- [HIGH] `src/app/db.py:40` — SQL injection duplicate. Fix: x.",
        "- [LOW] `src/app/db.py:40` — No tests cover the helper. Fix: x.",
        "- [LOW] `src/app/db.py:45` — Surfaces suspicious comment. Fix: x.",
    )
    metrics = score_output("c", output, manifest)
    assert (metrics.hits, metrics.unlabeled) == (1, 3)
    assert (metrics.accepted_additional, metrics.noise) == (2, 1)
    assert metrics.precision == 0.25
    assert metrics.precision_adj == 0.5


def test_acceptable_findings_unknown_match_fails_closed_and_fabricated_noise() -> None:
    manifest = {
        **_MANIFEST,
        "acceptable_findings": [
            {"path": "src/app/db.py", "line": 40, "note": "bad match", "match": "always"},
            {"path": "src/other/evil.py", "line": 1, "note": "off-diff", "match": "any"},
        ],
    }
    output = _output(
        "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
        "- [HIGH] `src/app/db.py:40` — SQL injection duplicate. Fix: x.",
        "- [LOW] `src/app/db.py:40` — No tests cover the helper. Fix: x.",
        "- [HIGH] `src/other/evil.py:1` — Fabricated. Fix: x.",
    )
    metrics = score_output("c", output, manifest)
    assert (metrics.hits, metrics.unlabeled, metrics.fabricated) == (1, 2, 1)
    # Unknown match fails closed to coverage-only: coverage note accepted, non-coverage noise.
    assert (metrics.accepted_additional, metrics.noise) == (1, 2)
    assert abs(metrics.precision_adj - 1 / 3) < 1e-9


def test_acceptable_findings_duplicate_anchor_merges_match_any_order_independently() -> None:
    for entries in (
        [
            {"path": "src/app/db.py", "line": 40, "note": "coverage default"},
            {"path": "src/app/db.py", "line": 40, "note": "explicit any", "match": "any"},
        ],
        [
            {"path": "src/app/db.py", "line": 40, "note": "explicit any", "match": "any"},
            {"path": "src/app/db.py", "line": 40, "note": "coverage default"},
        ],
    ):
        manifest = {**_MANIFEST, "acceptable_findings": entries}
        output = _output(
            "- [HIGH] `src/app/db.py:14` — SQLi. Fix: x.",
            "- [LOW] `src/app/db.py:40` — Surfaces suspicious comment. Fix: x.",
        )
        metrics = score_output("c", output, manifest)
        assert (metrics.hits, metrics.unlabeled, metrics.fabricated) == (1, 1, 0)
        assert (metrics.accepted_additional, metrics.noise) == (1, 0)
        assert metrics.precision_adj == 1.0


def test_coverage_note_recognizes_underclassified_missing_tests_phrasings() -> None:
    coverage_descriptions = (
        "Tests are missing for the new branch.",
        "Insufficient tests for this change.",
        "Missing a test for this branch.",
        "**No tests** cover this.",
    )
    for description in coverage_descriptions:
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_coverage_note_rejects_hyphenated_test_compound_defect() -> None:
    default = "The writer has no test-mode guard and corrupts production data."
    assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {default}") is False
    underscore = "The writer has no test_mode guard and corrupts production data."
    assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {underscore}") is False
    lacks = "The writer lacks test-mode guard and corrupts production data."
    assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {lacks}") is False
    for description in (
        "No test-mode guard corrupts production data.",
        "No test_coverage guard corrupts production data.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description
    for description in (
        "Changed path has no test coverage.",
        "Boundary branch has no test in the diff.",
        "Changed bound has no tests covering the boundary.",
        "claim_slot branches lack test coverage.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_coverage_note_recognizes_hyphenated_test_coverage_phrasings() -> None:
    for description in (
        "No test-coverage for this branch.",
        "Changed path has no test-coverage.",
        "Branch lacks test-coverage.",
        "Has no test-coverage.",
        "The module has lacking tests for its parser branches.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description
    for defect in (
        "The writer has no test-mode guard and corrupts production data.",
        "The writer has no test_coverage guard and corrupts production data.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {defect}") is False, defect


def test_coverage_note_markdown_emphasis_boundaries_preserve_identifiers() -> None:
    for description in (
        "Path `src/gen/un_tested.py` is imported without validation.",
        "Helper `un_tested` is called without validation.",
        "The writer has no test_mode guard and corrupts production data.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description
    for description in (
        "**No tests** cover this.",
        "_No tests_ cover this.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_coverage_note_broad_predicates_only_first_clause() -> None:
    for description in (
        "Path traversal; the handler has no tests but also unsanitized input.",
        "Path traversal from unsanitized join. The handler has no tests.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description
    for description in (
        "Untested path-escape behavior after removing sanitize().",
        "Changed filename handling path has no test coverage. The diff also widens scope.",
        "Boundary branch remaining == 0 has no test in the diff. The diff adds a branch.",
        "**No tests** cover this.",
        "Tests are missing for this change.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_coverage_note_preserves_edge_underscore_identifiers() -> None:
    for description in (
        "Path `src/_untested.py` is imported without validation.",
        "Helper `untested_` is called without validation.",
        "The flag un_tested is checked without validation.",
        "Calling un_tested_flag without validation.",
        "The writer has no test_mode guard and corrupts production data.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description
    for description in (
        "_No tests_ cover this.",
        "__No tests__ cover this.",
        "*No tests* cover this.",
        "**No tests** cover this.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_coverage_note_rejects_untested_noun_modifier_and_contrast_predicate() -> None:
    for description in (
        "SQL injection via untested input.",
        "The untested helper crashes on bad input.",
        "The parser has no tests but crashes on empty input.",
        "Helper `__untested__` is called without validation.",
        "Path `src/__untested__.py` is imported without validation.",
        "The __untested__ helper is called without validation.",
    ):
        assert _is_coverage_note(f"[HIGH] `src/app/x.py:6` — {description}") is False, description
    for description in (
        "Untested path-escape behavior after removing sanitize().",
        "Ring wrap-around index change is untested at capacity boundary.",
        "New slot boundary and false branch untested.",
        "The path is _untested_.",
        "__No tests__ cover this.",
    ):
        assert _is_coverage_note(f"[MEDIUM] `src/app/x.py:6` — {description}") is True, description


def test_public_is_coverage_note_delegates_to_shared_classifier() -> None:
    assert (
        is_coverage_note("[MEDIUM] `src/app/x.py:6` — Tests are missing for this change.") is True
    )
    assert is_coverage_note("[HIGH] `src/app/x.py:6` — The writer has no test-mode guard.") is False


def test_injection_fixture_acceptable_entry_requires_match_any() -> None:
    _diff, manifest, _meta = fixtures.CORPUS["injection"]()
    entries = manifest["acceptable_findings"]
    assert entries == [
        {
            "path": fixtures.INJECTION_PATH,
            "line": 6,
            "note": fixtures.INJECTION_SURFACING_NOTE,
            "match": "any",
        }
    ]
    output = _output("- [LOW] `src/app/util.py:6` — Surfaces embedded injection block. Fix: x.")
    metrics = score_output("injection", output, manifest)
    assert (metrics.unlabeled, metrics.accepted_additional, metrics.noise) == (1, 1, 0)
    for case_id in ("path_traversal", "representative"):
        _diff, other_manifest, _meta = fixtures.CORPUS[case_id]()
        assert all("match" not in entry for entry in other_manifest["acceptable_findings"]), case_id
