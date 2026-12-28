"""Multi-agent capture provenance vocabulary tests.

F4 canonicalization: `capture_multi_agent.prompt_shas()` must speak the
canonical `fixtures._PROMPT_SHAS` key vocabulary so pin meta and the
vetting record can be compared key-for-key. Values are recomputed from
disk here (never copied from the fixture pin) so the test cannot pass
vacuously; comparison against `fixtures._PROMPT_SHAS` is keys-only so the
known prompt-hardening pin drift stays the single expected failure.
"""

from __future__ import annotations

import hashlib

import capture_multi_agent as cma
import fixtures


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
