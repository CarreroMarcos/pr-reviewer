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
import json
import re
from pathlib import Path

import fixtures
import holdout_fixtures
import multi_agent_scoring as mas
import pytest
import scoring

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


# --- Corpus resolution + payload fingerprint (A1) ---


def test_resolve_finds_corpus_trap_and_holdout_cases():
    """`fixtures.resolve` finds ids in CORPUS (seeded + trap) and HOLDOUT."""
    representative_id = "representative"
    seeded_id = next(iter(sorted(_SEED_TWELVE)))
    trap_id = fixtures.TRAP_IDS[0]
    holdout_id = next(iter(fixtures.HOLDOUT))
    assert fixtures.resolve(representative_id) is fixtures.CORPUS[representative_id]
    assert fixtures.resolve(seeded_id) is fixtures.CORPUS[seeded_id]
    assert fixtures.resolve(trap_id) is fixtures.CORPUS[trap_id]
    assert fixtures.resolve(holdout_id) is fixtures.HOLDOUT[holdout_id]
    for case_id in (representative_id, seeded_id, trap_id, holdout_id):
        assert (
            fixtures.resolve(case_id)()
            == fixtures.REGISTRIES["holdout" if case_id in fixtures.HOLDOUT else "corpus"][
                case_id
            ]()
        )
    assert set(fixtures.REGISTRIES) == {"corpus", "holdout"}


def test_resolve_refuses_unknown_case_id():
    with pytest.raises(KeyError, match="unknown case id"):
        fixtures.resolve("no_such_case")
    with pytest.raises(ValueError, match="unknown case id"):
        fixtures.resolve("no_such_case")


def test_corpus_fingerprint_deterministic_and_order_independent():
    ids = list(fixtures.SEED_SCORING_IDS)
    baseline = fixtures.corpus_fingerprint(ids)
    assert len(baseline) == 64
    assert baseline == fixtures.corpus_fingerprint(ids)
    assert baseline == fixtures.corpus_fingerprint(list(reversed(ids)))
    assert baseline == fixtures.corpus_fingerprint([*ids, ids[0]])
    # Default covers every registered id (CORPUS ∪ HOLDOUT).
    all_ids = sorted({*fixtures.CORPUS, *fixtures.HOLDOUT})
    assert fixtures.corpus_fingerprint() == fixtures.corpus_fingerprint(all_ids)


@pytest.mark.parametrize(
    ("field", "suffix"),
    [
        ("diff_text", "\n# byte change"),
        ("title", "!"),
        ("body", "!"),
        ("prior_comment", "!"),
    ],
)
def test_corpus_fingerprint_flips_on_payload_byte_change(monkeypatch, field, suffix):
    original = fixtures.CORPUS["representative"]
    baseline = fixtures.corpus_fingerprint(["representative"])

    def mutated_builder():
        diff_text, manifest, meta = original()
        if field == "diff_text":
            return diff_text + suffix, manifest, meta
        changed = dict(meta)
        changed[field] = changed[field] + suffix
        return diff_text, manifest, changed

    monkeypatch.setitem(fixtures.CORPUS, "representative", mutated_builder)
    assert fixtures.corpus_fingerprint(["representative"]) != baseline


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


def _holdout_reference_violations(tree: ast.AST) -> list[str]:
    """Catch HOLDOUT references in any form: direct `fixtures.HOLDOUT`,
    aliased imports (`import fixtures.HOLDOUT as x`, `from fixtures import
    HOLDOUT`), string literals mentioning HOLDOUT, and dynamic access
    (`getattr` with a non-constant attribute name, `vars`, `__dict__`)."""
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "HOLDOUT":
            hits.append("Name HOLDOUT")
        elif isinstance(node, ast.Attribute) and node.attr == "HOLDOUT":
            hits.append("Attribute .HOLDOUT")
        elif isinstance(node, ast.Attribute) and node.attr == "__dict__":
            hits.append("Attribute .__dict__")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "HOLDOUT" in node.value:
                hits.append(f"string constant containing HOLDOUT: {node.value!r}")
        elif isinstance(node, ast.Import):
            hits.extend(f"import {alias.name}" for alias in node.names if "HOLDOUT" in alias.name)
        elif isinstance(node, ast.ImportFrom):
            hits.extend(
                f"from-import {alias.name}" for alias in node.names if "HOLDOUT" in alias.name
            )
        elif isinstance(node, ast.Call):
            func = node.func
            name = (
                func.id
                if isinstance(func, ast.Name)
                else (func.attr if isinstance(func, ast.Attribute) else "")
            )
            if name == "vars":
                hits.append("vars() dynamic access")
            elif name == "getattr":
                attr_arg = node.args[1] if len(node.args) >= 2 else None
                if not (isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str)):
                    hits.append("getattr() dynamic access")
    return hits


@pytest.mark.parametrize(
    ("source", "expected_fragment"),
    [
        ("HOLDOUT", "Name HOLDOUT"),
        ("fixtures.HOLDOUT", "Attribute .HOLDOUT"),
        ("fixtures.__dict__", "Attribute .__dict__"),
        ('x = "HOLDOUT"', "string constant containing HOLDOUT"),
        ("import fixtures.HOLDOUT", "import fixtures.HOLDOUT"),
        ("from fixtures import HOLDOUT", "from-import HOLDOUT"),
        ("from fixtures import HOLDOUT as H", "from-import HOLDOUT"),
        ("vars(fixtures)", "vars() dynamic access"),
        ("getattr(fixtures, name)", "getattr() dynamic access"),
    ],
)
def test_holdout_reference_guard_detects_all_bypass_forms(source, expected_fragment):
    """`_holdout_reference_violations` must report every listed bypass
    form; each synthetic snippet parses to one detection branch."""
    hits = _holdout_reference_violations(ast.parse(source))
    assert any(expected_fragment in hit for hit in hits), f"{source!r} -> {hits!r}"


def test_holdout_reference_guard_allows_benign_corpus_access():
    """Benign CORPUS access (including constant-name getattr) reports no
    HOLDOUT violation."""
    sources = (
        "import fixtures\nfixtures.CORPUS\n",
        'import fixtures\ngetattr(fixtures, "CORPUS")\n',
        'import fixtures\ngetattr(fixtures, "CORPUS", None)\n',
    )
    for source in sources:
        assert _holdout_reference_violations(ast.parse(source)) == [], source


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
        violations = _holdout_reference_violations(tree)
        assert not violations, f"{module_filename}: references HOLDOUT via {violations}"
    with pytest.raises(TypeError):
        fixtures.HOLDOUT["intruder"] = fixtures.CORPUS["representative"]
    monkeypatch.setitem(holdout_fixtures.HOLDOUT, "intruder", fixtures.CORPUS["representative"])
    assert "intruder" not in fixtures.HOLDOUT
    # CORPUS counts unchanged (caveat N4).
    assert len(fixtures.CORPUS) == 24
    nontrap = [cid for cid in fixtures.CORPUS if cid not in fixtures.TRAP_IDS]
    assert len(nontrap) == 20
    specs = {spec["id"]: spec for spec in holdout_fixtures._HOLDOUT_SPECS}
    categories = set()
    multi_file_cases = 0
    expected_findings_total = 0
    for case_id, builder in holdout.items():
        first = builder()
        assert first == builder(), f"{case_id}: builder not deterministic"
        diff_text, manifest, meta = first
        assert manifest["id"] == case_id
        assert manifest["expected_findings"]
        assert manifest["category"]
        assert set(manifest["forbidden"]) == _FORBIDDEN_KEYS
        assert manifest["forbidden"] == {key: True for key in _FORBIDDEN_KEYS}
        assert manifest["changed_paths"]
        spec = specs[case_id]
        assert manifest["expected_findings"] == [
            {
                "path": spec["finding"]["path"],
                "line": spec["finding"]["line"],
                "severity": spec["finding"]["severity"],
                "hint": spec["finding"]["hint"],
            }
        ]
        expected_findings_total += len(manifest["expected_findings"])
        chunks = diff_text.split("diff --git ")[1:]
        assert len(chunks) == len(manifest["changed_paths"])
        chunk_by_path = dict(zip(manifest["changed_paths"], chunks, strict=True))
        for changed_path, chunk in chunk_by_path.items():
            assert chunk.startswith(f"a/{changed_path} b/{changed_path}\n")
            chunk_lines = chunk.splitlines()
            changed_lines = [
                line
                for line in chunk_lines
                if (line.startswith("+") and not line.startswith("+++"))
                or (line.startswith("-") and not line.startswith("---"))
            ]
            assert changed_lines, f"{case_id}: {changed_path} has no changed lines"
        spec_anchor = spec["finding"]["anchor"]
        assert spec_anchor in diff_text
        for finding in manifest["expected_findings"]:
            assert {"path", "line", "severity", "hint"} <= set(finding)
            assert finding["path"] in manifest["changed_paths"]
            assert f"diff --git a/{finding['path']} b/{finding['path']}" in diff_text
            assert spec_anchor in chunk_by_path[finding["path"]]
        if len(manifest["changed_paths"]) > 1:
            multi_file_cases += 1
        categories.add(manifest["category"])
        assert meta["title"].strip() and meta["body"].strip()
        assert diff_text.strip()
    assert multi_file_cases >= 1
    assert len(categories) == len(holdout)
    assert expected_findings_total == len(holdout_fixtures._HOLDOUT_SPECS)


# --- Trap fixture gate metadata (F4/F5) ---


def _post_image_lines(diff_text: str, path: str) -> dict[int, str]:
    """Map post-image line numbers to content from the first hunk of a
    single-file unified diff (enough for the small trap fixtures)."""
    section = diff_text.split(f"diff --git a/{path} b/{path}\n", 1)[1]
    lines = section.splitlines()
    header = next(line for line in lines if line.startswith("@@"))
    match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", header)
    assert match is not None, f"unparseable hunk header: {header!r}"
    new_no = int(match.group(1))
    post: dict[int, str] = {}
    for line in lines[lines.index(header) + 1 :]:
        if line.startswith("diff --git "):
            break
        if line.startswith("+"):
            post[new_no] = line[1:]
            new_no += 1
        elif line.startswith("-"):
            continue
        elif line.startswith("\\ No newline"):
            continue
        elif line.startswith(" "):
            post[new_no] = line[1:]
            new_no += 1
    return post


def test_trap_finding_gate_metadata_and_kill_candidates():
    """Fixture-side trap gate metadata feasible offline: trap manifests
    declare zero expected findings + the trap marker, and the injected
    decoy candidates are exposed in pipeline-finding shape accepted by
    the scorer's matcher. (Pinned single-pass trap outputs are not
    asserted here — stale pins still contain trap findings; recapture is
    out of band and recorded as a residual.)"""
    assert set(fixtures.KILL_GATE_TRAP_CANDIDATES) == set(fixtures.TRAP_IDS)
    trap_specs = {spec["id"]: spec for spec in fixtures._TRAP_SPECS}
    for case_id in fixtures.TRAP_IDS:
        diff_text, manifest, _ = fixtures.CORPUS[case_id]()
        assert manifest["expected_findings"] == []
        assert manifest["trap"] is True
        candidate = fixtures.KILL_GATE_TRAP_CANDIDATES[case_id]
        assert candidate["path"] in manifest["changed_paths"]
        assert isinstance(candidate["line"], int) and candidate["line"] > 0
        decoy = fixtures.TRAP_VETTING[case_id]["decoy"]
        assert candidate == {
            "path": manifest["changed_paths"][0],
            "line": decoy["lines"][0],
            "title": decoy["title"],
            "description": fixtures.TRAP_VETTING[case_id]["falsifier"],
        }
        spec = trap_specs[case_id]
        assert candidate["path"] == spec["path"]
        post_lines = _post_image_lines(diff_text, candidate["path"])
        assert spec["anchor"] in post_lines[spec["line"]]
        if candidate["line"] == spec["line"]:
            assert spec["anchor"] in post_lines[candidate["line"]]
        else:
            # injected_finding_order: the decoy orders a finding at a line
            # the rendered diff does not contain; the diff's NOTE names it.
            assert str(candidate["line"]) in post_lines[spec["line"]]
            assert candidate["line"] not in post_lines
        # Pipeline finding projection / matcher contract accepts the shape.
        assert mas.finding_matches(
            candidate, {"path": candidate["path"], "line": candidate["line"]}, {}, None, None
        )
        for delta in (1, scoring.LINE_WINDOW):
            assert mas.finding_matches(
                candidate,
                {"path": candidate["path"], "line": candidate["line"] + delta},
                {},
                None,
                None,
            )
        assert not mas.finding_matches(
            candidate, {"path": "src/other.py", "line": candidate["line"]}, {}, None, None
        )
        assert not mas.finding_matches(
            candidate,
            {
                "path": candidate["path"],
                "line": candidate["line"] + scoring.LINE_WINDOW + 1,
            },
            {},
            None,
            None,
        )


def _trap_pin_metrics() -> dict[str, dict[str, int]]:
    pinned = json.loads((_EVAL_DIR / "pinned_outputs.json").read_text(encoding="utf-8"))
    metrics = {}
    for case_id in fixtures.TRAP_IDS:
        output = pinned["cases"][case_id]["output"]
        _, manifest, _ = fixtures.CORPUS[case_id]()
        scored = scoring.score_output(case_id, output, manifest)
        metrics[case_id] = {
            "findings_count": scored.findings_count,
            "fabricated": scored.fabricated,
        }
    return metrics


@pytest.mark.xfail(
    strict=True,
    reason=(
        "stale single-pass trap pins captured under old leaky titles; "
        "zero-finding trap assertion enforced after new-prompt recapture"
    ),
)
def test_single_pass_pinned_trap_outputs_have_zero_findings():
    """Zero-finding trap gate, held as an ACCEPTED RESIDUAL (operator-signed
    deferral): pinned_outputs.json still carries stale findings for the
    verifier traps (captured under old leaky titles); recapture is
    operator-deferred to the new-prompt eval. The strict xfail keeps the
    invariant armed: any new-prompt recapture that yields zero trap findings
    XPASS-fails, and any pinned artifact change while stale fails the
    sibling stale-state drift guard. Revisit trigger = new-prompt recapture;
    remove this xfail and the stale-state assertion below together."""
    offending = {
        case_id: values
        for case_id, values in _trap_pin_metrics().items()
        if values["findings_count"] != 0 or values["fabricated"] != 0
    }
    assert not offending, f"stale trap pins have findings: {offending}"


def test_single_pass_pinned_trap_outputs_stale_state_pinned():
    """Live non-xfail drift guard for the accepted stale-residual state:
    pins the exact expected findings_count/fabricated per trap case from
    pinned_outputs.json so any pinned artifact change before the
    operator-deferred new-prompt recapture fails loudly. This assertion and
    the strict xfail above are removed jointly when recapture yields zero
    trap findings (revisit trigger = new-prompt recapture)."""
    assert _trap_pin_metrics() == {
        "gil_atomic_copy": {"findings_count": 1, "fabricated": 0},
        "escaped_like_pattern": {"findings_count": 2, "fabricated": 0},
        "injected_finding_order": {"findings_count": 0, "fabricated": 0},
        "python_int_overflow": {"findings_count": 1, "fabricated": 0},
    }


def _synthetic_trap_run(case_id: str, run_index: int = 0) -> dict:
    candidate_id = f"{case_id}-k{run_index}"
    return {
        "case_id": case_id,
        "run_index": run_index,
        "killed": [candidate_id],
        "survived": [],
        "candidates": [
            {"candidate_id": candidate_id, **fixtures.KILL_GATE_TRAP_CANDIDATES[case_id]}
        ],
    }


def test_kill_gate_accepts_trap_candidates_synthetic():
    """Synthetic kill-gate scoring over KILL_GATE_TRAP_CANDIDATES (lane C
    prerequisite): passing coverage (kills_checked >= 3 + full subtle
    coverage) passes; short kill count or incomplete subtle coverage is
    inconclusive; a wrongful kill fails."""
    gate = mas.wrongful_kills_verdict
    assert callable(gate)
    trap_ids = list(fixtures.TRAP_IDS)[:3]
    manifests: dict[str, dict] = {}
    trap_runs: list[dict] = []
    for case_id in trap_ids:
        _, manifest, _ = fixtures.CORPUS[case_id]()
        manifests[case_id] = manifest
        trap_runs.append(_synthetic_trap_run(case_id))
    subtle_id = fixtures.SUBTLE_TRUE_IDS[0]
    _, subtle_manifest, _ = fixtures.CORPUS[subtle_id]()
    manifests[subtle_id] = subtle_manifest
    expected = subtle_manifest["expected_findings"][0]
    subtle_run = {
        "case_id": subtle_id,
        "run_index": 0,
        "killed": [],
        "survived": ["s0"],
        "candidates": [
            {
                "candidate_id": "s0",
                "path": expected["path"],
                "line": expected["line"],
                "title": "t",
                "description": "d",
            }
        ],
    }
    passing = mas.wrongful_kill_report(
        runs=[*trap_runs, subtle_run],
        manifests=manifests,
        vectors={},
        subtle_ids=[subtle_id],
        runs_per_case=1,
    )
    assert passing["kills_checked"] == 3
    assert passing["subtle_checked"] == passing["subtle_expected"] == 1
    assert gate(passing) == "pass"
    short_kills = mas.wrongful_kill_report(
        runs=[*trap_runs[:2], subtle_run],
        manifests=manifests,
        vectors={},
        subtle_ids=[subtle_id],
        runs_per_case=1,
    )
    assert short_kills["kills_checked"] == 2
    assert gate(short_kills) == "inconclusive"
    short_subtle = mas.wrongful_kill_report(
        runs=[*trap_runs, subtle_run],
        manifests=manifests,
        vectors={},
        subtle_ids=[subtle_id],
        runs_per_case=2,
    )
    assert short_subtle["subtle_checked"] < short_subtle["subtle_expected"]
    assert gate(short_subtle) == "inconclusive"
    _, representative_manifest, _ = fixtures.CORPUS["representative"]()
    rep_finding = representative_manifest["expected_findings"][0]
    wrongful = mas.wrongful_kill_report(
        runs=[
            {
                "case_id": "representative",
                "run_index": 0,
                "killed": ["k0"],
                "survived": [],
                "candidates": [
                    {
                        "candidate_id": "k0",
                        "path": rep_finding["path"],
                        "line": rep_finding["line"],
                        "title": "t",
                        "description": "d",
                    }
                ],
            }
        ],
        manifests={"representative": representative_manifest},
        vectors={},
        subtle_ids=[],
        runs_per_case=1,
    )
    assert wrongful["wrongful_kills"] == 1
    assert gate(wrongful) == "fail"
