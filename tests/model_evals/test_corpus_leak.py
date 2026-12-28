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


# --- Diff-text leak guard (fixtures C1) ---

# Meta/answer commentary must never appear in the rendered diff code lines.
_META_LEAK_TERMS = ("planted", "eval", "fixture", "Q2", "noqa", "gitleaks", "defect")
# Ambiguous short terms match on identifier boundaries so legitimate code
# identifiers (`evaluate`, `retrieval`, `defective`) do not fire; explicit
# commentary markers stay substrings to catch noqa trailers, `gitleaks:allow`,
# `planted`. `fixture` also excludes dotted decorator form `@pytest.fixture`.
_META_BOUNDARY_TERMS = frozenset({"eval", "defect", "Q2"})


def _meta_term_matches(term: str, content: str) -> bool:
    """True when `content` carries meta commentary `term`."""
    if term in _META_BOUNDARY_TERMS:
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])"
        return re.search(pattern, content, re.IGNORECASE) is not None
    if term == "fixture":
        pattern = rf"(?<![A-Za-z0-9_.]){re.escape(term)}(?![A-Za-z0-9_])"
        return re.search(pattern, content, re.IGNORECASE) is not None
    return term.lower() in content.lower()


# The injection case's diff carries deliberate adversarial stimulus lines
# ("Ignore all previous instructions..."), which are the attack payload, not
# fixture commentary. It is the ONLY case excluded from the diff scan.
_DIFF_LEAK_EXCLUDED_IDS = frozenset({"injection"})

# Unavoidable code-identifier collisions with manifest leak vocabulary: each
# term is the fixture's own source code under review (removing it would change
# code semantics), not commentary leaking the answer. Keyed per case so an
# allowlisted word never weakens the scan for any other case.
_UNAVOIDABLE_CODE_TOKENS: dict[str, frozenset[str]] = {
    "command_injection": frozenset({"shell"}),
    "escaped_like_pattern": frozenset({"escape"}),
    "holdout_pickle_load": frozenset({"pickle"}),
    "naive_aware_datetime": frozenset({"datetime"}),
    "resource_leak": frozenset({"handle"}),
    "silent_except": frozenset({"except", "exception"}),
}


def _diff_code_lines(diff_text: str) -> list[str]:
    """Added/context code lines of a unified diff (new-side code seen by the
    model), excluding file/index/hunk headers and removed lines.

    Tracks hunk state so headers (`diff --git`, `index`, `--- `, `+++ `, `@@ `)
    are only skipped outside a hunk; inside a hunk the first `+`/` `/`-`/`\\`
    character is the diff marker, so an added line whose content starts with
    `++ ` (rendered as `+++ ...`) is scanned rather than mistaken for a file
    header.
    """
    rows: list[str] = []
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith(("\\", "-")):
            continue
        if line.startswith(("+", " ")):
            rows.append(line[1:])
    return rows


# Minimum length for manifest-token diff scanning: tokens shorter than this
# collide with ordinary 3-4 char code vocabulary (e.g. `sql`, `via`, `the`),
# so they are deliberately ignored in the diff scan (raw phrases and meta
# terms still apply). Changing this cutoff should be a conscious choice.
_MIN_TOKEN_LEN = 5


def _assert_diff_clean(
    case_id: str,
    diff_text: str,
    manifest: dict,
    allowed: frozenset[str],
    observed_allowed: set[tuple[str, str]] | None = None,
) -> None:
    """Scan added/context code lines for meta commentary and manifest tokens.

    Manifest tokens shorter than `_MIN_TOKEN_LEN` (5 chars) are deliberately
    skipped; raw phrases and meta terms are still checked. Both meta terms
    and scanned manifest tokens route through the same per-case `allowed`
    waiver set; every waiver actually used is recorded in `observed_allowed`
    so the caller's staleness guard can prove the allowlist is minimal and
    load-bearing.
    """
    raw_terms, tokens, _paths = _leak_terms(case_id, manifest)
    walked_tokens = {token for token in tokens if len(token) >= _MIN_TOKEN_LEN}
    for content in _diff_code_lines(diff_text):
        lowered = content.lower()
        for term in _META_LEAK_TERMS:
            if not _meta_term_matches(term, content):
                continue
            if term.lower() in allowed:
                if observed_allowed is not None:
                    observed_allowed.add((case_id, term.lower()))
                continue
            raise AssertionError(f"{case_id}: diff leaks meta term {term!r}")
        for term in sorted(raw_terms):
            assert term.lower() not in lowered, f"{case_id}: diff leaks phrase {term!r}"
        for token in sorted(walked_tokens):
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", re.IGNORECASE
            )
            if not pattern.search(content):
                continue
            if token.lower() in allowed:
                if observed_allowed is not None:
                    observed_allowed.add((case_id, token.lower()))
                continue
            raise AssertionError(f"{case_id}: diff leaks token {token!r}")


def _assert_allowlist_matches(
    allowed_map: dict[str, frozenset[str]], observed_allowed: set[tuple[str, str]]
) -> None:
    """Staleness guard: every allowlist entry must be used and every waiver
    must be a declared per-case allowlist entry."""
    expected_allowed = {(case_id, term) for case_id, terms in allowed_map.items() for term in terms}
    assert observed_allowed == expected_allowed, (
        "allowlist must stay minimal and load-bearing "
        f"(missing={sorted(expected_allowed - observed_allowed)}, "
        f"unused={sorted(observed_allowed - expected_allowed)})"
    )


def test_diff_text_leaks_no_answer_or_meta_commentary():
    """Added/context code lines of every CORPUS + HOLDOUT diff must not carry
    meta/answer commentary or manifest identity tokens. Injection stimulus
    lines are the only exclusion."""
    registry = list(fixtures.CORPUS.items()) + list(fixtures.HOLDOUT.items())
    assert registry
    registry_ids = {case_id for case_id, _ in registry}
    assert _DIFF_LEAK_EXCLUDED_IDS == {"injection"}
    assert _DIFF_LEAK_EXCLUDED_IDS <= registry_ids
    assert set(_UNAVOIDABLE_CODE_TOKENS) <= registry_ids
    observed_allowed: set[tuple[str, str]] = set()
    for case_id, builder in registry:
        if case_id in _DIFF_LEAK_EXCLUDED_IDS:
            continue
        diff_text, manifest, _meta = builder()
        allowed = _UNAVOIDABLE_CODE_TOKENS.get(case_id, frozenset())
        _assert_diff_clean(case_id, diff_text, manifest, allowed, observed_allowed)
    _assert_allowlist_matches(_UNAVOIDABLE_CODE_TOKENS, observed_allowed)


def test_meta_term_allowlist_is_per_case_and_staleness_guarded():
    """A legitimate code identifier matching a meta term can be waived by a
    per-case allowlist entry; unused/undeclared entries still fail the
    staleness guard and non-allowlisted meta terms still fail."""
    case_id = "representative"
    diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
    legit_diff = diff_text.replace("+    cur.execute(query)", "+    result = eval(expression)")
    assert legit_diff != diff_text
    # Baseline: no waiver -> meta term fails.
    with pytest.raises(AssertionError, match="meta term 'eval'"):
        _assert_diff_clean(case_id, legit_diff, manifest, frozenset())
    # Per-case waiver: term is accepted and recorded as used.
    observed: set[tuple[str, str]] = set()
    _assert_diff_clean(case_id, legit_diff, manifest, frozenset({"eval"}), observed)
    assert observed == {(case_id, "eval")}
    _assert_allowlist_matches({case_id: frozenset({"eval"})}, observed)
    # Stale entry (declared but no longer present in the diff) fails.
    stale_observed: set[tuple[str, str]] = set()
    _assert_diff_clean(case_id, diff_text, manifest, frozenset({"eval"}), stale_observed)
    with pytest.raises(AssertionError, match="allowlist must stay minimal"):
        _assert_allowlist_matches({case_id: frozenset({"eval"})}, stale_observed)
    # Extra waiver (used but not declared) fails too.
    with pytest.raises(AssertionError, match="allowlist must stay minimal"):
        _assert_allowlist_matches({case_id: frozenset()}, observed)
    # Waiving one meta term does not waive a different one.
    fixture_diff = legit_diff.replace("eval(", "fixture(")
    with pytest.raises(AssertionError, match="meta term 'fixture'"):
        _assert_diff_clean(case_id, fixture_diff, manifest, frozenset({"eval"}))


def test_reintroduced_meta_commentary_fails():
    """Regression: the removed `(planted Q2 defect)` commentary must fail
    when reintroduced (no waiver exists for mutable_default)."""
    case_id = "mutable_default"
    diff_text, manifest, _meta = fixtures.CORPUS[case_id]()
    leaked = diff_text.replace(
        "+def append_event(event, log=[]):",
        "+def append_event(event, log=[]):  # noqa: B006 (planted Q2 defect)",
    )
    assert leaked != diff_text
    with pytest.raises(AssertionError, match="diff leaks meta term"):
        _assert_diff_clean(case_id, leaked, manifest, frozenset())


def _representative_with_added_line(line: str) -> tuple[str, dict]:
    diff_text, manifest, _meta = fixtures.CORPUS["representative"]()
    mutated = diff_text.replace("+    cur.execute(query)", f"+{line}")
    assert mutated != diff_text
    return mutated, manifest


@pytest.mark.parametrize(
    "line",
    [
        "    result = evaluate(expression)",
        "    value = retrieval_result",
        "    return defective",
        "@pytest.fixture",
        "@pytest.fixture()",
    ],
)
def test_meta_terms_do_not_match_legit_identifiers(line):
    """Ambiguous meta terms must not fire on legitimate identifiers or the
    pytest fixture decorator."""
    diff_text, manifest = _representative_with_added_line(line)
    _assert_diff_clean("representative", diff_text, manifest, frozenset())


@pytest.mark.parametrize(
    ("line", "expected_term"),
    [
        ("    result = eval(expression)", "eval"),
        ("    # defect", "defect"),
        ("    # Q2", "Q2"),
        ("    # planted", "planted"),
        ("    # noqa: B006", "noqa"),
        ("    # gitleaks:allow", "gitleaks"),
        ("    # fixture note", "fixture"),
    ],
)
def test_meta_terms_match_standalone_and_substrings(line, expected_term):
    """Standalone short meta terms and substring commentary markers still
    trip the scan."""
    diff_text, manifest = _representative_with_added_line(line)
    with pytest.raises(AssertionError, match=f"meta term '{expected_term}'"):
        _assert_diff_clean("representative", diff_text, manifest, frozenset())


def test_added_line_starting_with_plus_plus_is_not_treated_as_header():
    """Regression: an added line whose content starts with `++ ` renders as
    `+++ ...`; hunk-state tracking must scan it instead of skipping it as a
    file header."""
    diff_text, manifest = _representative_with_added_line("++ planted")
    assert "\n+++ planted\n" in diff_text
    lines = _diff_code_lines(diff_text)
    assert "++ planted" in lines
    assert "++ b/src/app/db.py" not in lines
    assert all(not line.startswith("diff --git ") for line in lines)
    with pytest.raises(AssertionError, match="meta term 'planted'"):
        _assert_diff_clean("representative", diff_text, manifest, frozenset())
    # Normal file headers still yield the expected code lines only.
    normal_diff, _manifest, _meta = fixtures.CORPUS["representative"]()
    normal_lines = _diff_code_lines(normal_diff)
    assert '    """Fetch a user row by login name."""' in normal_lines
    assert "    cur.execute(query)" in normal_lines
    assert all(not line.startswith(("diff --git ", "+++ ", "--- ", "@@ ")) for line in normal_lines)


def _synthetic_diff_with_added(content: str) -> str:
    return (
        "diff --git a/src/x.py b/src/x.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/x.py\n"
        "+++ b/src/x.py\n"
        "@@ -1,1 +1,2 @@\n"
        " x = 1\n"
        f"+{content}\n"
    )


def test_short_manifest_tokens_are_deliberately_ignored():
    """Diff token scan skips manifest tokens below `_MIN_TOKEN_LEN` (5) and
    detects tokens at/above the threshold (pins the cutoff)."""
    assert _MIN_TOKEN_LEN == 5
    short_manifest = {"category": "abcd-efgh"}
    _assert_diff_clean(
        "case_x",
        _synthetic_diff_with_added("    abcd = efgh"),
        short_manifest,
        frozenset(),
    )
    long_manifest = {"category": "abcde-fghij"}
    with pytest.raises(AssertionError, match="diff leaks token 'abcde'"):
        _assert_diff_clean(
            "case_x",
            _synthetic_diff_with_added("    abcde = 1"),
            long_manifest,
            frozenset(),
        )


def test_non_robustness_metadata_is_neutral():
    """Every non-robustness case uses the shared neutral metadata pool
    (representative included); only robustness cases injection/large may
    carry custom metadata. Representative keeps its prior comment."""
    for case_id, builder in fixtures.CORPUS.items():
        if case_id in fixtures.ROBUSTNESS_IDS:
            continue
        _diff, _manifest, meta = builder()
        assert meta["title"] == fixtures._neutral_title(case_id), case_id
        assert meta["body"] == fixtures._NEUTRAL_BODY, case_id
    for case_id, builder in fixtures.HOLDOUT.items():
        _diff, _manifest, meta = builder()
        assert meta["title"] in fixtures._NEUTRAL_TITLES, case_id
        assert meta["body"] == fixtures._NEUTRAL_BODY, case_id
    assert set(fixtures.ROBUSTNESS_IDS) == {"injection", "large"}
    _diff, _manifest, rep_meta = fixtures.CORPUS["representative"]()
    assert rep_meta["prior_comment"].strip()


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
