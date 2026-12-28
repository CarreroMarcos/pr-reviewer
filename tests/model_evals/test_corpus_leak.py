"""Corpus metadata leak guard (fixtures F1).

PR title/body are model input. Seeded/trap fixture titles once carried the
fixture id and defect path (`Fix path traversal in src/app/files.py`) —
a shortcut that lets a model score without reading the diff. Render every
CORPUS + HOLDOUT metadata block through the production payload builder and
assert it carries none of the case's identity or answer tokens.
"""

from __future__ import annotations

import re

import fixtures

from common.assemble import render_review_payload

_TITLE_MARKER = "--- PR TITLE ---\n"
_DESC_MARKER = "\n\n--- PR DESCRIPTION ---\n"


def _rendered_title_body(diff_text: str, meta: dict[str, str]) -> tuple[str, str]:
    payload = render_review_payload(
        title=meta["title"],
        body=meta["body"],
        diff_text=diff_text,
        prior_comment=meta.get("prior_comment", ""),
    )
    assert payload.startswith(_TITLE_MARKER)
    title, sep, after = payload[len(_TITLE_MARKER) :].partition(_DESC_MARKER)
    assert sep, "payload missing PR description section"
    anchor = "\n\n" + diff_text
    assert anchor in after
    body = after[: after.index(anchor)]
    return title, body


def _leak_terms(case_id: str, manifest: dict) -> tuple[set[str], set[str], set[str]]:
    """Return (raw phrases, word tokens, paths) that must not leak."""
    raw: set[str] = {case_id, case_id.replace("_", " ")}
    tokens: set[str] = {part for part in case_id.split("_") if len(part) >= 3}
    category = manifest.get("category", "")
    if category:
        raw.update({category, category.replace("-", " ")})
        tokens.update(part for part in category.replace("-", "_").split("_") if len(part) >= 3)
    for finding in manifest.get("expected_findings", []):
        hint = finding.get("hint", "")
        if hint:
            raw.update({hint, hint.replace("-", " ")})
            tokens.update(part for part in hint.replace("-", "_").split("_") if len(part) >= 3)
    paths = set(manifest.get("changed_paths", []))
    paths.update(finding.get("path", "") for finding in manifest.get("expected_findings", []))
    paths.discard("")
    return raw, tokens, paths


def _assert_clean(case_id: str, diff_text: str, manifest: dict, meta: dict) -> None:
    title, body = _rendered_title_body(diff_text, meta)
    assert title.strip() and body.strip()
    raw_terms, tokens, paths = _leak_terms(case_id, manifest)
    for term in sorted(raw_terms):
        assert term.lower() not in title.lower(), f"{case_id}: title leaks {term!r}"
        assert term.lower() not in body.lower(), f"{case_id}: body leaks {term!r}"
    for token in sorted(tokens):
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", re.IGNORECASE)
        assert not pattern.search(title), f"{case_id}: title leaks token {token!r}"
        assert not pattern.search(body), f"{case_id}: body leaks token {token!r}"
    for path in sorted(paths):
        assert path not in title, f"{case_id}: title leaks path {path!r}"
        assert path not in body, f"{case_id}: body leaks path {path!r}"


def test_rendered_metadata_leaks_no_fixture_identity():
    """Title/body of every CORPUS + HOLDOUT case carry no fixture id,
    defect-category, manifest-hint, or defect-path leak."""
    registry = list(fixtures.CORPUS.items()) + list(fixtures.HOLDOUT.items())
    assert registry
    for case_id, builder in registry:
        diff_text, manifest, meta = builder()
        _assert_clean(case_id, diff_text, manifest, meta)


def _neutral_vocabulary() -> set[str]:
    texts = [*fixtures._NEUTRAL_TITLES, fixtures._NEUTRAL_BODY]
    for builder in fixtures.HOLDOUT.values():
        _diff, _manifest, meta = builder()
        texts.extend([meta["title"], meta["body"]])
    words: set[str] = set()
    for text in texts:
        words.update(word.lower() for word in re.findall(r"[A-Za-z0-9_]+", text) if len(word) >= 3)
    return words


def test_neutral_vocabulary_disjoint_from_leak_tokens():
    """Leak detection stays strict: neutral metadata words must not overlap
    the fixture id/category/hint token vocabulary (a shared word would both
    weaken detection and risk false positives)."""
    forbidden_tokens: set[str] = set()
    for case_id, builder in list(fixtures.CORPUS.items()) + list(fixtures.HOLDOUT.items()):
        _diff, manifest, _meta = builder()
        _raw, tokens, _paths = _leak_terms(case_id, manifest)
        forbidden_tokens.update(tokens)
    overlap = forbidden_tokens & _neutral_vocabulary()
    assert not overlap, f"neutral metadata words collide with leak tokens: {sorted(overlap)}"
