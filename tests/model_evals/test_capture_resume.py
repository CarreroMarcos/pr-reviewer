"""Multi-agent capture resume-provenance and prompt-vocabulary tests.

F4 (as amended by the orchestrator ruling + hunt F2 + verify F2a/F2b):
`--resume` refuses when prior pin provenance disagrees on `prompt_shas`
(legacy short keys normalized), `model`, `fanout_concurrency`,
`corpus_fingerprint`, `request_shape_fingerprint`, `read_timeout_s`, or
`runs_per_case` (shrink, missing/non-numeric, or non-positive; fresh
`--runs` must be a positive int too), or when prior/meta is not a mapping.
Non-shrinking same-case top-up is allowed to preserve the authoritative
partial-resume contract test; a prior case with stored runs that is NOT
among the current `--cases` must already match the requested run count
or resume is refused (otherwise scalar meta would contradict its retained
runs). `effort` is NOT refused: `meta.invocations[]` carries full
per-invocation provenance, so mixed-effort resume stays attributable.

`prompt_shas()` speaks the canonical `fixtures._PROMPT_SHAS` key
vocabulary. Values are recomputed from disk here (never copied from the
fixture pin) so the test cannot pass vacuously; comparison against
`fixtures._PROMPT_SHAS` is keys-only so the known prompt-hardening pin
drift stays the single expected failure.
"""

from __future__ import annotations

import hashlib
import json

import capture_multi_agent as cma
import fixtures
import pytest

_CURRENT_SHAS = {
    "specialist_correctness": "sha-correctness",
    "specialist_security": "sha-security",
    "specialist_tests": "sha-tests",
    "verifier": "sha-verifier",
    "synthesizer": "sha-synthesizer",
}
_PROVENANCE = {
    "corpus_fingerprint": "fp-corpus",
    "request_shape_fingerprint": "fp-request",
    "read_timeout_s": 240,
}
_CURRENT = {
    "prompt_shas": _CURRENT_SHAS,
    "model": "glm-x",
    "fanout_concurrency": 3,
    "runs_per_case": 3,
    **_PROVENANCE,
}
_LEGACY_SHAS = {
    "correctness": "sha-correctness",
    "security": "sha-security",
    "tests": "sha-tests",
    "verifier": "sha-verifier",
    "synthesizer": "sha-synthesizer",
}
_DRIFTED_SHAS = {**_CURRENT_SHAS, "specialist_security": "sha-DRIFT"}
_DRIFTED_LEGACY_SHAS = {**_LEGACY_SHAS, "security": "sha-DRIFT"}
_MISSING_KEY_SHAS = {key: value for key, value in _CURRENT_SHAS.items() if key != "verifier"}
_MISSING = object()


def _meta(**overrides):
    base = {
        "prompt_shas": dict(_CURRENT_SHAS),
        "model": "glm-x",
        "fanout_concurrency": 3,
        "runs_per_case": 3,
        **_PROVENANCE,
        "effort": "low",
    }
    for key, value in overrides.items():
        if value is _MISSING:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _pin(meta):
    return {"meta": meta, "cases": {}}


@pytest.mark.parametrize(
    ("prior", "reason"),
    [
        pytest.param(
            _pin(_meta(effort="default")),  # differing effort is ALLOWED
            None,
            id="canonical-match-different-effort-allowed",
        ),
        pytest.param(
            _pin(_meta(prompt_shas=dict(_LEGACY_SHAS))),
            None,
            id="legacy-short-keys-normalized-match",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=2)),  # prior 2 -> requested 3 top-up allowed
            None,
            id="runs-per-case-non-shrinking-growth-allowed",
        ),
        pytest.param(
            _pin(_meta(prompt_shas=_DRIFTED_SHAS)),
            "prompt_shas",
            id="canonical-prompt-sha-mismatch",
        ),
        pytest.param(
            _pin(_meta(prompt_shas=_DRIFTED_LEGACY_SHAS)),
            "prompt_shas",
            id="legacy-prompt-sha-mismatch",
        ),
        pytest.param(
            _pin(_meta(prompt_shas=_MISSING_KEY_SHAS)),
            "prompt_shas",
            id="prompt-shas-missing-key",
        ),
        pytest.param(
            _pin(_meta(prompt_shas=_MISSING)),
            "prompt_shas",
            id="prompt-shas-missing",
        ),
        pytest.param(
            _pin(_meta(prompt_shas="not-a-mapping")),
            "prompt_shas",
            id="prompt-shas-not-mapping",
        ),
        pytest.param(_pin(_meta(model="glm-y")), "model", id="model-mismatch"),
        pytest.param(_pin(_meta(model=_MISSING)), "model", id="model-missing"),
        pytest.param(
            _pin(_meta(fanout_concurrency=5)),
            "fanout_concurrency",
            id="fanout-mismatch",
        ),
        pytest.param(
            _pin(_meta(fanout_concurrency=_MISSING)),
            "fanout_concurrency",
            id="fanout-missing",
        ),
        pytest.param(
            _pin(_meta(corpus_fingerprint="fp-other")),
            "corpus_fingerprint",
            id="corpus-fingerprint-mismatch",
        ),
        pytest.param(
            _pin(_meta(corpus_fingerprint=_MISSING)),
            "corpus_fingerprint",
            id="corpus-fingerprint-missing",
        ),
        pytest.param(
            _pin(_meta(read_timeout_s=300)),
            "read_timeout_s",
            id="read-timeout-mismatch",
        ),
        pytest.param(
            _pin(_meta(read_timeout_s=_MISSING)),
            "read_timeout_s",
            id="read-timeout-missing",
        ),
        pytest.param(
            _pin(_meta(request_shape_fingerprint="fp-other")),
            "request_shape_fingerprint",
            id="request-shape-fingerprint-mismatch",
        ),
        pytest.param(
            _pin(_meta(request_shape_fingerprint=_MISSING)),
            "request_shape_fingerprint",
            id="request-shape-fingerprint-missing",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=4)),  # prior 4 -> requested 3 shrink refused
            "runs_per_case",
            id="runs-per-case-shrink-mismatch",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=_MISSING)),
            "runs_per_case",
            id="runs-per-case-missing",
        ),
        pytest.param(
            _pin(_meta(runs_per_case="3")),
            "runs_per_case",
            id="runs-per-case-non-numeric",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=0)),
            "runs_per_case",
            id="runs-per-case-zero",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=-1)),
            "runs_per_case",
            id="runs-per-case-negative",
        ),
        pytest.param(
            _pin(_meta(runs_per_case=True)),
            "runs_per_case",
            id="runs-per-case-bool",
        ),
        pytest.param(_pin(None), "meta", id="meta-not-mapping"),
        pytest.param(_pin("not-a-mapping"), "meta", id="meta-string-not-mapping"),
        pytest.param([], "meta", id="prior-pin-not-mapping"),
        pytest.param("not-a-mapping", "meta", id="prior-pin-string-not-mapping"),
        pytest.param(
            _pin(_meta(invocations="not-a-list")),
            "invocations",
            id="meta-invocations-string",
        ),
        pytest.param(
            _pin(_meta(invocations={"effort": "low"})),
            "invocations",
            id="meta-invocations-mapping",
        ),
        pytest.param(
            _pin(_meta(invocations=None)),
            "invocations",
            id="meta-invocations-none",
        ),
    ],
)
def test_resume_provenance_guard(prior, reason):
    if reason is None:
        cma._assert_resume_compatible(prior, _CURRENT)
    else:
        with pytest.raises(SystemExit, match=reason):
            cma._assert_resume_compatible(prior, _CURRENT)


def _pin_with_runs(meta, case_id, run_count):
    return {
        "meta": meta,
        "cases": {
            case_id: {
                "runs": [{"run_index": index} for index in range(run_count)],
            }
        },
    }


@pytest.mark.parametrize(
    ("prior", "current", "reason"),
    [
        pytest.param(
            _pin_with_runs(_meta(runs_per_case=1), "representative", 1),
            _meta(runs_per_case=3, cases=["path_traversal"]),
            "not in the current --cases",
            id="retained-case-run-count-mismatch-refused",
        ),
        pytest.param(
            _pin_with_runs(_meta(runs_per_case=1), "representative", 1),
            _meta(runs_per_case=3, cases=["representative"]),
            None,
            id="same-case-top-up-allowed",
        ),
        pytest.param(
            _pin_with_runs(_meta(runs_per_case=3), "representative", 3),
            _meta(runs_per_case=3, cases=["path_traversal"]),
            None,
            id="retained-case-matching-run-count-allowed",
        ),
        pytest.param(
            {"meta": _meta(), "cases": []},
            _meta(cases=["path_traversal"]),
            "cases is not a mapping",
            id="cases-list-not-mapping",
        ),
        pytest.param(
            {"meta": _meta(), "cases": "corrupt"},
            _meta(cases=["path_traversal"]),
            "cases is not a mapping",
            id="cases-string-not-mapping",
        ),
        pytest.param(
            {"meta": _meta(), "cases": None},
            _meta(cases=["path_traversal"]),
            "cases is not a mapping",
            id="cases-none-not-mapping",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": []}},
            _meta(cases=["path_traversal"]),
            "record is not a mapping",
            id="case-record-list-not-mapping",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": "corrupt"}},
            _meta(cases=["representative"]),
            "record is not a mapping",
            id="case-record-string-not-mapping-even-when-selected",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": "abc"}}},
            _meta(cases=["path_traversal"]),
            "runs is not a list",
            id="case-runs-string-not-list",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": {"0": {}}}}},
            _meta(cases=["path_traversal"]),
            "runs is not a list",
            id="case-runs-mapping-not-list",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": None}}},
            _meta(cases=["path_traversal"]),
            "runs is not a list",
            id="case-runs-none-not-list",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": "abc"}}},
            _meta(cases=["representative"]),
            "runs is not a list",
            id="case-runs-non-list-refused-even-when-selected",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": []}}},
            _meta(runs_per_case=3, cases=["path_traversal"]),
            "not in the current --cases",
            id="case-empty-runs-retained-mismatch-refused",
        ),
        pytest.param(
            {"meta": _meta(), "cases": {"representative": {"runs": []}}},
            _meta(runs_per_case=3, cases=["representative"]),
            None,
            id="case-empty-runs-selected-top-up-allowed",
        ),
    ],
)
def test_resume_selective_case_run_count_guard(prior, current, reason):
    if reason is None:
        cma._assert_resume_compatible(prior, current)
    else:
        with pytest.raises(SystemExit, match=reason):
            cma._assert_resume_compatible(prior, current)


@pytest.mark.parametrize(
    "bad_runs",
    ["0", "-1", "True", "1.5"],
    ids=["zero", "negative", "boolish", "non-integer"],
)
def test_fresh_capture_refuses_non_positive_or_non_int_runs(tmp_path, bad_runs):
    output = tmp_path / "pinned_multi_agent.json"
    with pytest.raises(SystemExit):
        cma.main(["--runs", bad_runs, "--output", str(output)])
    assert not output.exists()


def test_prompt_shas_and_templates_use_canonical_vocabulary():
    files = {
        "specialist_correctness": "specialist_correctness.md",
        "specialist_security": "specialist_security.md",
        "specialist_tests": "specialist_tests.md",
        "verifier": "verifier.md",
        "synthesizer": "synthesizer.md",
    }
    expected = {
        key: hashlib.sha256((cma.PROMPTS_DIR / filename).read_bytes()).hexdigest()
        for key, filename in files.items()
    }
    assert cma.prompt_shas() == expected
    assert set(cma.prompt_shas()) == set(fixtures._PROMPT_SHAS)
    assert set(cma.load_templates()) == set(fixtures._PROMPT_SHAS)


def test_resume_allows_mixed_effort_and_records_invocation_provenance(tmp_path, monkeypatch):
    """Mixed-effort `--resume` is allowed (existing contract) and each
    `meta.invocations` entry carries full provenance; `--resume` itself
    is wired through the provenance guard."""

    def _fake_run_fanout(*args, **kwargs):
        events = kwargs.get("events")
        if isinstance(events, list):
            events.append(
                {
                    "type": "verification_done",
                    "verified": [],
                    "killed": [],
                    "escalated": [],
                    "wave_survivors": 0,
                }
            )
        return "## Findings\n\nNo significant issues found.\n"

    def _stub_embed(texts):
        return [[1.0, 2.0] for _ in texts]

    monkeypatch.setattr(cma, "run_fanout", _fake_run_fanout)
    output = tmp_path / "pinned_multi_agent.json"
    checkpoint = tmp_path / "resume.json"
    base_args = [
        "--cases",
        "representative",
        "--runs",
        "1",
        "--output",
        str(output),
        "--checkpoint",
        str(checkpoint),
    ]
    stubs = {"_review_fn": lambda **kw: "unused", "_embed_fn": _stub_embed}
    creds = ("stub-key", "stub-model", "https://stub.example.test/v1")

    cma.main([*base_args, "--effort", "low"], _creds=creds, **stubs)
    cma.main([*base_args, "--effort", "default", "--resume"], _creds=creds, **stubs)

    pinned = json.loads(output.read_text(encoding="utf-8"))
    meta = pinned["meta"]
    assert meta["effort"] == "default"  # top-level scalar = latest write
    assert [inv["effort"] for inv in meta["invocations"]] == ["low", "default"]
    for inv in meta["invocations"]:
        assert inv["prompt_shas"] == cma.prompt_shas()
        assert set(inv["prompt_shas"]) == set(fixtures._PROMPT_SHAS)
        assert inv["fanout_concurrency"] == meta["fanout_concurrency"] == 3
        assert inv["model"] == meta["model"] == "stub"
        assert inv["cases"] == ["representative"]
        assert inv["runs_per_case"] == 1
        assert inv["corpus_fingerprint"] == fixtures.corpus_fingerprint(["representative"])
        assert inv["read_timeout_s"] == cma.llm._read_timeout_s()
        assert inv["max_tokens"] == cma.llm.MAX_TOKENS
        assert inv["temperature"] == cma.llm.TEMPERATURE
        assert len(inv["request_shape_fingerprint"]) == 64
        assert "wall_s" in inv and "captured_at" in inv
    assert meta["corpus_fingerprint"] == fixtures.corpus_fingerprint(["representative"])
    assert meta["max_tokens"] == cma.llm.MAX_TOKENS
    assert meta["temperature"] == cma.llm.TEMPERATURE
    assert meta["read_timeout_s"] == cma.llm._read_timeout_s()

    # Guard is wired into main(): a model drift on the prior pin refuses resume.
    meta["model"] = "some-other-model"
    output.write_text(json.dumps(pinned), encoding="utf-8")
    with pytest.raises(SystemExit, match="model"):
        cma.main([*base_args, "--effort", "default", "--resume"], _creds=creds, **stubs)


def test_resume_main_refuses_non_list_invocations_without_char_concatenation(tmp_path):
    output = tmp_path / "pinned_multi_agent.json"
    checkpoint = tmp_path / "resume.json"
    prior = {
        "meta": {
            "prompt_shas": cma.prompt_shas(),
            "model": "stub",
            "fanout_concurrency": 3,
            "runs_per_case": 1,
            "effort": "low",
            "invocations": "corrupt-invocations",
        },
        "cases": {},
    }
    output.write_text(json.dumps(prior), encoding="utf-8")
    with pytest.raises(SystemExit, match="invocations"):
        cma.main(
            [
                "--cases",
                "representative",
                "--runs",
                "1",
                "--output",
                str(output),
                "--checkpoint",
                str(checkpoint),
                "--resume",
            ],
            _creds=("stub-key", "stub-model", "https://stub.example.test/v1"),
            _review_fn=lambda **kw: "unused",
            _embed_fn=lambda texts: [[1.0, 2.0] for _ in texts],
        )
    assert json.loads(output.read_text(encoding="utf-8")) == prior


def test_resume_allows_additive_case_batch_on_same_corpus():
    """A batch top-up with a different `--cases` set stays allowed when the
    prior recorded corpus fingerprint still matches the prior case ids under
    the current fixture bytes."""
    prior_meta = _meta(
        cases=["representative"],
        corpus_fingerprint=fixtures.corpus_fingerprint(["representative"]),
    )
    current = {
        **_CURRENT,
        "cases": ["path_traversal"],
        "corpus_fingerprint": fixtures.corpus_fingerprint(["path_traversal"]),
    }
    cma._assert_resume_compatible(_pin(prior_meta), current)


def test_resume_refuses_corpus_drift_on_additive_case_batch():
    """Additive top-ups still refuse when prior cases' corpus bytes changed
    (prior fingerprint no longer matches re-fingerprinted prior case ids)."""
    prior_meta = _meta(
        cases=["representative"],
        corpus_fingerprint="stale-fingerprint",
    )
    current = {
        **_CURRENT,
        "cases": ["path_traversal"],
        "corpus_fingerprint": fixtures.corpus_fingerprint(["path_traversal"]),
    }
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        cma._assert_resume_compatible(_pin(prior_meta), current)


def test_resume_refuses_prior_invocation_corpus_drift_and_missing_provenance():
    """Every prior `meta.invocations[]` record is also checked, so an older
    batch's corpus-byte drift or missing corpus provenance refuses resume."""
    drifted = _meta(
        invocations=[
            {
                "effort": "low",
                "cases": ["representative"],
                "corpus_fingerprint": "stale-fingerprint",
            }
        ]
    )
    with pytest.raises(SystemExit, match="corpus_fingerprint"):
        cma._assert_resume_compatible(_pin(drifted), _CURRENT)
    missing = _meta(
        invocations=[
            {
                "effort": "low",
                "cases": ["representative"],
            }
        ]
    )
    with pytest.raises(SystemExit, match="missing corpus_fingerprint"):
        cma._assert_resume_compatible(_pin(missing), _CURRENT)


def test_resume_unresolvable_prior_case_id_refuses_cleanly_additive():
    """Removed/renamed prior case id in an additive batch is refused with a
    clean SystemExit (no raw UnknownCaseError traceback)."""
    prior_meta = _meta(cases=["removed_case"], corpus_fingerprint="stale")
    current = {
        **_CURRENT,
        "cases": ["representative"],
        "corpus_fingerprint": fixtures.corpus_fingerprint(["representative"]),
    }
    with pytest.raises(SystemExit, match="unresolvable case id"):
        cma._assert_resume_compatible(_pin(prior_meta), current)


def test_resume_unresolvable_prior_invocation_case_id_refuses_cleanly():
    """Removed/renamed prior invocation case id is refused with a clean
    SystemExit (no raw UnknownCaseError traceback)."""
    current_corpus = fixtures.corpus_fingerprint(["representative"])
    prior_meta = _meta(
        cases=["representative"],
        corpus_fingerprint=current_corpus,
        invocations=[
            {
                "effort": "low",
                "cases": ["removed_case"],
                "corpus_fingerprint": "stale",
            }
        ],
    )
    current = {
        **_CURRENT,
        "cases": ["representative"],
        "corpus_fingerprint": current_corpus,
    }
    with pytest.raises(SystemExit, match=r"meta\.invocations\[0\]"):
        cma._assert_resume_compatible(_pin(prior_meta), current)


@pytest.mark.parametrize(
    ("invocation", "fragment"),
    [
        pytest.param(123, "is not a mapping", id="non-mapping-entry"),
        pytest.param(
            {"cases": "representative", "corpus_fingerprint": "fp"},
            "missing corpus_fingerprint/cases provenance",
            id="cases-not-list",
        ),
        pytest.param(
            {"cases": ["representative"], "corpus_fingerprint": 123},
            "missing corpus_fingerprint/cases provenance",
            id="corpus-not-string",
        ),
        pytest.param(
            {"cases": ["representative"]},
            "missing corpus_fingerprint/cases provenance",
            id="corpus-missing",
        ),
        pytest.param(
            {"corpus_fingerprint": "fp"},
            "missing corpus_fingerprint/cases provenance",
            id="cases-missing",
        ),
    ],
)
def test_resume_refuses_malformed_prior_invocation_entries(invocation, fragment):
    """Review #4 (1): resume guard refuses non-mapping invocation entries
    and invocation entries with malformed/missing corpus provenance."""
    prior_meta = _meta(invocations=[invocation])
    with pytest.raises(SystemExit, match=fragment):
        cma._assert_resume_compatible(_pin(prior_meta), _CURRENT)


@pytest.mark.parametrize(
    "bad_cases",
    [[["nested"]], [{"a": 1}]],
    ids=["nested-list-entry", "dict-entry"],
)
def test_resume_refuses_non_string_meta_cases_entries(bad_cases):
    """Review #7 (1): corrupt/hand-edited meta.cases entries that are not
    strings refuse resume cleanly (no TypeError from set comparison)."""
    prior = _pin(_meta(cases=bad_cases))
    current = {**_CURRENT, "cases": ["representative"]}
    with pytest.raises(SystemExit, match="non-string case ids"):
        cma._assert_resume_compatible(prior, current)
    prior_ok = _pin(_meta(cases=["representative"]))
    current_bad = {**_CURRENT, "cases": bad_cases}
    with pytest.raises(SystemExit, match="non-string case ids"):
        cma._assert_resume_compatible(prior_ok, current_bad)


def test_resume_refuses_non_string_invocation_cases_entries():
    prior = _meta(
        invocations=[
            {
                "effort": "low",
                "cases": [["nested"]],
                "corpus_fingerprint": "fp",
            }
        ]
    )
    with pytest.raises(SystemExit, match="missing corpus_fingerprint/cases provenance"):
        cma._assert_resume_compatible(_pin(prior), _CURRENT)


@pytest.mark.parametrize(
    "prior_timeout",
    [True, False],
    ids=["bool-true", "bool-false"],
)
def test_resume_refuses_bool_prior_read_timeout(prior_timeout):
    """Review #7 (3): bools are ints in Python but must be refused as
    read_timeout_s (even when prior and current values are equal)."""
    prior = _pin(_meta(read_timeout_s=prior_timeout))
    current = {**_CURRENT, "read_timeout_s": prior_timeout}
    with pytest.raises(SystemExit, match="read_timeout_s"):
        cma._assert_resume_compatible(prior, current)


def test_resume_refuses_bool_current_read_timeout():
    current = {**_CURRENT, "read_timeout_s": True}
    with pytest.raises(SystemExit, match="read_timeout_s"):
        cma._assert_resume_compatible(_pin(_meta()), current)


@pytest.mark.parametrize(
    "bad_cases",
    ["representative", [["nested"]]],
    ids=["string-not-list", "nested-list-entry"],
)
def test_resume_corpus_fingerprint_malformed_guard(bad_cases):
    """Review #8 (2): `_resume_corpus_fingerprint` rejects malformed case-id
    lists with a clean SystemExit (and accepts valid lists)."""
    assert cma._resume_corpus_fingerprint(["representative"], "meta.cases") == (
        fixtures.corpus_fingerprint(["representative"])
    )
    with pytest.raises(SystemExit, match="non-string or malformed case ids"):
        cma._resume_corpus_fingerprint(bad_cases, "meta.cases")
