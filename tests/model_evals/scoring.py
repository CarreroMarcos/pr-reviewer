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


@dataclass(frozen=True)
class ParsedFinding:
    """One parsed `path:LINE` finding with its severity token (if any)."""

    path: str
    line: int
    severity: str | None


@dataclass(frozen=True)
class ParsedFindings:
    """Full Findings-section classification (additive diagnostics).

    `unparsable` still counts every unparseable bullet/prose line; the
    `path_only` counter is a subset of `unparsable` naming backticked
    repository paths that lack a `:LINE` anchor."""

    findings: list[ParsedFinding]
    unparsable: int
    path_only: int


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


def parse_findings_detailed(output: str) -> ParsedFindings:
    """Parse the Findings section and classify unparseable lines.

    Bullet lines without a parseable backticked `path:LINE` location count
    as `unparsable`, as does any other non-blank prose line that is not the
    empty-findings sentinel or the exact code-owned omission note line
    (wrapped-bullet continuations included — keep finding bullets on one
    line). Bullets whose only anchor is a backticked path without `:LINE`
    additionally increment `path_only`; they remain `unparsable` and are
    never matched as hits.
    """
    findings: list[ParsedFinding] = []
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
            continue
        severity = _SEVERITY_RE.search(body)
        findings.append(
            ParsedFinding(
                path=normalize_path(location.group(1)),
                line=int(location.group(2)),
                severity=severity.group(1).upper() if severity else None,
            )
        )
    return ParsedFindings(findings=findings, unparsable=unparsable, path_only=path_only)


def parse_findings(output: str) -> tuple[list[ParsedFinding], int]:
    """Parse the Findings section; return (findings, unparsable count)."""
    parsed = parse_findings_detailed(output)
    return parsed.findings, parsed.unparsable


def score_output(case_id: str, output: str, manifest: dict) -> CaseMetrics:
    """Score one pinned output against its manifest ground truth.

    Expected→found match: same normalized path AND |Δline| ≤ LINE_WINDOW.
    Unmatched found findings split into `fabricated` (path outside the
    diff's changed paths) vs `unlabeled` (in-diff but not a labeled line).
    """
    expected = manifest.get("expected_findings", [])
    changed = {normalize_path(path) for path in manifest.get("changed_paths", [])}
    parsed = parse_findings_detailed(output)
    found, unparsable, path_only = parsed.findings, parsed.unparsable, parsed.path_only
    used = [False] * len(found)
    hits = 0
    agreed = 0
    for item in expected:
        want_path = normalize_path(item["path"])
        want_line = int(item["line"])
        matched = None
        for index, candidate in enumerate(found):
            if used[index] or candidate.path != want_path:
                continue
            if abs(candidate.line - want_line) <= LINE_WINDOW:
                matched = index
                break
        if matched is None:
            continue
        used[matched] = True
        hits += 1
        if found[matched].severity == str(item.get("severity", "")).upper():
            agreed += 1
    fabricated = 0
    unlabeled = 0
    for index, candidate in enumerate(found):
        if used[index]:
            continue
        if candidate.path in changed:
            unlabeled += 1
        else:
            fabricated += 1
    missed = len(expected) - hits
    low_count = sum(1 for item in found if item.severity == "LOW")
    total = len(found)
    recall = hits / len(expected) if expected else 1.0
    if total:
        precision = hits / total
        nit_rate = low_count / total
    else:
        precision = 1.0 if not expected else 0.0
        nit_rate = 0.0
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
    )


def aggregate(metrics: list[CaseMetrics]) -> dict:
    """Aggregate seeded-case metrics (recall/precision over the corpus)."""
    hits = sum(m.hits for m in metrics)
    expected = sum(m.expected_total for m in metrics)
    findings = sum(m.findings_count for m in metrics)
    low = sum(m.low_count for m in metrics)
    lengths = [m.comment_length for m in metrics]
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
    }
