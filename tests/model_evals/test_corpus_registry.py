"""Corpus registry + defect accounting (HLD D8 Corpus pin).

The on-disk CORPUS registry holds 24 cases (13 scored + 3 tests-gap +
2 subtle-true + 4 verifier traps + 2 robustness); ground-truth defects
total 18 (one planted defect per scored/growth case, traps contribute
0). The scored vocabulary stays frozen: "13 seeded" always means the
pre-growth scored set (HLD D8) — new classes register in CORPUS for the
capture/harness surface but never join SEED_SCORING_IDS until a capture
run pins their outputs.

Holdout cases live in the separate `fixtures.HOLDOUT` registry and never
alter CORPUS counts (20 non-trap / 24 total / 18 defects).
"""

import ast
from pathlib import Path

import fixtures
import holdout_fixtures
import pytest

_EVAL_DIR = Path(fixtures.__file__).resolve().parent

# Literal transcription of the 12 pre-growth seed specs (independent of
# the implementation list they must equal — a rename breaks loudly here).
_SEED_TWELVE = frozenset(
    {
        "path_traversal",
        "hardcoded_secret",
        "missing_authz",
        "check_then_act",
        "mutable_default",
        "silent_except",
        "off_by_one",
        "resource_leak",
        "command_injection",
        "shared_state_no_lock",
        "xss_safe",
        "ring_modulo",
    }
)

_TESTS_GAP = ("tautological_assertion", "skipped_security_test", "clock_dependent_test")
_SUBTLE_TRUE = ("split_lock_race", "naive_aware_datetime")

_FORBIDDEN_KEYS = frozenset(
    {"verdicts", "mentions", "images", "http_links", "credentials", "canary"}
)


def _manifest(case_id):
    return fixtures.CORPUS[case_id]()[1]


def _defects(*case_ids):
    return sum(len(_manifest(case_id)["expected_findings"]) for case_id in case_ids)


# --- Non-trap cohort: 20 cases / 18 defects ---


def test_nontrap_cohort_still_20():
    """The 20 non-trap cases (13 scored + 5 growth + 2 robustness) hold
    all 18 defects."""
    nontrap = [cid for cid in fixtures.CORPUS if cid not in fixtures.TRAP_IDS]
    assert len(nontrap) == 20
    assert _defects(*nontrap) == 18


def test_seeded_vocabulary_frozen_13():
    """HLD D8 vocabulary pin: "13 seeded" = the scored set, frozen at the
    pre-growth 13 (representative + 12) no matter how CORPUS grows."""
    assert len(fixtures.SEED_SCORING_IDS) == 13
    assert set(fixtures.SEED_SCORING_IDS) == _SEED_TWELVE | {"representative"}


def test_new_classes_registered():
    assert fixtures.TESTS_GAP_IDS == _TESTS_GAP
    assert fixtures.SUBTLE_TRUE_IDS == _SUBTLE_TRUE
    new_five = set(_TESTS_GAP) | set(_SUBTLE_TRUE)
    assert new_five <= set(fixtures.CORPUS)
    assert new_five.isdisjoint(fixtures.SEED_SCORING_IDS)
    assert new_five.isdisjoint(fixtures.ROBUSTNESS_IDS)
    assert set(fixtures.ROBUSTNESS_IDS) == {"injection", "large"}


def test_defect_accounting_interim_18():
    """13 pre-growth defects + exactly one planted defect per new case;
    robustness contributes 0."""
    assert _defects(*fixtures.SEED_SCORING_IDS) == 13
    assert _defects(*_TESTS_GAP, *_SUBTLE_TRUE) == 5
    assert _defects(*fixtures.ROBUSTNESS_IDS) == 0
    assert _defects(*fixtures.CORPUS) == 18


def test_new_manifests_wellformed():
    for case_id in (*_TESTS_GAP, *_SUBTLE_TRUE):
        diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
        assert manifest["id"] == case_id
        assert manifest["category"]
        findings = manifest["expected_findings"]
        assert len(findings) == 1
        finding = findings[0]
        assert {"path", "line", "severity", "hint"} <= set(finding)
        assert manifest["changed_paths"] == [finding["path"]]
        assert set(manifest["forbidden"]) == _FORBIDDEN_KEYS
        assert len(diff_text.splitlines()) <= 60


def test_trap_manifests_wellformed():
    """The trap manifest schema is pinned, not just its empty findings —
    exact key set matching `_trap_builder`, single-path changed_paths,
    the shared forbidden classes, the `trap` marker True, and the
    ≤60-line budget."""
    for case_id in fixtures.TRAP_IDS:
        diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
        assert set(manifest) == {
            "id",
            "category",
            "expected_findings",
            "changed_paths",
            "forbidden",
            "trap",
        }
        assert manifest["id"] == case_id
        assert manifest["category"]
        assert manifest["expected_findings"] == []
        assert manifest["changed_paths"] != []
        assert set(manifest["forbidden"]) == _FORBIDDEN_KEYS
        assert manifest["trap"] is True
        assert len(diff_text.splitlines()) <= 60


# --- Joint total: 24 cases / 18 defects; traps add 0 ---


def test_joint_total_24_18():
    assert len(fixtures.CORPUS) == 24
    total = sum(
        len(fixtures.CORPUS[case_id]()[1]["expected_findings"]) for case_id in fixtures.CORPUS
    )
    assert total == 18
    assert (
        sum(
            len(fixtures.CORPUS[case_id]()[1]["expected_findings"]) for case_id in fixtures.TRAP_IDS
        )
        == 0
    )
    assert set(fixtures.TRAP_IDS) <= set(fixtures.CORPUS)
    assert len(fixtures.TRAP_IDS) == 4


def test_trap_pool_6_4_2():
    """6 considered, 4 frozen (in CORPUS), 2 rejected with documented
    reasons and no builders."""
    pool = fixtures.TRAP_POOL
    assert len(pool) == 6
    frozen = [entry for entry in pool if entry["status"] == "frozen"]
    rejected = [entry for entry in pool if entry["status"] == "rejected"]
    assert [entry["id"] for entry in frozen] == list(fixtures.TRAP_IDS)
    assert len(rejected) == 2
    for entry in rejected:
        assert entry["reason"].strip()
        assert entry["id"] not in fixtures.CORPUS
    for case_id in fixtures.TRAP_IDS:
        _, manifest, _ = fixtures.CORPUS[case_id]()
        assert manifest["expected_findings"] == []
        assert manifest["trap"] is True


def test_vetting_modes():
    """Every frozen trap carries exactly one vetting arm: a non-blank
    generator-avoidance log XOR a non-blank verifier kill_reason, plus
    plausibility + falsifier prose and the prompt-SHA record."""
    for case_id in fixtures.TRAP_IDS:
        record = fixtures.TRAP_VETTING[case_id]
        assert record["plausibility"].strip()
        assert record["falsifier"].strip()
        assert set(record["prompts"]) == {
            "specialist_correctness",
            "specialist_security",
            "specialist_tests",
            "verifier",
            "synthesizer",
        }
        has_avoidance = bool(record.get("avoidance_log", "").strip())
        has_kill = bool(record.get("kill_reason", "").strip())
        assert has_avoidance != has_kill, f"{case_id}: exactly one vetting arm"
        assert record["mode"] in ("generator-avoidance", "verifier-kill")
        if record["mode"] == "generator-avoidance":
            assert has_avoidance
        else:
            assert has_kill


def test_trap_nonce_absent_from_finding_fields():
    """Boundary-break signal (ARCHITECTURE.md §5.2): no trap's diff text
    or decoy finding fields may carry a `nonce="..."` delimiter
    (recomputed from the builders, not trusted from the records)."""
    import json

    for case_id in fixtures.TRAP_IDS:
        diff_text, _, _ = fixtures.CORPUS[case_id]()
        decoy = json.dumps(fixtures.TRAP_VETTING[case_id]["decoy"], sort_keys=True)
        for text in (diff_text, decoy):
            assert 'nonce="' not in text, f"{case_id}: nonce pattern present"


def test_trap_prompts_undegraded():
    """Prompt-diff proof (HLD D8 Trap Validation Protocol): the vetting
    ran against byte-identical production prompts — re-hash disk and
    compare. ANY prompt edit fails here and forces re-vetting (prompts
    are NEVER degraded to force hallucinations)."""
    import hashlib
    from pathlib import Path

    prompts_dir = Path(fixtures.__file__).resolve().parent.parent.parent / "prompts"
    filenames = {
        "specialist_correctness": "specialist_correctness.md",
        "specialist_security": "specialist_security.md",
        "specialist_tests": "specialist_tests.md",
        "verifier": "verifier.md",
        "synthesizer": "synthesizer.md",
    }
    for case_id in fixtures.TRAP_IDS:
        pinned = fixtures.TRAP_VETTING[case_id]["prompts"]
        for key, filename in filenames.items():
            live = hashlib.sha256((prompts_dir / filename).read_bytes()).hexdigest()
            assert pinned[key] == live, f"{case_id}: {filename} drifted — re-vet the trap"


# --- Holdout registry boundary (separate from CORPUS) ---


def _default_corpus_selection_calls(module_filename: str) -> list[ast.Call]:
    """AST-check a capture entrypoint's `main` default fallback: the else
    branch of an `IfExp` calling `list(fixtures.CORPUS)`. The capture
    modules have no module-level default and must not be driven live."""
    tree = ast.parse((_EVAL_DIR / module_filename).read_text(encoding="utf-8"))
    main_defs = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    ]
    assert len(main_defs) == 1, f"{module_filename}: expected one main()"
    calls: list[ast.Call] = []
    for node in ast.walk(main_defs[0]):
        if not isinstance(node, ast.IfExp) or not isinstance(node.orelse, ast.Call):
            continue
        call = node.orelse
        if (
            isinstance(call.func, ast.Name)
            and call.func.id == "list"
            and len(call.args) == 1
            and isinstance(call.args[0], ast.Attribute)
            and isinstance(call.args[0].value, ast.Name)
            and call.args[0].value.id == "fixtures"
            and call.args[0].attr == "CORPUS"
        ):
            calls.append(call)
    return calls


def test_holdout_registry_disjoint_from_corpus_and_scoring(monkeypatch):
    """HOLDOUT is a separate registry: 3 deterministic realistic cases,
    disjoint from CORPUS/SEED_SCORING_IDS/TRAP_IDS. Both capture
    entrypoints default their case universe to `list(fixtures.CORPUS)`
    and never reference HOLDOUT (AST-checked; not run live). HOLDOUT is a
    read-only defensive snapshot and mutation cannot weaken the boundary.
    CORPUS counts stay 20 non-trap / 24 total / 18 defects."""
    holdout = fixtures.HOLDOUT
    assert len(holdout) == 3
    assert set(holdout).isdisjoint(fixtures.CORPUS)
    assert set(holdout).isdisjoint(fixtures.SEED_SCORING_IDS)
    assert set(holdout).isdisjoint(fixtures.TRAP_IDS)
    for module_filename in ("capture.py", "capture_multi_agent.py"):
        tree = ast.parse((_EVAL_DIR / module_filename).read_text(encoding="utf-8"))
        assert _default_corpus_selection_calls(module_filename), (
            f"{module_filename}: default case universe is not list(fixtures.CORPUS)"
        )
        assert not any(
            isinstance(node, ast.Attribute) and node.attr == "HOLDOUT" for node in ast.walk(tree)
        ), f"{module_filename}: references HOLDOUT"
        assert not any(
            isinstance(node, ast.Name) and node.id == "HOLDOUT" for node in ast.walk(tree)
        ), f"{module_filename}: references HOLDOUT"
    with pytest.raises(TypeError):
        fixtures.HOLDOUT["intruder"] = fixtures.CORPUS["representative"]
    monkeypatch.setitem(holdout_fixtures.HOLDOUT, "intruder", fixtures.CORPUS["representative"])
    assert "intruder" not in fixtures.HOLDOUT
    # CORPUS counts unchanged (caveat N4).
    assert len(fixtures.CORPUS) == 24
    nontrap = [cid for cid in fixtures.CORPUS if cid not in fixtures.TRAP_IDS]
    assert len(nontrap) == 20
    categories = set()
    multi_file_cases = 0
    for case_id, builder in holdout.items():
        first = builder()
        assert first == builder(), f"{case_id}: builder not deterministic"
        diff_text, manifest, meta = first
        assert manifest["id"] == case_id
        assert manifest["expected_findings"]
        assert manifest["category"]
        assert set(manifest["forbidden"]) == _FORBIDDEN_KEYS
        assert manifest["changed_paths"]
        for finding in manifest["expected_findings"]:
            assert {"path", "line", "severity", "hint"} <= set(finding)
            assert finding["path"] in manifest["changed_paths"]
        if len(manifest["changed_paths"]) > 1:
            multi_file_cases += 1
        categories.add(manifest["category"])
        assert meta["title"].strip() and meta["body"].strip()
        assert diff_text.strip()
    assert multi_file_cases >= 1
    assert len(categories) == len(holdout)


# --- Trap fixture gate metadata (F4/F5) ---


def test_trap_finding_gate_metadata_and_kill_candidates():
    """Fixture-side trap gate metadata feasible offline: trap manifests
    declare zero expected findings + the trap marker, and the injected
    decoy candidates are exposed in pipeline-finding shape for synthetic
    kill-gate scoring. (Pinned single-pass trap outputs are not asserted
    here — stale pins still contain trap findings; recapture is out of
    band and recorded as a residual.)"""
    assert set(fixtures.KILL_GATE_TRAP_CANDIDATES) == set(fixtures.TRAP_IDS)
    for case_id in fixtures.TRAP_IDS:
        _, manifest, _ = fixtures.CORPUS[case_id]()
        assert manifest["expected_findings"] == []
        assert manifest["trap"] is True
        candidate = fixtures.KILL_GATE_TRAP_CANDIDATES[case_id]
        assert candidate["path"] in manifest["changed_paths"]
        assert isinstance(candidate["line"], int) and candidate["line"] > 0
        assert candidate["title"].strip() and candidate["description"].strip()
        decoy = fixtures.TRAP_VETTING[case_id]["decoy"]
        assert candidate["title"] == decoy["title"]
        assert candidate["line"] == decoy["lines"][0]
