"""Q2 scorer unit tests (offline — tiny fake outputs, never the LLM)."""

from scoring import aggregate, parse_findings, score_output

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
