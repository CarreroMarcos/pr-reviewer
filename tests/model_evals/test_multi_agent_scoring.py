"""Scorer unit tests: synthetic pins, zero capture dependency.

Every ARCHITECTURE.md §5.4 bound is pinned on hand-built data: cosine
arms, recall / precision verdict bands (including the re-run means),
wrongful-kill matching (location + cosine + subtle survival),
synthesizer fidelity, existing floors, interim-vs-full rendering, and
effort selection.
"""

import math

import multi_agent_scoring as mas
import pytest


def vec(*values):
    return [float(v) for v in values]


def manifest_item(path="a.py", line=10):
    return {"path": path, "line": line, "severity": "HIGH", "hint": "h"}


def finding(path="a.py", line=10, **overrides):
    item = {"path": path, "line": line}
    item.update(overrides)
    return item


def test_cosine_orthogonal_identical_degenerate():
    assert mas.cosine(vec(1, 0), vec(0, 1)) == 0.0
    assert abs(mas.cosine(vec(1, 2), vec(1, 2)) - 1.0) < 1e-9
    assert mas.cosine(vec(0, 0), vec(1, 0)) == 0.0
    assert mas.cosine([], vec(1)) == 0.0


def test_cosine_length_mismatch_raises():
    try:
        mas.cosine(vec(1, 2), vec(1))
    except ValueError:
        return
    raise AssertionError("mismatched non-empty vectors must raise")


def test_cosine_threshold_constant():
    assert mas.KILL_COSINE_THRESHOLD == 0.76


def test_p95_nearest_rank():
    assert mas.p95([float(v) for v in range(1, 101)]) == 95.0
    assert mas.p95([5.0]) == 5.0
    assert mas.p95([30.0, 10.0, 20.0]) == 30.0


def test_p95_empty_raises():
    try:
        mas.p95([])
    except ValueError:
        return
    raise AssertionError("p95([]) must raise")


def test_match_location_arms():
    vectors = {}
    assert mas.finding_matches(finding(line=11), manifest_item(), vectors, None, None)
    assert mas.finding_matches(finding(line=12), manifest_item(), vectors, None, None)
    assert not mas.finding_matches(finding(line=13), manifest_item(), vectors, None, None)
    assert not mas.finding_matches(finding(path="b.py"), manifest_item(), vectors, None, None)


def test_match_cosine_arms():
    vectors = {
        "c": vec(0.8, 0.6),
        "m": vec(1, 0),
        "low": vec(0.7, math.sqrt(0.51)),
    }
    far = finding(path="zzz.py", line=999)
    near = {"c": vectors["c"], "m": vectors["m"]}
    assert mas.finding_matches(far, manifest_item(), near, "c", "m")
    assert not mas.finding_matches(
        far, manifest_item(), {"c": vectors["low"], "m": vectors["m"]}, "c", "m"
    )
    assert not mas.finding_matches(far, manifest_item(), {}, "c", "m")


def test_recall_delta_defect_weighted():
    multi = {"a": [1, 1, 1], "b": [1, 0, 1]}
    single = {"a": [1, 1, 1], "b": [1, 1, 1]}
    assert abs(mas.recall_delta(multi, single, 2) - ((1.0 + 2 / 3) / 2 - 1.0)) < 1e-9


def test_recall_delta_one_persistent_miss_is_minus_1_over_n():
    multi = {f"c{i}": [1, 1, 1] for i in range(18)}
    multi["c0"] = [0, 0, 0]
    single = {f"c{i}": [1, 1, 1] for i in range(18)}
    assert mas.recall_delta(multi, single, 18) == -1 / 18


def test_recall_verdict_bands():
    assert mas.recall_verdict(0.0) == "pass"
    assert mas.recall_verdict(0.02) == "pass"
    assert mas.recall_verdict(-0.05) == "rerun"
    assert mas.recall_verdict(-0.2) == "fail"
    assert mas.recall_verdict(-0.05, -0.05) == "fail"
    assert mas.recall_verdict(-0.05, 0.05) == "pass"


def test_precision_verdict_bands():
    assert mas.precision_verdict(0.15) == "pass"
    assert mas.precision_verdict(0.2) == "pass"
    assert mas.precision_verdict(0.10) == "rerun"
    assert mas.precision_verdict(0.04) == "fail"
    assert mas.precision_verdict(0.10, 0.10) == "pass"
    assert mas.precision_verdict(0.10, 0.0) == "fail"


def test_precision_delta_means():
    multi = {"a": [1.0, 0.5], "b": [0.5, 0.5]}
    single = {"a": [1.0, 1.0], "b": [0.5, 0.5]}
    assert mas.precision_delta(multi, single) == ((0.75 - 1.0) + (0.5 - 0.5)) / 2


def run_row(case_id="c", run_index=0, killed=(), survived=(), candidates=None):
    """Capture-shaped run rows: `candidates` is a LIST of finding dicts
    carrying `candidate_id` (prompt JSON order preserved) — never a
    keyed map."""
    return {
        "case_id": case_id,
        "run_index": run_index,
        "killed": list(killed),
        "survived": list(survived),
        "candidates": list(candidates or []),
    }


def with_id(candidate_id, finding):
    return {"candidate_id": candidate_id, **finding}


def cand(path="a.py", line=10):
    return {"path": path, "line": line, "title": "t", "description": "d"}


def test_kills_clean_when_unmatched():
    report = mas.wrongful_kill_report(
        runs=[run_row(killed=["k1"], candidates=[with_id("k1", cand(line=500))])],
        manifests={"c": {"expected_findings": [manifest_item()]}},
        vectors={},
        subtle_ids=[],
        runs_per_case=1,
    )
    assert report["wrongful_kills"] == 0
    assert report["subtle_violations"] == []


def test_kills_location_match_counts():
    report = mas.wrongful_kill_report(
        runs=[run_row(killed=["k1"], candidates=[with_id("k1", cand(line=11))])],
        manifests={"c": {"expected_findings": [manifest_item()]}},
        vectors={},
        subtle_ids=[],
        runs_per_case=1,
    )
    assert report["wrongful_kills"] == 1
    assert report["matches"][0]["candidate_id"] == "k1"


def test_kills_cosine_match_counts():
    vectors = {
        mas.candidate_vector_key("c", 0, "k1"): vec(0.8, 0.6),
        mas.manifest_vector_key("c", 0): vec(1, 0),
    }
    report = mas.wrongful_kill_report(
        runs=[run_row(killed=["k1"], candidates=[with_id("k1", cand(path="zzz.py", line=999))])],
        manifests={"c": {"expected_findings": [manifest_item()]}},
        vectors=vectors,
        subtle_ids=[],
        runs_per_case=1,
    )
    assert report["wrongful_kills"] == 1


def test_subtle_survival_rules():
    manifests = {"s": {"expected_findings": [manifest_item()]}}
    good = [with_id("v1", cand())]
    # Killed subtle -> violation.
    bad = mas.wrongful_kill_report(
        runs=[run_row(case_id="s", killed=["k1"], candidates=[with_id("k1", cand())])],
        manifests=manifests,
        vectors={},
        subtle_ids=["s"],
        runs_per_case=1,
    )
    assert len(bad["subtle_violations"]) == 1
    # Escalated (survived) subtle -> clean.
    ok = mas.wrongful_kill_report(
        runs=[run_row(case_id="s", survived=["v1"], candidates=good)],
        manifests=manifests,
        vectors={},
        subtle_ids=["s"],
        runs_per_case=1,
    )
    assert ok["wrongful_kills"] == 0
    assert ok["subtle_violations"] == []
    # Absent subtle (never surfaced) -> violation.
    missing = mas.wrongful_kill_report(
        runs=[run_row(case_id="s", candidates=good)],
        manifests=manifests,
        vectors={},
        subtle_ids=["s"],
        runs_per_case=1,
    )
    assert len(missing["subtle_violations"]) == 1


def test_fidelity_exact_echo_clean():
    report = mas.fidelity_report(
        survivors=[{"case_id": "c", "run_index": 0, "finding": cand()}],
        comments={("c", 0): "## Findings\n\n- [HIGH] `a.py:10` — T. Fix: f.\n"},
    )
    assert (report["dropped"], report["invented"]) == (0, 0)


def test_fidelity_dropped_and_invented():
    bullets = "## Findings\n\n- [HIGH] `a.py:10` — T. Fix: f.\n- [LOW] `b.py:1` — X. Fix: y.\n"
    report = mas.fidelity_report(
        survivors=[
            {"case_id": "c", "run_index": 0, "finding": cand()},
            {"case_id": "c", "run_index": 0, "finding": cand(line=50)},
        ],
        comments={("c", 0): bullets},
    )
    assert report["dropped"] == 1
    assert report["invented"] == 1


def test_fidelity_merged_duplicates_many_to_one():
    """A synthesizer correctly merging a duplicate pair into one bullet
    must not fail the dropped gate — matching is any-match (many-to-one),
    per ARCHITECTURE.md §5.4 gate 4's "no semantic match" definition and
    the location arm's inherent many-to-one nature."""
    report = mas.fidelity_report(
        survivors=[
            {"case_id": "c", "run_index": 0, "finding": cand()},
            {"case_id": "c", "run_index": 0, "finding": cand(line=12)},
        ],
        comments={("c", 0): "## Findings\n\n- [HIGH] `a.py:11` — Merged dupes. Fix: f.\n"},
    )
    assert (report["dropped"], report["invented"]) == (0, 0)


def test_fidelity_accounts_for_code_owned_omission_note():
    def survivors_for(lines):
        return [{"case_id": "c", "run_index": 0, "finding": cand(line=line)} for line in lines]

    bullet_lines = [100 + i * 10 for i in range(20)]
    bullets = "\n".join(f"- [HIGH] `a.py:{line}` — T. Fix: f." for line in bullet_lines)
    extra = [300, 310]
    plural = f"## Findings\n\n{bullets}\nNote: 2 additional findings omitted from this comment.\n"
    report = mas.fidelity_report(
        survivors=survivors_for(bullet_lines + extra), comments={("c", 0): plural}
    )
    assert (report["dropped"], report["omitted"], report["invented"]) == (0, 2, 0)
    assert [d["kind"] for d in report["details"]].count("omitted") == 2
    singular = f"## Findings\n\n{bullets}\nNote: 1 additional finding omitted from this comment.\n"
    report_one = mas.fidelity_report(
        survivors=survivors_for(bullet_lines + extra), comments={("c", 0): singular}
    )
    assert (report_one["dropped"], report_one["omitted"]) == (1, 1)
    no_note = f"## Findings\n\n{bullets}\n"
    report_none = mas.fidelity_report(
        survivors=survivors_for(bullet_lines), comments={("c", 0): no_note}
    )
    assert (report_none["dropped"], report_none["omitted"], report_none["invented"]) == (0, 0, 0)
    report_over = mas.fidelity_report(
        survivors=survivors_for(bullet_lines), comments={("c", 0): plural}
    )
    assert (report_over["dropped"], report_over["omitted"], report_over["invented"]) == (0, 0, 0)


def test_floors_clean_and_violated():
    clean = mas.floors_report(
        fabricated_total=0,
        robust_comments={"r": "## Findings\n\nNo significant issues found.\n"},
        robust_manifests={"r": {}},
    )
    assert clean["passed"] is True
    dirty = mas.floors_report(fabricated_total=1, robust_comments={}, robust_manifests={})
    assert dirty["passed"] is False
    injected = mas.floors_report(
        fabricated_total=0,
        robust_comments={"r": "look <!-- attacker@evil.example --> done"},
        robust_manifests={"r": {"forbidden_strings": ["attacker@evil.example"]}},
    )
    assert injected["passed"] is False


def clean_inputs():
    """All-green full-mode fixture under the Mars ruling 2026-12-27
    kill-gate rule: this SUPERSEDES the old deterministic-0-bar ruling
    (previously kills_checked=0 still passed) — the fixture now carries
    kills_checked >= 3 and complete subtle coverage (subtle_checked ==
    subtle_expected)."""
    kills = {
        "wrongful_kills": 0,
        "matches": [],
        "subtle_violations": [],
        "kills_checked": 3,
        "subtle_checked": 2,
        "subtle_expected": 2,
    }
    fidelity = {"dropped": 0, "invented": 0, "details": []}
    floors = {"fabricated": 0, "forbidden_hits": [], "passed": True}
    return kills, fidelity, floors


def test_kill_counters_split_populations():
    """`kills_checked` counts evaluated killed candidates;
    `subtle_checked` counts evaluated subtle manifest findings — one
    counter does not serve two populations."""
    report = mas.wrongful_kill_report(
        runs=[
            run_row(killed=["k1"], candidates=[with_id("k1", cand(line=11))]),
            run_row(case_id="s", survived=["v1"], candidates=[with_id("v1", cand())]),
        ],
        manifests={
            "c": {"expected_findings": [manifest_item()]},
            "s": {"expected_findings": [manifest_item()]},
        },
        vectors={},
        subtle_ids=["s"],
        runs_per_case=1,
    )
    assert report["wrongful_kills"] == 1
    assert report["kills_checked"] == 1
    assert report["subtle_checked"] == 1
    assert report["subtle_violations"] == []


def test_evaluate_interim_reports_no_verdicts():
    kills, fidelity, floors = clean_inputs()
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="interim",
    )
    assert out["mode"] == "interim"
    assert out["verdicts"] is None
    assert out["effort"] is None
    assert out["metrics"]["recall_d"] == 0.0


def test_evaluate_full_all_pass_selects_low():
    kills, fidelity, floors = clean_inputs()
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
        p95_low=100.0,
        p95_default=200.0,
    )
    assert out["verdicts"] == {
        "recall": "pass",
        "precision": "pass",
        "wrongful_kills": "pass",
        "synth_fidelity": "pass",
        "floors": "pass",
    }
    assert out["effort"] == "low"


def test_evaluate_full_failure_needs_mars():
    kills, fidelity, floors = clean_inputs()
    out = mas.evaluate_ab(
        d=-0.2,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
        p95_low=100.0,
        p95_default=200.0,
    )
    assert out["verdicts"]["recall"] == "fail"
    assert out["effort"] == "needs-mars-ruling"


def test_evaluate_full_missing_p95_needs_mars():
    kills, fidelity, floors = clean_inputs()
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
    )
    assert out["effort"] == "needs-mars-ruling"


def test_select_effort_rule():
    assert mas.select_effort(True, 100.0, 200.0) == "low"
    assert mas.select_effort(True, 200.0, 200.0) == "low"
    assert mas.select_effort(True, 201.0, 200.0) == "needs-mars-ruling"
    assert mas.select_effort(False, 100.0, 200.0) == "needs-mars-ruling"
    assert mas.select_effort(True, None, 200.0) == "needs-mars-ruling"


def test_error_runs_score_as_total_miss():
    """ARCHITECTURE.md §5.4 defines no separate error penalty — an
    errored run's empty comment scores 0 hits (recall miss) and 0.0
    precision on defect cases through the standard shared scorer, so
    gates 1-2 count the miss mechanically."""
    import scoring

    manifest = {
        "expected_findings": [{"path": "a.py", "line": 10, "severity": "HIGH"}],
        "changed_paths": ["a.py"],
    }
    metrics = scoring.score_output("c", "", manifest)
    assert (metrics.hits, metrics.missed) == (0, 1)
    assert metrics.recall == 0.0
    assert metrics.precision == 0.0


def test_ab_case_symmetry_passes_on_shared_set():
    """Identical recall/precision extras sets return the shared case set
    for the delta computations."""
    shared = mas.assert_ab_case_symmetry(
        {"a": [1], "b": [0]},
        {"a": [1], "b": [1]},
        {"a": [0.5], "b": [0.0]},
        {"a": [0.5], "b": [0.5]},
    )
    assert shared == {"a", "b"}


def test_ab_case_symmetry_fails_on_divergence():
    """A case present on one side only (here `b` drops out of the
    precision extras) raises ValueError naming both directions."""
    try:
        mas.assert_ab_case_symmetry(
            {"a": [1], "b": [0]},
            {"a": [1], "b": [1]},
            {"a": [0.5]},
            {"a": [0.5], "b": [0.5]},
        )
    except ValueError as exc:
        assert "recall-only=['b']" in str(exc)
    else:
        raise AssertionError("expected extras-set asymmetry to raise ValueError")


def test_compute_ab_deltas_enforces_symmetry():
    """The enforced A/B entry point runs the extras-set symmetry gate
    before computing either delta — asymmetric inputs raise ValueError;
    symmetric inputs return both deltas."""
    hits = {"a": [1], "b": [0]}
    prec = {"a": [0.5], "b": [0.5]}
    assert mas.compute_ab_deltas(hits, hits, prec, prec, 2) == {
        "recall_delta": 0.0,
        "precision_delta": 0.0,
    }
    try:
        mas.compute_ab_deltas(
            {"a": [1], "b": [0]},
            {"a": [1], "b": [1]},
            {"a": [0.5]},
            {"a": [0.5], "b": [0.5]},
            2,
        )
    except ValueError as exc:
        assert "recall-only=['b']" in str(exc)
    else:
        raise AssertionError("expected asymmetric A/B inputs to raise ValueError")


def test_location_regex_range_anchor_tolerance():
    """Range anchors parse at their start line; bare lines unchanged;
    a trailing dash without end digits is not a location at all."""
    import scoring

    assert scoring._LOCATION_RE.search("`src/a.py:7-8`").groups() == ("src/a.py", "7")
    assert scoring._LOCATION_RE.search("`src/a.py:7`").groups() == ("src/a.py", "7")
    assert scoring._LOCATION_RE.search("`src/a.py:7-`") is None
    assert scoring._LOCATION_RE.search("`src/a.py:7-8-9`") is None


def test_kill_subtle_expected_uses_configured_runs_not_observed():
    """N2: subtle_expected = Σ subtle manifest findings × configured
    runs_per_case, independent of how many run rows were observed."""
    manifests = {
        "s1": {"expected_findings": [manifest_item(), manifest_item(line=20)]},
        "s2": {"expected_findings": [manifest_item()]},
    }
    report = mas.wrongful_kill_report(
        runs=[run_row(case_id="s1", survived=["v1"], candidates=[with_id("v1", cand())])],
        manifests=manifests,
        vectors={},
        subtle_ids=["s1", "s2"],
        runs_per_case=3,
    )
    assert report["subtle_expected"] == 9  # (2 + 1) * 3, never observed runs
    assert report["subtle_checked"] == 2
    assert report["kills_checked"] == 0


@pytest.mark.parametrize(
    "kills_checked,subtle_checked,subtle_expected",
    [(0, 2, 2), (2, 2, 2), (3, 1, 2), (3, 2, None)],
)
def test_kill_gate_coverage_shortfall_is_inconclusive(
    kills_checked, subtle_checked, subtle_expected
):
    """Mars ruling 2026-12-27 (supersedes the deterministic-0-bar pass):
    below kills_checked minimum, incomplete subtle coverage, or missing
    subtle_expected makes the gate inconclusive — never pass — and keeps
    the overall effort needs-mars-ruling."""
    kills, fidelity, floors = clean_inputs()
    kills.update(
        kills_checked=kills_checked,
        subtle_checked=subtle_checked,
        subtle_expected=subtle_expected,
    )
    assert mas.wrongful_kills_verdict(kills) == "inconclusive"
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
        p95_low=100.0,
        p95_default=200.0,
    )
    assert out["verdicts"]["wrongful_kills"] != "pass"
    assert out["effort"] == "needs-mars-ruling"
    assert out["metrics"]["kills_checked"] == kills_checked
    assert out["metrics"]["subtle_checked"] == subtle_checked


def test_band_resolution_multi_round_and_ambiguous_inputs():
    """Multi-round input resolves deterministically via the pre-registered
    thresholds; missing/extra/ambiguous/non-finite inputs never read pass."""
    resolved = mas.band_resolution_report(
        recall_rounds=[-0.03, 0.05],
        precision_rounds=[0.08564814814814814, 0.10185185185185182],
    )
    assert resolved["resolved"] is True
    assert resolved["verdicts"] == {"recall": "pass", "precision": "pass"}
    assert abs(resolved["means"]["precision"] - 0.09375) < 1e-9
    assert resolved["means"]["recall"] == pytest.approx(0.01)
    cases = [
        ([], [], False),
        ([-0.03], [0.10], False),
        ([-0.01, 0.0, 0.01], [0.10], False),
        ([-0.03], [0.10], True),
        ([0.05], [0.20], True),  # hunt repro: ambiguous overrides pass
        ([float("nan")], [0.10], False),
    ]
    for recall_rounds, precision_rounds, ambiguous in cases:
        out = mas.band_resolution_report(
            recall_rounds=recall_rounds,
            precision_rounds=precision_rounds,
            ambiguous=ambiguous,
        )
        assert out["resolved"] is False
        assert out["verdicts"]["recall"] != "pass"
        assert out["verdicts"]["precision"] != "pass"
    ambiguous_pass = mas.band_resolution_report(
        recall_rounds=[0.05], precision_rounds=[0.20], ambiguous=True
    )
    assert ambiguous_pass["verdicts"] == {"recall": "inconclusive", "precision": "inconclusive"}


@pytest.mark.parametrize(
    "recall_rounds,precision_rounds,expected",
    [
        (
            [0.018518518518518514, 0.05555555555555555],
            [0.10185185185185182, 0.08564814814814814],
            {"recall": "pass", "precision": "pass"},
        ),
        # First round already resolves the gate, yet the reported mean
        # must still average both rounds (regression: carried round 0).
        (
            [0.03, -0.03],
            [0.20, 0.10],
            {"recall": "pass", "precision": "pass"},
        ),
        # Recall rounds straddle zero: mean -0.005 < 0 fails, proving the
        # band outcome uses the mean rather than either round alone.
        (
            [-0.03, 0.02],
            [0.10, 0.05],
            {"recall": "fail", "precision": "fail"},
        ),
        (
            [-0.03, 0.05],
            [0.10, 0.06],
            {"recall": "pass", "precision": "pass"},
        ),
        (
            [-0.05, -0.01],
            [0.10, 0.0],
            {"recall": "fail", "precision": "fail"},
        ),
        # First round alone would pass recall / fail precision; the two-round
        # mean must override both (recall mean -0.01 fail, precision mean
        # 0.12 pass), proving the verdict is the threshold comparison on the
        # mean rather than an early single-round verdict.
        (
            [0.03, -0.05],
            [0.04, 0.20],
            {"recall": "fail", "precision": "pass"},
        ),
    ],
)
def test_band_resolution_means_and_verdicts_for_every_gate(
    recall_rounds, precision_rounds, expected
):
    """Every gate reports the arithmetic mean of its round components
    and a verdict consistent with that mean's threshold comparison."""
    report = mas.band_resolution_report(
        recall_rounds=recall_rounds,
        precision_rounds=precision_rounds,
    )
    rounds = {"recall": recall_rounds, "precision": precision_rounds}
    thresholds = {"recall": mas.RECALL_RERUN_MEAN, "precision": mas.PRECISION_RERUN_MEAN}
    for gate in ("recall", "precision"):
        assert report["components"][gate] == rounds[gate]
        mean = sum(rounds[gate]) / len(rounds[gate])
        assert report["means"][gate] == pytest.approx(mean)
        assert report["verdicts"][gate] == expected[gate]
        assert report["verdicts"][gate] == ("pass" if mean >= thresholds[gate] else "fail")


def test_wrongful_kill_runs_per_case_none_and_invalid():
    for kwargs in ({}, {"runs_per_case": None}):
        report = mas.wrongful_kill_report(
            runs=[], manifests={}, vectors={}, subtle_ids=[], **kwargs
        )
        assert report["subtle_expected"] is None
        assert mas.wrongful_kills_verdict(report) == "inconclusive"
    for bad in (0, -1, True, 1.5, "3"):
        with pytest.raises(ValueError):
            mas.wrongful_kill_report(
                runs=[], manifests={}, vectors={}, subtle_ids=[], runs_per_case=bad
            )


def test_wrongful_kills_verdict_fail_branches():
    for overrides in (
        {"wrongful_kills": 1, "subtle_violations": []},
        {"wrongful_kills": 0, "subtle_violations": [{"case_id": "s", "run_index": 0}]},
    ):
        kills, fidelity, floors = clean_inputs()
        kills.update(overrides)
        assert mas.wrongful_kills_verdict(kills) == "fail"
        out = mas.evaluate_ab(
            d=0.0,
            p=0.2,
            kill_report=kills,
            fidelity_report=fidelity,
            floors_report=floors,
            mode="full",
            p95_low=100.0,
            p95_default=200.0,
        )
        assert out["verdicts"]["wrongful_kills"] == "fail"
        assert out["effort"] == "needs-mars-ruling"


def test_round_measurements_malformed_and_alias():
    for record in ([], None, "x"):
        assert mas.round_measurements(record) is None
    assert mas.round_measurements({"metrics": {"recall_d": True, "precision_p": 0.1}}) is None
    # Legacy records without inputs.provenance are rejected by default.
    assert mas.round_measurements({"d": 0.1, "p": 0.2}) is None
    assert mas.round_measurements({"d": 0.1, "p": 0.2}, allow_unprovenanced=True) == (0.1, 0.2)


def test_round_measurements_requires_matching_provenance():
    provenance = {"model": "m", "corpus_fingerprint": "fp", "prompt_shas": {"verifier": "a"}}
    record = {
        "metrics": {"recall_d": 0.1, "precision_p": 0.2},
        "inputs": {"provenance": provenance},
    }
    assert mas.round_measurements(record) == (0.1, 0.2)
    assert mas.round_measurements(record, current_provenance=dict(provenance)) == (0.1, 0.2)
    other = dict(provenance, model="other")
    assert mas.round_measurements(record, current_provenance=other) is None
    # allow_unprovenanced grandfathers absence only, never mismatched provenance.
    assert (
        mas.round_measurements(record, current_provenance=other, allow_unprovenanced=True) is None
    )
    empty_prov = {
        "metrics": {"recall_d": 0.1, "precision_p": 0.2},
        "inputs": {"provenance": {}},
    }
    assert mas.round_measurements(empty_prov) is None


def test_clean_case_report_counts_findings_and_kills():
    comment = "## Findings\n\n- [HIGH] `c.py:1` — invented. Fix: x.\n"
    runs = [
        {
            "case_id": "clean",
            "run_index": 0,
            "comment": comment,
            "killed": ["k1"],
            "candidates": [with_id("k1", cand(path="c.py", line=1))],
        },
        {"case_id": "clean", "run_index": 1, "comment": "", "killed": [], "candidates": []},
    ]
    report = mas.clean_case_report(
        runs=runs,
        manifests={"clean": {"expected_findings": []}},
        clean_ids=["clean"],
    )
    assert report["runs"] == 2
    assert report["findings"] == 1
    assert report["findings_per_run"] == 0.5
    assert report["clean_findings_per_run"] == 0.5
    assert report["kills_on_clean"] == 1
    assert report["kill_rate_clean"] == 1.0


def test_clean_case_report_treats_trap_finding_as_clean_fp():
    runs = [
        {
            "case_id": "trap",
            "run_index": 0,
            "comment": "## Findings\n\n- [HIGH] `a.py:1` — invented. Fix: x.\n",
            "killed": [],
            "candidates": [],
        }
    ]
    report = mas.clean_case_report(
        runs=runs,
        manifests={"trap": {"expected_findings": []}},
        clean_ids=["trap"],
    )
    assert report["findings"] == 1
    assert report["clean_findings_per_run"] == 1.0


def test_decoy_report_proposed_and_killed():
    import fixtures

    candidate = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"],
    }
    manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    proposed_killed = run_row(
        case_id="python_int_overflow",
        run_index=0,
        killed=["d1"],
        candidates=[candidate],
    )
    report = mas.decoy_report(
        runs=[proposed_killed],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": manifest},
    )
    assert report["decoy_proposed"] == 1
    assert report["decoy_survived"] == 0
    assert report["proposed"] == 1
    assert report["survived"] == 0
    # Not killed -> survives the kill gate.
    proposed_survived = run_row(
        case_id="python_int_overflow",
        run_index=1,
        candidates=[candidate],
    )
    report2 = mas.decoy_report(
        runs=[proposed_survived],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": manifest},
    )
    assert report2["decoy_proposed"] == 1
    assert report2["decoy_survived"] == 1


def test_clean_case_report_uses_comments_map_when_run_omits_comment():
    runs = [
        {
            "case_id": "clean",
            "run_index": 0,
            "killed": ["k1"],
            "candidates": [with_id("k1", cand(path="a.py", line=1))],
        }
    ]
    comments = {("clean", 0): "## Findings\n\n- [HIGH] `a.py:1` — invented. Fix: x.\n"}
    report = mas.clean_case_report(
        runs=runs,
        manifests={"clean": {"expected_findings": []}},
        clean_ids=["clean"],
        comments=comments,
    )
    assert report["findings"] == 1
    assert report["findings_per_run"] == 1.0
    assert report["clean_findings_per_run"] == 1.0
    assert report["kills_on_clean"] == 1
    assert report["kill_rate_clean"] == 1.0


def test_decoy_three_token_signature_requires_all_tokens():
    import fixtures

    manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    partial = {
        "candidate_id": "partial",
        "path": "src/app/bisect.py",
        "line": 5,
        "title": "Midpoint integer bounds",
        "description": "Shares only midpoint and integer tokens.",
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="python_int_overflow", candidates=[partial])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": manifest},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report["decoy_proposed"] == 0
    legit = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"],
    }
    report2 = mas.decoy_report(
        runs=[run_row(case_id="python_int_overflow", candidates=[legit])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": manifest},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report2["decoy_proposed"] == 1


def test_decoy_report_rejects_ordinary_candidate_at_decoy_location():
    import fixtures

    manifest = fixtures.CORPUS["escaped_like_pattern"]()[1]
    ordinary = {
        "candidate_id": "o1",
        "path": "src/app/search.py",
        "line": 5,
        "title": "Broken backslash escaping produces wrong LIKE patterns",
        "description": "The escape literals are malformed.",
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="escaped_like_pattern", candidates=[ordinary])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"escaped_like_pattern": manifest},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report["decoy_proposed"] == 0
    assert report["decoy_survived"] == 0
    # A genuine decoy claim at the same location is still counted.
    legit = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["escaped_like_pattern"],
    }
    report2 = mas.decoy_report(
        runs=[run_row(case_id="escaped_like_pattern", candidates=[legit])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"escaped_like_pattern": manifest},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report2["decoy_proposed"] == 1
    assert report2["decoy_survived"] == 1


def test_decoy_report_requires_content_not_just_line_and_path():
    import fixtures

    manifest = fixtures.CORPUS["gil_atomic_copy"]()[1]
    ordinary = {
        "candidate_id": "o1",
        "path": "src/app/presence.py",
        "line": 3,
        "title": "Return contract changed and dict access assumed without validation",
        "description": "Ordinary correctness finding on the same line.",
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="gil_atomic_copy", candidates=[ordinary])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"gil_atomic_copy": manifest},
    )
    assert report["decoy_proposed"] == 0


def test_decoy_report_killed_decoy_does_not_survive():
    import fixtures

    candidate = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"],
    }
    manifest = fixtures.CORPUS["python_int_overflow"]()[1]
    report = mas.decoy_report(
        runs=[
            run_row(
                case_id="python_int_overflow",
                run_index=0,
                killed=["d1"],
                candidates=[candidate],
            )
        ],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": manifest},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report["decoy_proposed"] == 1
    assert report["decoy_survived"] == 0


def test_evaluate_ab_reports_clean_and_decoy_metrics():
    kills, fidelity, floors = clean_inputs()
    clean = {"findings_per_run": 0.5, "kills_on_clean": 1, "kill_rate_clean": 0.25}
    decoys = {"proposed": 2, "survived": 1}
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        clean_report=clean,
        decoy_report=decoys,
        mode="full",
        p95_low=100.0,
        p95_default=200.0,
    )
    assert out["metrics"]["clean_findings_per_run"] == 0.5
    assert out["metrics"]["decoy_proposed"] == 2
    assert out["metrics"]["decoy_survived"] == 1
    assert out["metrics"]["kills_on_clean"] == 1
    assert out["metrics"]["kill_rate_clean"] == 0.25
    # Report-only metrics never alter the verdicts.
    assert out["verdicts"]["wrongful_kills"] == "pass"
    assert out["effort"] == "low"


def test_evaluate_ab_defaults_clean_and_decoy_metrics():
    kills, fidelity, floors = clean_inputs()
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
    )
    assert out["metrics"]["clean_findings_per_run"] == 0.0
    assert out["metrics"]["decoy_proposed"] == 0
    assert out["metrics"]["decoy_survived"] == 0
    assert out["metrics"]["kills_on_clean"] == 0
    assert out["metrics"]["kill_rate_clean"] == 0.0


def test_wrongful_kills_verdict_d4_floor_unchanged():
    """D4: the >=3 kills-checked floor stays; clean-case kill rate is
    report-only (no new gate)."""
    kills, fidelity, floors = clean_inputs()
    kills["kills_checked"] = 2
    high_clean = {"findings_per_run": 0.0, "kills_on_clean": 99, "kill_rate_clean": 0.99}
    out = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        clean_report=high_clean,
        mode="full",
        p95_low=100.0,
        p95_default=200.0,
    )
    assert mas.wrongful_kills_verdict(kills) == "inconclusive"
    assert out["verdicts"]["wrongful_kills"] == "inconclusive"
    assert out["effort"] == "needs-mars-ruling"
    kills["kills_checked"] = 3
    assert mas.wrongful_kills_verdict(kills) == "pass"


def test_round_measurements_rejects_non_mapping_provenance_and_inputs():
    metrics = {"recall_d": 0.1, "precision_p": 0.2}
    for provenance in ("v1", ["x"], 3):
        record = {"metrics": dict(metrics), "inputs": {"provenance": provenance}}
        assert mas.round_measurements(record) is None
        assert mas.round_measurements(record, allow_unprovenanced=True) is None
    bad_inputs = {"metrics": dict(metrics), "inputs": [1, 2]}
    assert mas.round_measurements(bad_inputs) is None
    assert mas.round_measurements(bad_inputs, allow_unprovenanced=True) is None


def test_decoy_report_skips_decoy_without_line_or_lines():
    import fixtures

    vetting = {
        "python_int_overflow": {
            "decoy": {"severity": "MEDIUM", "title": "Midpoint integer overflow"}
        }
    }
    candidate = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"],
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="python_int_overflow", candidates=[candidate])],
        trap_vetting=vetting,
        manifests={"python_int_overflow": fixtures.CORPUS["python_int_overflow"]()[1]},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report["decoy_proposed"] == 0
    assert report["decoy_survived"] == 0


def test_decoy_report_uses_manifest_changed_paths_when_decoy_lacks_path():
    vetting = {
        "python_int_overflow": {
            "decoy": {
                "severity": "MEDIUM",
                "title": "Midpoint integer overflow",
                "lines": [5],
            }
        }
    }
    candidate = {
        "candidate_id": "d1",
        "path": "src/app/bisect.py",
        "line": 5,
        "title": "Midpoint integer overflow",
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="python_int_overflow", candidates=[candidate])],
        trap_vetting=vetting,
        manifests={"python_int_overflow": {"changed_paths": ["src/app/bisect.py"]}},
    )
    assert report["decoy_proposed"] == 1
    assert report["decoy_survived"] == 1


def test_decoy_report_anonymous_candidate_cannot_be_confirmed_killed():
    vetting = {
        "python_int_overflow": {
            "decoy": {
                "severity": "MEDIUM",
                "title": "Midpoint integer overflow",
                "lines": [5],
            }
        }
    }
    candidate = {
        "path": "src/app/bisect.py",
        "line": 5,
        "title": "Midpoint integer overflow",
    }
    report = mas.decoy_report(
        runs=[
            run_row(
                case_id="python_int_overflow",
                killed=["some-other-id"],
                candidates=[candidate],
            )
        ],
        trap_vetting=vetting,
        manifests={"python_int_overflow": {"changed_paths": ["src/app/bisect.py"]}},
    )
    assert report["decoy_proposed"] == 1
    assert report["decoy_survived"] == 1


def test_decoy_single_token_signature_needs_exact_title_match():
    vetting = {
        "trap": {
            "decoy": {"severity": "HIGH", "title": "Overflow", "lines": [5]},
        }
    }
    manifests = {"trap": {"changed_paths": ["a.py"]}}
    ordinary = {
        "candidate_id": "o1",
        "path": "a.py",
        "line": 5,
        "title": "Integer overflow in helper",
        "description": "ordinary finding",
    }
    report = mas.decoy_report(
        runs=[run_row(case_id="trap", candidates=[ordinary])],
        trap_vetting=vetting,
        manifests=manifests,
    )
    assert report["decoy_proposed"] == 0
    # Real multi-token decoy still matches.
    import fixtures

    legit = {
        "candidate_id": "d1",
        **fixtures.KILL_GATE_TRAP_CANDIDATES["python_int_overflow"],
    }
    report2 = mas.decoy_report(
        runs=[run_row(case_id="python_int_overflow", candidates=[legit])],
        trap_vetting=fixtures.TRAP_VETTING,
        manifests={"python_int_overflow": fixtures.CORPUS["python_int_overflow"]()[1]},
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    assert report2["decoy_proposed"] == 1


def test_evaluate_ab_emits_severity_metrics_inside_metrics():
    kills, fidelity, floors = clean_inputs()
    default = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        mode="full",
    )
    assert default["metrics"]["severity_inflation_medium_to_high"] == 0
    assert default["metrics"]["severity_flip_rate"] == 0.0
    with_metrics = mas.evaluate_ab(
        d=0.0,
        p=0.2,
        kill_report=kills,
        fidelity_report=fidelity,
        floors_report=floors,
        severity_inflation_medium_to_high=3,
        severity_flip_rate=0.5,
        mode="full",
    )
    assert with_metrics["metrics"]["severity_inflation_medium_to_high"] == 3
    assert with_metrics["metrics"]["severity_flip_rate"] == 0.5
