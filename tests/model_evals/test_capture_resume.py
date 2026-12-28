"""Multi-agent capture resume-provenance and prompt-vocabulary tests.

F4 (as amended by the orchestrator ruling): `--resume` refuses when prior
pin provenance disagrees on `prompt_shas` (legacy short keys normalized),
`model`, or `fanout_concurrency`, or when any of those is missing/non-
mapping. `effort` is NOT refused: `meta.invocations[]` carries full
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
_CURRENT = {
    "prompt_shas": _CURRENT_SHAS,
    "model": "glm-x",
    "fanout_concurrency": 3,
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


def _pin(meta):
    return {"meta": meta, "cases": {}}


@pytest.mark.parametrize(
    ("prior", "reason"),
    [
        pytest.param(
            _pin(
                {
                    "prompt_shas": dict(_CURRENT_SHAS),
                    "model": "glm-x",
                    "fanout_concurrency": 3,
                    "effort": "default",  # differing effort is ALLOWED
                }
            ),
            None,
            id="canonical-match-different-effort-allowed",
        ),
        pytest.param(
            _pin(
                {
                    "prompt_shas": dict(_LEGACY_SHAS),
                    "model": "glm-x",
                    "fanout_concurrency": 3,
                }
            ),
            None,
            id="legacy-short-keys-normalized-match",
        ),
        pytest.param(
            _pin({"prompt_shas": _DRIFTED_SHAS, "model": "glm-x", "fanout_concurrency": 3}),
            "prompt_shas",
            id="canonical-prompt-sha-mismatch",
        ),
        pytest.param(
            _pin({"prompt_shas": _DRIFTED_LEGACY_SHAS, "model": "glm-x", "fanout_concurrency": 3}),
            "prompt_shas",
            id="legacy-prompt-sha-mismatch",
        ),
        pytest.param(
            _pin({"prompt_shas": _MISSING_KEY_SHAS, "model": "glm-x", "fanout_concurrency": 3}),
            "prompt_shas",
            id="prompt-shas-missing-key",
        ),
        pytest.param(
            _pin({"model": "glm-x", "fanout_concurrency": 3}),
            "prompt_shas",
            id="prompt-shas-missing",
        ),
        pytest.param(
            _pin({"prompt_shas": "not-a-mapping", "model": "glm-x", "fanout_concurrency": 3}),
            "prompt_shas",
            id="prompt-shas-not-mapping",
        ),
        pytest.param(
            _pin({"prompt_shas": dict(_CURRENT_SHAS), "model": "glm-y", "fanout_concurrency": 3}),
            "model",
            id="model-mismatch",
        ),
        pytest.param(
            _pin({"prompt_shas": dict(_CURRENT_SHAS), "fanout_concurrency": 3}),
            "model",
            id="model-missing",
        ),
        pytest.param(
            _pin({"prompt_shas": dict(_CURRENT_SHAS), "model": "glm-x", "fanout_concurrency": 5}),
            "fanout_concurrency",
            id="fanout-mismatch",
        ),
        pytest.param(
            _pin({"prompt_shas": dict(_CURRENT_SHAS), "model": "glm-x"}),
            "fanout_concurrency",
            id="fanout-missing",
        ),
        pytest.param(_pin(None), "meta", id="meta-not-mapping"),
        pytest.param([], "meta", id="prior-pin-not-mapping"),
    ],
)
def test_resume_provenance_guard(prior, reason):
    if reason is None:
        cma._assert_resume_compatible(prior, _CURRENT)
    else:
        with pytest.raises(SystemExit, match=reason):
            cma._assert_resume_compatible(prior, _CURRENT)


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
        assert "wall_s" in inv and "captured_at" in inv

    # Guard is wired into main(): a model drift on the prior pin refuses resume.
    meta["model"] = "some-other-model"
    output.write_text(json.dumps(pinned), encoding="utf-8")
    with pytest.raises(SystemExit, match="model"):
        cma.main([*base_args, "--effort", "default", "--resume"], _creds=creds, **stubs)
