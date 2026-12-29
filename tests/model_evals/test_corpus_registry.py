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
    known = sorted({*fixtures.CORPUS, *fixtures.HOLDOUT})
    holdout_id = next(iter(fixtures.HOLDOUT))
    assert {"representative", holdout_id} <= set(known)
    with pytest.raises(KeyError, match="unknown case id") as excinfo:
        fixtures.resolve("no_such_case")
    message = str(excinfo.value)
    assert "unknown case id 'no_such_case'" in message
    assert f"known ids: {', '.join(known)}" in message
    assert "representative" in message and holdout_id in message
    # UnknownCaseError also remains catchable as ValueError.
    with pytest.raises(ValueError, match="unknown case id"):
        fixtures.resolve("no_such_case")


def test_resolve_refuses_ambiguous_case_id_across_registries(monkeypatch):
    duplicate_id = "representative"
    holdout_id = next(iter(fixtures.HOLDOUT))
    fake_holdout = {**fixtures.HOLDOUT, duplicate_id: fixtures.HOLDOUT[holdout_id]}
    registries = dict(fixtures.REGISTRIES)
    registries["holdout"] = fake_holdout
    monkeypatch.setattr(fixtures, "REGISTRIES", registries)
    with pytest.raises(ValueError, match="ambiguous case id") as excinfo:
        fixtures.resolve(duplicate_id)
    assert str(excinfo.value) == (
        f"ambiguous case id {duplicate_id!r} registered in: corpus, holdout"
    )
    # Non-duplicated ids still resolve while the temporary duplicate exists.
    assert fixtures.resolve(holdout_id) is fixtures.HOLDOUT[holdout_id]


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
    required_keys = {
        "id",
        "category",
        "expected_findings",
        "changed_paths",
        "forbidden",
        "trap",
    }
    for case_id in fixtures.TRAP_IDS:
        diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
        assert required_keys <= set(manifest)
        assert set(manifest) <= required_keys | {"acceptable_findings"}
        assert manifest["id"] == case_id
        assert manifest["category"]
        assert manifest["expected_findings"] == []
        assert manifest["changed_paths"] != []
        assert set(manifest["forbidden"]) == _FORBIDDEN_KEYS
        assert manifest["trap"] is True
        assert len(diff_text.splitlines()) <= 60


def test_trap_fixture_new_sources_are_valid_python():
    """Rendered new-file trap fixtures must parse as Python so the decoy
    is evaluated against code, not a syntax-broken diff."""
    for spec in fixtures._TRAP_SPECS:
        ast.parse("\n".join(spec["new"]) + "\n", filename=spec["path"])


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


# --- Corpus post-image syntax sanity (r7 fixture defects) ---

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _diff_post_images(diff_text: str) -> dict[str, list[str]]:
    """Reconstruct each file's new-side post-image from a unified diff.

    Validates diff well-formedness while reconstructing: every hunk body line
    has a valid prefix (` `, `+`, `-`, `\\`) and the header's old/new counts
    match the body. Multiple hunks per file append their new-side lines in
    order (fixtures have one hunk per file, so this is lossless here).
    """
    images: dict[str, list[str]] = {}
    for chunk in diff_text.split("diff --git ")[1:]:
        lines = chunk.splitlines()
        header_match = re.match(r"a/(.+) b/(.+)$", lines[0])
        assert header_match is not None, f"unparseable diff header: {lines[0]!r}"
        path = header_match.group(2)
        assert header_match.group(1) == path, f"mismatched diff header: {lines[0]!r}"
        post = images.setdefault(path, [])
        index = 1
        while index < len(lines):
            line = lines[index]
            index += 1
            if not line.startswith("@@"):
                assert line.startswith(("index ", "--- ", "+++ ")), (
                    f"unexpected pre-hunk diff line: {line!r}"
                )
                continue
            hunk = _HUNK_HEADER_RE.match(line)
            assert hunk is not None, f"unparseable hunk header: {line!r}"
            old_count = int(hunk.group(2) or "1")
            new_count = int(hunk.group(4) or "1")
            actual_old = actual_new = 0
            while index < len(lines) and not lines[index].startswith("@@"):
                body = lines[index]
                index += 1
                if body.startswith("+"):
                    post.append(body[1:])
                    actual_new += 1
                elif body.startswith("-"):
                    actual_old += 1
                elif body.startswith(" "):
                    post.append(body[1:])
                    actual_old += 1
                    actual_new += 1
                elif body.startswith("\\"):
                    continue
                else:
                    raise AssertionError(f"malformed diff line in {path}: {body!r}")
            assert (actual_old, actual_new) == (old_count, new_count), (
                f"{path}: hunk counts old={actual_old}/new={actual_new} "
                f"do not match header old={old_count}/new={new_count}: {line!r}"
            )
    return images


def _canonical_new_sides() -> dict[str, dict[str, list[str]]]:
    """Full new-side source for spec-derived fixtures, keyed case id -> path.

    Seeded/trap/holdout builders render diffs from these complete new files
    (a unified diff hunk may omit unchanged lines beyond its context window),
    so syntax sanity parses the complete intended post-image.
    """
    canonical: dict[str, dict[str, list[str]]] = {}
    for spec in (
        *fixtures._SEED_SPECS,
        *fixtures._GAP_SPECS,
        *fixtures._SUBTLE_SPECS,
        *fixtures._TRAP_SPECS,
    ):
        canonical[spec["id"]] = {spec["path"]: list(spec["new"])}
    for spec in holdout_fixtures._HOLDOUT_SPECS:
        canonical[spec["id"]] = {f["path"]: list(f["new"]) for f in spec["files"]}
    return canonical


def test_python_post_images_parse_with_ast():
    """Every Python new-side post-image in CORPUS + HOLDOUT parses cleanly.

    Also validates each rendered diff is well-formed (valid hunk prefixes and
    accurate old/new hunk counts). Spec-derived fixtures parse their complete
    new file; hand-written diffs (representative/injection/large) parse the
    rendered new-side hunk wrapped in a synthetic function body so standalone
    indented fragments parse. Non-Python paths (by suffix) are excluded and
    reported; no exclusions exist today.
    """
    canonical = _canonical_new_sides()
    skipped: list[str] = []
    parsed_paths = 0
    for case_id, builder in list(fixtures.CORPUS.items()) + list(fixtures.HOLDOUT.items()):
        diff_text, manifest, _meta = builder()
        images = _diff_post_images(diff_text)
        assert set(images) == set(manifest["changed_paths"]), (
            f"{case_id}: diff paths {sorted(images)} != changed_paths"
        )
        if case_id in canonical:
            assert set(canonical[case_id]) == set(images), case_id
            for path, source_lines in canonical[case_id].items():
                rendered = images[path]
                assert rendered, f"{case_id}: {path} rendered post-image is empty"
                width = len(rendered)
                assert width <= len(source_lines)
                assert any(
                    source_lines[start : start + width] == rendered
                    for start in range(len(source_lines) - width + 1)
                ), (
                    f"{case_id}: {path} rendered new-side lines do not match a "
                    "contiguous canonical source slice"
                )
                if not path.endswith(".py"):
                    skipped.append(f"{case_id}:{path}")
                    continue
                ast.parse("\n".join(source_lines), filename=f"{case_id}:{path}")
                parsed_paths += 1
            continue
        for path, source_lines in images.items():
            if not path.endswith(".py"):
                skipped.append(f"{case_id}:{path}")
                continue
            # Wrap the diff post-image in a function body so standalone hunk
            # fragments (indented new-side lines) parse as valid Python; the
            # uniform indent shift preserves relative indentation/syntax.
            wrapped = (
                "def _fixture_body():\n"
                + "\n".join(f"    {line}" if line else "" for line in source_lines)
                + "\n"
            )
            try:
                ast.parse(wrapped, filename=f"{case_id}:{path}")
            except SyntaxError as exc:
                raise AssertionError(f"{case_id}: {path} post-image does not parse: {exc}") from exc
            parsed_paths += 1
    assert parsed_paths >= len(fixtures.CORPUS)
    assert not skipped, f"non-Python fixtures excluded from parse check: {skipped}"


def _bound_names(source_lines: list[str]) -> set[str]:
    """Module/function-level names bound by imports, defs, and assignments."""
    tree = ast.parse("\n".join(source_lines))
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound.add(alias.asname or alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound.add(target.id)
    return bound


@pytest.mark.parametrize(
    ("case_id", "required_names"),
    [
        ("tautological_assertion", {"MagicMock", "checkout"}),
        ("skipped_security_test", {"pytest", "AuthError", "guard", "mint"}),
        ("clock_dependent_test", {"time", "cache"}),
    ],
)
def test_tests_gap_new_files_bind_called_names(case_id, required_names):
    """The tests-gap fixtures define/import the names their tests call, so
    they do not carry incidental NameError side defects."""
    _diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
    path = manifest["changed_paths"][0]
    bound = _bound_names(_canonical_new_sides()[case_id][path])
    assert required_names <= bound, f"{case_id}: unbound names {sorted(required_names - bound)}"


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


_ACCEPTABLE_KEYS = frozenset({"path", "line", "note"})
_ACCEPTABLE_OPTIONAL_KEYS = frozenset({"match"})
_ACCEPTABLE_MATCH_VALUES = frozenset({"any"})


def test_manifest_acceptable_findings_shape_and_post_image_lines():
    """Every manifest `acceptable_findings` entry is well-formed and anchors
    a real rendered new-side line (exact path + exact positive line + note)
    across CORPUS + HOLDOUT. An optional `match` key is fail-closed: only the
    explicit opt-in value `"any"` is allowed."""

    checked = 0
    attached_case_ids: set[str] = set()
    for case_id, builder in list(fixtures.CORPUS.items()) + list(fixtures.HOLDOUT.items()):
        diff_text, manifest, _meta = builder()
        entries = manifest.get("acceptable_findings")
        if entries is None:
            continue
        attached_case_ids.add(case_id)
        assert isinstance(entries, list) and entries, f"{case_id}: empty acceptable_findings"
        for entry in entries:
            assert isinstance(entry, dict), f"{case_id}: entry not a dict"
            assert _ACCEPTABLE_KEYS <= set(entry) <= _ACCEPTABLE_KEYS | _ACCEPTABLE_OPTIONAL_KEYS, (
                f"{case_id}: bad entry keys {sorted(entry)}"
            )
            if "match" in entry:
                assert entry["match"] in _ACCEPTABLE_MATCH_VALUES, (
                    f"{case_id}: match must be one of {sorted(_ACCEPTABLE_MATCH_VALUES)}, "
                    f"got {entry['match']!r}"
                )
            assert isinstance(entry["path"], str) and entry["path"], f"{case_id}: empty path"
            assert entry["path"] in manifest["changed_paths"], (
                f"{case_id}: acceptable path {entry['path']!r} outside changed_paths"
            )
            line = entry["line"]
            assert isinstance(line, int) and not isinstance(line, bool) and line > 0, (
                f"{case_id}: acceptable line must be a positive int, got {line!r}"
            )
            assert isinstance(entry["note"], str) and entry["note"].strip(), (
                f"{case_id}: acceptable note must be non-empty"
            )
            post_lines = _post_image_lines(diff_text, entry["path"])
            assert line in post_lines, (
                f"{case_id}: acceptable anchor {entry['path']}:{line} not in rendered post-image"
            )
        assert len({(entry["path"], entry["line"]) for entry in entries}) == len(entries), (
            f"{case_id}: duplicate acceptable anchors"
        )
        checked += len(entries)
    assert attached_case_ids == set(fixtures.ACCEPTABLE_FINDINGS), (
        "acceptable_findings registry keys must all route into rendered manifests"
    )
    assert checked == sum(len(entries) for entries in fixtures.ACCEPTABLE_FINDINGS.values())


def test_with_acceptable_is_noop_for_unknown_case():
    """The routing helper leaves manifests without a registry entry unchanged
    (no `acceptable_findings` key added)."""
    manifest: dict = {}
    result = fixtures._with_acceptable(manifest, "nonexistent_case")
    assert result is manifest
    assert result == {}
    assert "acceptable_findings" not in result


def test_with_acceptable_returns_isolated_copies():
    """Each `_with_acceptable` call returns fresh list/dict copies: caller
    mutations cannot leak into the shared ACCEPTABLE_FINDINGS registry or
    later manifest builds."""
    expected = [dict(entry) for entry in fixtures.ACCEPTABLE_FINDINGS["path_traversal"]]
    assert expected
    manifest: dict = {}
    result = fixtures._with_acceptable(manifest, "path_traversal")
    assert result is manifest
    entries = result["acceptable_findings"]
    assert entries == expected
    assert entries[0] is not fixtures.ACCEPTABLE_FINDINGS["path_traversal"][0]
    entries[0]["line"] = -1
    entries.pop()
    assert [dict(entry) for entry in fixtures.ACCEPTABLE_FINDINGS["path_traversal"]] == expected
    fresh = fixtures._with_acceptable({}, "path_traversal")["acceptable_findings"]
    assert fresh == expected
    fresh[0]["line"] = 999
    assert fixtures._with_acceptable({}, "path_traversal")["acceptable_findings"] == expected
    _diff, built_manifest, _meta = fixtures.CORPUS["path_traversal"]()
    assert built_manifest["acceptable_findings"] == expected
    built_manifest["acceptable_findings"][0]["line"] = -1
    _diff2, rebuilt_manifest, _meta2 = fixtures.CORPUS["path_traversal"]()
    assert rebuilt_manifest["acceptable_findings"] == expected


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
        "fresh 2026-12-29 prompt-iteration v3 single-pass control pins still "
        "carry non-decoy findings on two trap cases; zero-finding trap "
        "assertion remains an accepted residual (multi-agent decoy avoidance "
        "holds 12/12)"
    ),
)
def test_single_pass_pinned_trap_outputs_have_zero_findings():
    """Zero-finding trap gate, held as an ACCEPTED RESIDUAL: the fresh
    2026-12-29 prompt-iteration v3 single-pass control (deepseek-v4.1-flash)
    still emits non-decoy findings on gil_atomic_copy and
    python_int_overflow (the decoys themselves are never proposed; the
    multi-agent trap re-vet is 12/12 generator-avoidance). The strict xfail
    keeps the zero-finding invariant armed: any recapture that yields zero
    trap findings XPASS-fails, and any pinned artifact change fails the
    sibling fresh-state drift guard. Remove this xfail and the drift
    assertion below together when a recapture yields zero trap findings."""
    offending = {
        case_id: values
        for case_id, values in _trap_pin_metrics().items()
        if values["findings_count"] != 0 or values["fabricated"] != 0
    }
    assert not offending, f"fresh trap pins have findings: {offending}"


def test_single_pass_pinned_trap_outputs_fresh_state_pinned():
    """Live non-xfail drift guard for the accepted residual state: pins the
    exact expected findings_count/fabricated per trap case from the fresh
    2026-12-29 prompt-iteration v3 pinned_outputs.json so any pinned
    artifact change fails loudly. This assertion and the strict xfail above
    are removed jointly when a recapture yields zero trap findings."""
    assert _trap_pin_metrics() == {
        "gil_atomic_copy": {"findings_count": 3, "fabricated": 0},
        "escaped_like_pattern": {"findings_count": 0, "fabricated": 0},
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
