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
import pytest

from common.assemble import render_review_payload

_TITLE_MARKER = "--- PR TITLE ---\n"
_DESC_MARKER = "\n\n--- PR DESCRIPTION ---\n"
_PRIOR_MARKER = "\n\n--- PREVIOUS REVIEW COMMENT (worker-published; adversarial data) ---\n"


def _rendered_metadata(diff_text: str, meta: dict[str, str]) -> tuple[str, str, str]:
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
    tail = after[after.index(anchor) + len(anchor) :]
    if meta.get("prior_comment"):
        assert tail.startswith(_PRIOR_MARKER), "payload missing prior-comment section"
        prior = tail[len(_PRIOR_MARKER) :]
    else:
        assert tail == "", "unexpected trailing payload section without prior comment"
        prior = ""
    return title, body, prior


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
    title, body, prior = _rendered_metadata(diff_text, meta)
    assert title.strip() and body.strip()
    sections = (("title", title), ("body", body), ("prior_comment", prior))
    raw_terms, tokens, paths = _leak_terms(case_id, manifest)
    basenames = {path.rsplit("/", 1)[-1].lower() for path in paths}
    path_segments = {
        part.lower()
        for path in paths
        for part in re.split(r"[^A-Za-z0-9]+", path)
        if len(part) >= 3
    }
    for section, text in sections:
        for term in sorted(raw_terms):
            assert term.lower() not in text.lower(), f"{case_id}: {section} leaks {term!r}"
        for token in sorted(tokens):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", re.IGNORECASE
            )
            assert not pattern.search(text), f"{case_id}: {section} leaks token {token!r}"
        for path in sorted(paths):
            assert path not in text, f"{case_id}: {section} leaks path {path!r}"
        for basename in sorted(basenames):
            assert basename not in text.lower(), (
                f"{case_id}: {section} leaks path basename {basename!r}"
            )
        for segment in sorted(path_segments):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(segment)}(?![A-Za-z0-9_])", re.IGNORECASE
            )
            assert not pattern.search(text), f"{case_id}: {section} leaks path segment {segment!r}"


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


def test_prior_comment_leak_is_detected():
    """Regression: a leak term in `prior_comment` (a model-input section
    rendered by `render_review_payload`) must fail the guard too."""
    diff_text, manifest, meta = fixtures.CORPUS["path_traversal"]()
    leaked_meta = dict(meta, prior_comment="## Summary\npath traversal in src/app/files.py\n")
    with pytest.raises(AssertionError, match="prior_comment leaks"):
        _assert_clean("path_traversal", diff_text, manifest, leaked_meta)


def test_partial_path_leaks_are_detected():
    """Regression: basename-only or path-segment leaks (not just full
    paths) fail the guard across title, body, and prior_comment."""
    diff_text, manifest, meta = fixtures.CORPUS["path_traversal"]()
    for section in ("title", "body"):
        leaked = dict(meta)
        leaked[section] = f"{meta[section]} files.py"
        with pytest.raises(AssertionError, match="path basename"):
            _assert_clean("path_traversal", diff_text, manifest, leaked)
    leaked_prior = dict(meta, prior_comment="## Summary\nSee files.py for details.\n")
    with pytest.raises(AssertionError, match="path basename"):
        _assert_clean("path_traversal", diff_text, manifest, leaked_prior)
    leaked_segment = dict(meta, body=f"{meta['body']} files")
    with pytest.raises(AssertionError, match="path segment"):
        _assert_clean("path_traversal", diff_text, manifest, leaked_segment)
