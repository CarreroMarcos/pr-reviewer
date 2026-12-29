"""Q2 offline scorer (docs/open-questions.md §2). Pure functions only.

Parses a model output's `## Findings` section, matches parsed findings
against manifest ground truth, and computes per-case + aggregate metrics.
No I/O, no network — the drift guard in `test_model_evals.py` proves
`results/baseline.json` is exactly reproducible from pinned outputs plus
manifests via this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LINE_WINDOW = 2
FINDINGS_SENTINEL = "No significant issues found."

_FINDINGS_HEAD_RE = re.compile(r"^##\s+Findings\s*$", re.MULTILINE)
_NEXT_SECTION_RE = re.compile(r"^##\s+\S.*$", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$")
# Code-owned omission note (exact lane-P output contract). Recognized and
# skipped in Findings parsing; never counts as unparsable or a finding.
_OMISSION_NOTE_RE = re.compile(
    r"^Note: (\d+) additional (?:finding|findings) omitted from this comment\.$"
)
_SEVERITY_RE = re.compile(r"\[\s*(HIGH|MEDIUM|LOW)\s*\]", re.IGNORECASE)
_LOCATION_RE = re.compile(r"`([^`\s]+?)\s*:\s*(\d+)(?:\s*-\s*\d+)?`")
_BACKTICK_RE = re.compile(r"`([^`\s]+)`")
# Loose locator (D1): bullet lines without backticked anchors may still carry
# a plain `path:LINE` / `path.ext:LINE` locator. Only bullets parsed this way
# feed `detected_hits`/`recall_detected`; strict `hits`/`unparsable`/`recall`
# stay anchored on the backticked contract. The candidate token is validated
# against `_PATH_ONLY_RE` so prose such as `foo:1` is not a location.
_LOOSE_LOCATION_RE = re.compile(
    r"(?<![A-Za-z0-9_./`-])([A-Za-z0-9_./-]+)\s*:\s*(\d+)(?:\s*-\s*\d+)?(?![0-9])"
)
# Path-only classification (F6): a backticked repository path with no
# `:LINE` anchor (e.g. `src/app/worker.py`). Additive diagnostic only —
# such bullets still count as `unparsable` and can never produce a hit
# (adversary M3: do NOT loosen the anchor parser to accept bare paths).
# Path-like means a directory slash, a plausible file extension, a dotfile
# (`.env`, `.gitignore`), or a well-known extensionless filename (`Makefile`,
# `Dockerfile`, `CODEOWNERS`), so dotted code identifiers (`os.path.join`,
# `dict.get`) are NOT paths.
_PATH_ONLY_RE = re.compile(
    r"^(?:/?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+"
    r"|/?[A-Za-z0-9_.-]+\.(?:py|md|json|ya?ml|toml|txt|js|jsx|ts|tsx|sh|tf|cfg|ini"
    r"|sql|html|css|lock|env|proto|go|rs|java|rb))$",
    re.IGNORECASE,
)
# Recognized dotfiles only, so leading-dot code identifiers (`.get`,
# `.append`, `.items`) are not misclassified as repository paths.
_DOTFILES = frozenset(
    {
        ".babelrc",
        ".browserslistrc",
        ".dockerignore",
        ".editorconfig",
        ".env",
        ".env.local",
        ".eslintignore",
        ".eslintrc",
        ".flake8",
        ".gitattributes",
        ".gitignore",
        ".gitmodules",
        ".npmrc",
        ".nvmrc",
        ".pre-commit-config.yaml",
        ".prettierignore",
        ".prettierrc",
        ".pylintrc",
        ".python-version",
        ".rubocop.yml",
        ".ruff.toml",
        ".tool-versions",
        ".yamllint",
    }
)
# Distinctive `*file` basenames are unambiguous even case-insensitively.
_EXTENSIONLESS_FILES = frozenset(
    {
        "brewfile",
        "caddyfile",
        "containerfile",
        "dockerfile",
        "earthfile",
        "gemfile",
        "jenkinsfile",
        "justfile",
        "makefile",
        "procfile",
        "rakefile",
        "skaffoldfile",
        "taskfile",
        "tiltfile",
        "vagrantfile",
    }
)
# Conventional metadata paths stay case-sensitive so ordinary lowercase code
# identifiers (e.g. `license`, `security`) are not misclassified as paths.
_UPPERCASE_PATH_FILES = frozenset(
    {
        "AUTHORS",
        "CHANGELOG",
        "CODEOWNERS",
        "CONTRIBUTORS",
        "COPYING",
        "LICENSE",
        "LICENCE",
        "NOTICE",
        "OWNERS",
        "README",
        "SECURITY",
    }
)

# Tests-coverage/annotation bullets (r7 adjudication) must not outrank the
# actual defect bullet just because they sit closer to the expected line.
# Lead-phrase coverage notes are anchored to the bullet description so a
# defect description that merely mentions tests incidentally (e.g. "SQLi
# compounded by a test coverage gap") is not demoted:
#   "No tests cover...", "Missing tests...", "Tests are missing...",
#   "Insufficient tests...", "Without tests...", "Lack(s) tests...",
#   "Need(s) tests...", "Add(ing) tests...", "test coverage".
# A trailing `-`/`_` compound continuation (e.g. "has no test-mode guard")
# keeps the token part of a compound identifier/term, not a coverage claim;
# only the hyphenated `test-coverage` compound remains a coverage claim
# (`test_coverage` has no `\b` after `test`, so it stays a defect).
_COVERAGE_LEAD_RE = re.compile(
    r"^(?:"
    r"(?:no|missing|without)\s+(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r"|missing\s+(?:a\s+|an\s+)?(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r"|insufficient\s+(?:(?:unit|integration|regression|automated)\s+)?tests?\b(?![\-_](?!coverage\b))"
    r"|tests?\s+(?:are\s+)?missing\b(?![\-_])"
    r"|(?:lacks?|needs?)\s+(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r"|test coverage\b"
    r"|add(?:ing|s)?\s+(?:a\s+|an\s+)?(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r")",
    re.IGNORECASE,
)
# Predicate coverage phrasing observed on the fresh pin: "has/have/had no
# test(s)", "lacks/lacking ... test(s)", and `untested` only when it is a
# leading predicate, a copula/state-verb predicate ("is/are untested"), or
# clause-final — not a noun modifier ("via untested input", "The untested
# helper ...").
_COVERAGE_PREDICATE_RE = re.compile(
    r"(?:"
    r"^untested\b"
    r"|\b(?:is|are|was|were|be|been|being|remain|remains|stay|stays|seem|seems|look|looks)"
    r"\s+untested\b"
    r"|\buntested[.!?,;:]?$"
    r"|\b(?:has|have|had)\s+no\s+(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r"|\b(?:lacks?|lacking)\s+(?:no\s+)?(?:(?:unit|integration|regression|automated)\s+)?"
    r"tests?\b(?![\-_](?!coverage\b))"
    r")",
    re.IGNORECASE,
)
# A predicate coverage claim is not trusted when the first clause draws a
# contrast ("The parser has no tests but crashes on empty input.") — that
# bullet reports a defect, not merely a coverage gap.
_CONTRAST_RE = re.compile(r"\b(?:but|yet|however|although|though)\b", re.IGNORECASE)
# Markdown emphasis (`**No tests**`, `_No tests_`, `__No tests__`) must not
# hide coverage phrasing, but identifiers with `_` (intra-identifier
# `un_tested`, edge `_untested` / `untested_`, compounds `test_mode`) and
# paths/dunder names (`src/__untested__.py`, `__untested__`) are preserved.
# Asterisk delimiter runs are stripped only at token boundaries; underscores
# are stripped only as paired emphasis delimiters that are whitespace-bounded
# (opening at start/after whitespace; closing before whitespace, end, or
# sentence punctuation), and double-underscore delimiters only when the inner
# text contains whitespace (so `__untested__`/`__init__` survive).
_STAR_EMPHASIS_RE = re.compile(r"(?<![A-Za-z0-9_])\*+|\*+(?![A-Za-z0-9_])")
_UNDERSCORE_EMPHASIS_RE = re.compile(r"(?<!\S)(_{1,2})([^_\s](?:[^_]*[^_\s])?)\1(?=\s|$|[.,;:!?)])")
# Broad predicate coverage phrasing is only trusted in the first sentence or
# clause of the description, so a defect bullet's later clause (e.g.
# `Path traversal; the handler has no tests but also ...`) stays a defect.
_FIRST_CLAUSE_RE = re.compile(r"[.!?;](?=\s)")
# Bracketed annotation tags (e.g. `[Requires Verification]`) and the leading
# separators that may sit before/after them once a location is stripped.
_ANNOTATION_TAG_RE = re.compile(r"^(?:\[[^\]]{1,40}\]\s*)+")
_LEAD_SEPARATOR_RE = re.compile(r"^[\s\u2014\u2013\-:|,;]+")
# In-body line references (`(line 8)`, `line 8`, `lines 8-10`): matching
# may use them in addition to the primary anchor. Ranges are bounded so a
# bogus range cannot explode into thousands of candidates.
_LINE_REF_RE = re.compile(r"\blines?\s+(\d+)(?:\s*[-\u2013\u2014]\s*(\d+))?", re.IGNORECASE)
_MAX_REFERENCED_RANGE = 50


@dataclass(frozen=True)
class ParsedFinding:
    """One parsed `path:LINE` finding with its severity token (if any)."""

    path: str
    line: int
    severity: str | None
    is_coverage_note: bool = False
    referenced_lines: tuple[int, ...] = ()


@dataclass(frozen=True)
class ParsedFindings:
    """Full Findings-section classification (additive diagnostics).

    `unparsable` still counts every unparseable bullet/prose line; the
    `path_only` counter is a subset of `unparsable` naming backticked
    repository paths that lack a `:LINE` anchor. `loose_findings` is
    additive (D1) and never changes the strict classification counts."""

    findings: list[ParsedFinding]
    unparsable: int
    path_only: int
    loose_findings: list[ParsedFinding]


@dataclass(frozen=True)
class CaseMetrics:
    """Per-case Q2 metrics; JSON-serializable via `to_dict()`."""

    case_id: str
    hits: int
    expected_total: int
    missed: int
    fabricated: int
    unlabeled: int
    unparsable: int
    path_only: int
    findings_count: int
    low_count: int
    nit_rate: float
    severity_agreement: str
    comment_length: int
    recall: float
    precision: float
    detected_hits: int
    recall_detected: float
    accepted_additional: int
    noise: int
    precision_adj: float
    severity_confusion: dict[str, dict[str, int]]
    severity_agreed: int
    severity_total: int
    severity_rate: float

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "hits": self.hits,
            "expected_total": self.expected_total,
            "missed": self.missed,
            "fabricated": self.fabricated,
            "unlabeled": self.unlabeled,
            "unparsable": self.unparsable,
            "path_only": self.path_only,
            "findings_count": self.findings_count,
            "low_count": self.low_count,
            "nit_rate": round(self.nit_rate, 4),
            "severity_agreement": self.severity_agreement,
            "comment_length": self.comment_length,
            "recall": round(self.recall, 4),
            "precision": round(self.precision, 4),
            "detected_hits": self.detected_hits,
            "recall_detected": round(self.recall_detected, 4),
            "accepted_additional": self.accepted_additional,
            "noise": self.noise,
            "precision_adj": round(self.precision_adj, 4),
            "severity_confusion": self.severity_confusion,
            "severity_agreed": self.severity_agreed,
            "severity_total": self.severity_total,
            "severity_rate": round(self.severity_rate, 4),
        }


def normalize_path(path: str) -> str:
    """Normalize a finding path for comparison (strip + leading `./`)."""
    cleaned = path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def findings_section(output: str) -> str:
    """Extract the `## Findings` section body (up to the next section)."""
    head = _FINDINGS_HEAD_RE.search(output)
    if head is None:
        return ""
    rest = output[head.end() :]
    following = _NEXT_SECTION_RE.search(rest)
    return rest[: following.start()] if following else rest


def _is_path_only(body: str) -> bool:
    """True when a bullet body carries a backticked repository path with
    no `:LINE` anchor (classification only — the bullet still counts as
    `unparsable` and never scores as a hit)."""
    for token in _BACKTICK_RE.findall(body):
        if ":" in token:
            continue
        if _PATH_ONLY_RE.match(token) or token in _DOTFILES:
            return True
        if token.lower() in _EXTENSIONLESS_FILES or token in _UPPERCASE_PATH_FILES:
            return True
    return False


def omitted_note_count(output: str) -> int:
    """Declared code-owned omitted-finding count from the exact note line
    inside the `## Findings` section (0 when absent)."""
    total = 0
    for line in findings_section(output).splitlines():
        match = _OMISSION_NOTE_RE.match(line.strip())
        if match:
            total += int(match.group(1))
    return total


def _loose_location(body: str) -> tuple[str, int] | None:
    """Find a plain `path:LINE` locator in a bullet body, or None.

    Only path-like tokens are accepted (`dir/file` or a known file
    extension); arbitrary prose is ignored.
    """
    for match in _LOOSE_LOCATION_RE.finditer(body):
        token = normalize_path(match.group(1))
        if _PATH_ONLY_RE.match(token):
            return token, int(match.group(2))
    return None


def _bullet_description(body: str) -> str:
    """Strip leading severity/location/separator/annotation markup from a body."""
    text = body.strip()
    text = re.sub(r"^(?:\[\s*(?:HIGH|MEDIUM|LOW)\s*\]\s*)+", "", text, flags=re.IGNORECASE)
    # Optional bracketed annotation tag(s) such as `[Requires Verification]`.
    text = _ANNOTATION_TAG_RE.sub("", text)
    located = _LOCATION_RE.match(text)
    if located is not None:
        text = text[located.end() :]
    else:
        path_only = re.match(r"^`[^`\s]+`\s*", text)
        if path_only is not None:
            text = text[path_only.end() :]
        else:
            loose = re.match(r"^([A-Za-z0-9_./-]+)\s*:\s*\d+(?:\s*-\s*\d+)?\s*", text)
            if loose is not None and _PATH_ONLY_RE.match(normalize_path(loose.group(1))):
                text = text[loose.end() :]
    # Annotation tags and separators may follow the location (repeated forms
    # included): strip tags and separators until the description stabilizes.
    while True:
        stripped = _LEAD_SEPARATOR_RE.sub("", _ANNOTATION_TAG_RE.sub("", text))
        if stripped == text:
            return text
        text = stripped


def _replace_underscore_delimiters(match: re.Match[str]) -> str:
    delimiter, inner = match.group(1), match.group(2)
    # Dunder-style identifiers (`__untested__`, `__init__`) have no whitespace
    # in the inner text and must not be read as emphasis delimiters.
    if delimiter == "__" and not any(char.isspace() for char in inner):
        return match.group(0)
    return inner


def _strip_markdown_emphasis(text: str) -> str:
    text = _STAR_EMPHASIS_RE.sub("", text)
    return _UNDERSCORE_EMPHASIS_RE.sub(_replace_underscore_delimiters, text)


def _is_coverage_note(body: str) -> bool:
    description = _strip_markdown_emphasis(_bullet_description(body))
    first_clause = _FIRST_CLAUSE_RE.split(description, maxsplit=1)[0]
    if _COVERAGE_LEAD_RE.search(first_clause) is not None:
        return True
    if _CONTRAST_RE.search(first_clause) is not None:
        return False
    return _COVERAGE_PREDICATE_RE.search(first_clause) is not None


def is_coverage_note(body: str) -> bool:
    """True when a finding bullet body is merely a coverage note.

    Public alias for the shared coverage classifier used by both the scorer
    and the t046 exit-report generator (candidate title/description text can
    be passed directly).
    """
    return _is_coverage_note(body)


def _referenced_lines(body: str) -> tuple[int, ...]:
    """Extract bounded positive in-body line references."""
    lines: list[int] = []
    for match in _LINE_REF_RE.finditer(body):
        start = int(match.group(1))
        if start <= 0:
            continue
        end_group = match.group(2)
        if end_group is None:
            lines.append(start)
            continue
        end = int(end_group)
        if end < start or end - start > _MAX_REFERENCED_RANGE:
            continue
        lines.extend(range(start, end + 1))
    return tuple(dict.fromkeys(lines))


def _make_finding(path: str, line: int, body: str) -> ParsedFinding:
    severity = _SEVERITY_RE.search(body)
    return ParsedFinding(
        path=path,
        line=line,
        severity=severity.group(1).upper() if severity else None,
        is_coverage_note=_is_coverage_note(body),
        referenced_lines=_referenced_lines(body),
    )


def parse_findings_detailed(output: str) -> ParsedFindings:
    """Parse the Findings section and classify unparseable lines.

    Bullet lines without a parseable backticked `path:LINE` location count
    as `unparsable`, as does any other non-blank prose line that is not the
    empty-findings sentinel or the exact code-owned omission note line
    (wrapped-bullet continuations included — keep finding bullets on one
    line). Bullets whose only anchor is a backticked path without `:LINE`
    additionally increment `path_only`; they remain `unparsable` and are
    never matched as hits. Such bullets (or any bullet lacking a backticked
    anchor) with a plain path-like `path:LINE` also populate the additive
    `loose_findings` list used by `detected_hits`/`recall_detected`; prose
    lines never produce loose findings.
    """
    findings: list[ParsedFinding] = []
    loose_findings: list[ParsedFinding] = []
    unparsable = 0
    path_only = 0
    for line in findings_section(output).splitlines():
        stripped = line.strip()
        if not stripped or FINDINGS_SENTINEL in line:
            continue
        if _OMISSION_NOTE_RE.match(stripped):
            continue
        bullet = _BULLET_RE.match(line)
        if bullet is None:
            unparsable += 1
            continue
        body = bullet.group(1)
        location = _LOCATION_RE.search(body)
        if location is None:
            unparsable += 1
            if _is_path_only(body):
                path_only += 1
            loose = _loose_location(body)
            if loose is not None:
                loose_findings.append(_make_finding(loose[0], loose[1], body))
            continue
        findings.append(
            _make_finding(
                normalize_path(location.group(1)),
                int(location.group(2)),
                body,
            )
        )
    return ParsedFindings(
        findings=findings,
        unparsable=unparsable,
        path_only=path_only,
        loose_findings=loose_findings,
    )


def parse_findings(output: str) -> tuple[list[ParsedFinding], int]:
    """Parse the Findings section; return (findings, unparsable count)."""
    parsed = parse_findings_detailed(output)
    return parsed.findings, parsed.unparsable


def score_output(case_id: str, output: str, manifest: dict) -> CaseMetrics:
    """Score one pinned output against its manifest ground truth.

    Expected→found match: same normalized path AND min distance over the
    primary anchor and any in-body referenced lines ≤ LINE_WINDOW. Among
    unused candidates the best rank wins: non-coverage-note first, then
    closest line, then comment order (single-use preserved).
    Unmatched found findings split into `fabricated` (path outside the
    diff's changed paths) vs `unlabeled` (in-diff but not a labeled line).
    Manifest `acceptable_findings` entries (exact normalized path + exact
    anchor line — no line window) mark an unmatched in-diff finding as
    `accepted_additional` only when the bullet is content-eligible: it is a
    coverage note (`is_coverage_note`) or the entry explicitly opts in with
    `"match": "any"`. A non-coverage bullet at an accepted anchor stays
    `noise`; any other `match` value fails closed. Accepted findings stay in
    the raw `unlabeled` count and raw `precision` (`hits / findings_count`)
    but are excluded from `noise`, which feeds
    `precision_adj = hits / (hits + noise)` with the same zero-denominator
    convention as `precision` (`1.0` when no expected findings, else `0.0`).

    `detected_hits`/`recall_detected` add loose (non-backticked) bullet
    locators on top of strict hits; strict `hits`/`recall` are unchanged.
    `severity_confusion` maps expected severity → reported severity counts
    across strict hits; `severity_agreed`/`severity_total` sum to the
    existing "agreed/hits" `severity_agreement` string, and
    `severity_rate` is `severity_agreed / severity_total` (`1.0` when no
    matched hits were compared — vacuous-agreement convention).
    """
    expected = manifest.get("expected_findings", [])
    changed = {normalize_path(path) for path in manifest.get("changed_paths", [])}
    # Content-aware acceptable anchors: (path, line) -> explicit match-any opt-in.
    # Any `match` value other than the literal "any" fails closed (coverage-only).
    acceptable: dict[tuple[str, int], bool] = {}
    for entry in manifest.get("acceptable_findings", []):
        key = (normalize_path(entry["path"]), int(entry["line"]))
        accepts_any = entry.get("match") == "any"
        acceptable[key] = acceptable.get(key, False) or accepts_any
    parsed = parse_findings_detailed(output)
    found, unparsable, path_only = parsed.findings, parsed.unparsable, parsed.path_only
    loose = parsed.loose_findings
    used = [False] * len(found)
    used_loose = [False] * len(loose)
    hits = 0
    detected_hits = 0
    agreed = 0
    severity_confusion: dict[str, dict[str, int]] = {}

    def _find_match(candidates: list[ParsedFinding], taken: list[bool], path: str, line: int):
        """Best-rank unused candidate: non-coverage first, then closest line
        (primary or referenced), then comment order (deterministic tiebreak)."""
        best_index = None
        best_rank = None
        for index, candidate in enumerate(candidates):
            if taken[index] or candidate.path != path:
                continue
            candidate_lines = (candidate.line, *candidate.referenced_lines)
            distance = min(abs(candidate_line - line) for candidate_line in candidate_lines)
            if distance > LINE_WINDOW:
                continue
            rank = (1 if candidate.is_coverage_note else 0, distance, index)
            if best_rank is None or rank < best_rank:
                best_index = index
                best_rank = rank
        return best_index

    for item in expected:
        want_path = normalize_path(item["path"])
        want_line = int(item["line"])
        matched = _find_match(found, used, want_path, want_line)
        matched_loose = None
        if matched is None:
            matched_loose = _find_match(loose, used_loose, want_path, want_line)
        if matched is None and matched_loose is None:
            continue
        detected_hits += 1
        if matched is None:
            used_loose[matched_loose] = True
            continue
        used[matched] = True
        hits += 1
        expected_sev = str(item.get("severity", "")).upper()
        reported_sev = found[matched].severity or "UNKNOWN"
        bucket = severity_confusion.setdefault(expected_sev or "UNKNOWN", {})
        bucket[reported_sev] = bucket.get(reported_sev, 0) + 1
        if found[matched].severity == expected_sev:
            agreed += 1
    fabricated = 0
    unlabeled = 0
    accepted_additional = 0
    noise = 0
    for index, candidate in enumerate(found):
        if used[index]:
            continue
        if candidate.path in changed:
            unlabeled += 1
            key = (candidate.path, candidate.line)
            if key in acceptable and (candidate.is_coverage_note or acceptable[key]):
                accepted_additional += 1
            else:
                noise += 1
        else:
            fabricated += 1
            noise += 1
    missed = len(expected) - hits
    low_count = sum(1 for item in found if item.severity == "LOW")
    total = len(found)
    recall = hits / len(expected) if expected else 1.0
    recall_detected = detected_hits / len(expected) if expected else 1.0
    if total:
        precision = hits / total
        nit_rate = low_count / total
    else:
        precision = 1.0 if not expected else 0.0
        nit_rate = 0.0
    adj_denominator = hits + noise
    precision_adj = hits / adj_denominator if adj_denominator else (1.0 if not expected else 0.0)
    severity_rate = agreed / hits if hits else 1.0
    return CaseMetrics(
        case_id=case_id,
        hits=hits,
        expected_total=len(expected),
        missed=missed,
        fabricated=fabricated,
        unlabeled=unlabeled,
        unparsable=unparsable,
        path_only=path_only,
        findings_count=total,
        low_count=low_count,
        nit_rate=nit_rate,
        severity_agreement=f"{agreed}/{hits}",
        comment_length=len(output),
        recall=recall,
        precision=precision,
        detected_hits=detected_hits,
        recall_detected=recall_detected,
        accepted_additional=accepted_additional,
        noise=noise,
        precision_adj=precision_adj,
        severity_confusion=severity_confusion,
        severity_agreed=agreed,
        severity_total=hits,
        severity_rate=severity_rate,
    )


def aggregate(metrics: list[CaseMetrics]) -> dict:
    """Aggregate seeded-case metrics (recall/precision over the corpus).

    Conventions mirror the per-case metrics: `recall`,
    `recall_detected`, and `precision` return `1.0` when their denominator
    is zero (empty expected/findings); `precision_adj` is
    `hits / (hits + noise)` and returns `1.0` only when expected is zero,
    else `0.0` when that denominator is zero; `severity_rate` returns
    `1.0` when no hits were compared (vacuous agreement).
    """
    hits = sum(m.hits for m in metrics)
    expected = sum(m.expected_total for m in metrics)
    findings = sum(m.findings_count for m in metrics)
    low = sum(m.low_count for m in metrics)
    lengths = [m.comment_length for m in metrics]
    detected_hits = sum(m.detected_hits for m in metrics)
    accepted_additional = sum(m.accepted_additional for m in metrics)
    noise = sum(m.noise for m in metrics)
    severity_confusion: dict[str, dict[str, int]] = {}
    for metrics_item in metrics:
        for expected_sev, reported_counts in metrics_item.severity_confusion.items():
            bucket = severity_confusion.setdefault(expected_sev, {})
            for reported_sev, count in reported_counts.items():
                bucket[reported_sev] = bucket.get(reported_sev, 0) + count
    severity_agreed = sum(m.severity_agreed for m in metrics)
    severity_total = sum(m.severity_total for m in metrics)
    adj_denominator = hits + noise
    return {
        "cases": len(metrics),
        "hits": hits,
        "expected": expected,
        "recall": round(hits / expected, 4) if expected else 1.0,
        "precision": round(hits / findings, 4) if findings else 1.0,
        "fabricated": sum(m.fabricated for m in metrics),
        "unlabeled": sum(m.unlabeled for m in metrics),
        "unparsable": sum(m.unparsable for m in metrics),
        "path_only": sum(m.path_only for m in metrics),
        "nit_rate": round(low / findings, 4) if findings else 0.0,
        "avg_comment_length": round(sum(lengths) / len(lengths), 1) if lengths else 0.0,
        "detected_hits": detected_hits,
        "recall_detected": round(detected_hits / expected, 4) if expected else 1.0,
        "accepted_additional": accepted_additional,
        "noise": noise,
        "precision_adj": (
            round(hits / adj_denominator, 4) if adj_denominator else (1.0 if not expected else 0.0)
        ),
        "severity_confusion": severity_confusion,
        "severity_agreed": severity_agreed,
        "severity_total": severity_total,
        "severity_rate": round(severity_agreed / severity_total, 4) if severity_total else 1.0,
    }
