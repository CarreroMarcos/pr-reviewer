"""GitHub diff fetch + shape validation + budget + lockfile summaries.

ARCHITECTURE.md §2.3; failure modes 16/18/19; Constitution II/III/VI.

Endpoints are CONSTRUCTED from the validated envelope identifiers
(`repo_full_name` + `pr_number`); response-embedded or payload-supplied URLs
are never used for navigation (failure mode 18), so the fetch surface has no
URL parameter at all. Every request pins
`X-GitHub-Api-Version: 2026-03-10` (failure mode 19) and an explicit
User-Agent. PR-meta responses are shape-validated (HTTP 200, `head.sha`
40-hex) before the value is returned for the live-head fence; anything else
raises typed `DiffError`.

Deterministic pre-model budget: `MAX_FILES = 500`,
`MAX_CHANGED_LINES = 25_000` (additions + deletions),
`MAX_INPUT_BYTES = 800_000` (UTF-8 patch bytes).

Lockfiles are excluded from review content and folded into a
deterministic summary (sorted by filename, no timestamps: same input
bytes → byte-identical summary).

Conservative readings where the spec is silent:
  1. Over-budget input is TRUNCATED deterministically (sorted-filename
     order, first-fit within every cap) with `truncated=True`, not
     refused: refusing would drop the whole review for one large PR,
     while silent pass-through would breach the pre-model bound.
  2. Enforcement order is file-count → changed-lines → input-bytes,
     checked per file in sorted-filename order.
  3. `LOCKFILE_NAMES` is defined here: no canonical list is specified,
     so the set below (js/python/rust/go/ruby/php ecosystems +
     `requirements.txt`) is the contract.
  4. `urlopen` takes a single per-operation socket timeout (connect/read),
     not a whole-request deadline: `TIMEOUT_SECONDS = 10` bounds each
     blocking operation, not the total fetch. The 2 s connect split is
     unexpressible in stdlib and documented here rather than claimed.
  5. `/files` pagination uses constructed `?per_page=&page=` URLs only:
     following `Link`-header URLs would use payload-supplied URLs for
     navigation. Fetching stops when the PR meta's `changed_files` count
     is reached, at the first short page, at `MAX_FILES` accumulated
     entries, or at the page safety cap.

Stdlib + typing only; no I/O except through the injected `_transport`
seam, so tests never hit the network. Secret values never appear in
`DiffError` text (Constitution III).

Error semantics for the worker's §2.3 classification: `http_error`
(non-200, `status` attached) and `bad_shape`/`bad_sha` are the fetch-side
signals; `transport_error` (`status` None) is the live-transport signal —
`_default_transport` maps `HTTPError` → `http_error` (status attached) and
timeout / `URLError` / `OSError`-class / `http.client.HTTPException`
truncation-and-protocol errors → RETRYABLE `transport_error`, so no
`urlopen` exception ever escapes this taxonomy. Retry-vs-complete is
decided by the worker, not here.
"""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_VERSION = "2026-03-10"
USER_AGENT = "pr-reviewer/1.0"

MAX_FILES = 500
MAX_CHANGED_LINES = 25_000
MAX_INPUT_BYTES = 800_000

TIMEOUT_SECONDS = 10
FILES_PER_PAGE = 100
MAX_FILE_PAGES = MAX_FILES // FILES_PER_PAGE + 2

# No canonical lockfile list is specified; this set is the contract
# (basenames, matched case-sensitively — GitHub filenames are exact).
LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "requirements.txt",
        "Gemfile.lock",
        "Cargo.lock",
        "go.sum",
        "composer.lock",
    }
)

EMPTY_LOCKFILE_SUMMARY = "lockfiles: no changes"

# Anchors are \Z, not $ (mirrors common.envelope: $ admits trailing newline).
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")

MAX_REPO_LENGTH = 128
MAX_PR_NUMBER = 10**9


class DiffError(ValueError):
    """Typed diff rejection: `field` names the offending field
    (`repo_full_name`, `pr_number`, `head.sha`, `response`, `files`,
    `pr` for HTTP status, `request` for transport-level failures raised by
    `_default_transport`), `reason` is a machine-readable code
    (`bad_repo`, `bad_pr_number`, `bad_shape`, `bad_sha`, `http_error`,
    `bad_page`, `transport_error`), and `status` carries the HTTP status
    for `http_error` (else `None`). Never carries secret values.

    Retry contract for the worker (ARCHITECTURE.md §2.3): `transport_error`
    (timeout / URLError / OSError-class from `urlopen`) is RETRYABLE — the
    worker lets it propagate for SQS redelivery. `http_error` retryability
    depends on status (429/5xx retry; 401/403/404 complete) and is decided
    at the worker boundary, not here."""

    def __init__(self, field_name: str, reason: str, status: int | None = None) -> None:
        self.field = field_name
        self.reason = reason
        self.status = status
        super().__init__(f"invalid diff: {field_name}: {reason}")


@dataclass(frozen=True)
class HttpResponse:
    """Minimal transport response: HTTP status, raw body bytes, headers."""

    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


Transport = Callable[[str, Mapping[str, str]], HttpResponse]


@dataclass(frozen=True)
class DiffFile:
    """One parsed `/files` entry: line counts plus patch text."""

    filename: str
    additions: int
    deletions: int
    patch: str


@dataclass(frozen=True)
class DiffResult:
    """Budgeted review content: `head_sha` is the shape-validated PR head
    for the live-head fence; `files` holds kept non-lockfile content;
    totals describe the kept (model-facing) bytes/lines; `truncated` marks any
    dropped remainder — budget overflow as well as files left unfetched by the
    `MAX_FILES`/pagination caps; `lockfile_summary` is deterministic;
    `title`/`body` are the PR metadata from the same meta GET
    (additive, default empty)."""

    head_sha: str
    files: tuple[DiffFile, ...]
    total_additions: int
    total_deletions: int
    total_bytes: int
    truncated: bool
    lockfile_summary: str
    title: str = ""
    body: str = ""


def _check_repo(repo_full_name: Any) -> str:
    if (
        not isinstance(repo_full_name, str)
        or len(repo_full_name) > MAX_REPO_LENGTH
        or not _REPO_RE.match(repo_full_name)
    ):
        raise DiffError("repo_full_name", "bad_repo")
    return repo_full_name


def _check_pr_number(pr_number: Any) -> int:
    if (
        not isinstance(pr_number, int)
        or isinstance(pr_number, bool)
        or not 1 <= pr_number <= MAX_PR_NUMBER
    ):
        raise DiffError("pr_number", "bad_pr_number")
    return pr_number


def build_pr_url(repo_full_name: str, pr_number: int) -> str:
    """Construct the PR-meta endpoint from validated identifiers only."""
    repo = _check_repo(repo_full_name)
    number = _check_pr_number(pr_number)
    return f"{GITHUB_API_BASE}/repos/{repo}/pulls/{number}"


def build_pr_files_url(
    repo_full_name: str, pr_number: int, *, page: int = 1, per_page: int = FILES_PER_PAGE
) -> str:
    """Construct the PR-files endpoint from validated identifiers only."""
    repo = _check_repo(repo_full_name)
    number = _check_pr_number(pr_number)
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise DiffError("page", "bad_page")
    if not isinstance(per_page, int) or isinstance(per_page, bool) or per_page < 1:
        raise DiffError("per_page", "bad_page")
    return f"{GITHUB_API_BASE}/repos/{repo}/pulls/{number}/files?per_page={per_page}&page={page}"


def _request_headers(github_token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {github_token}",
    }


def _default_transport(url: str, headers: Mapping[str, str]) -> HttpResponse:
    """Live `urlopen` transport: every `urlopen` failure stays inside
    the `DiffError` taxonomy — nothing escapes it.

    * `HTTPError` (a `URLError` subclass carrying the status) → `http_error`
      with `status` attached, so the worker can apply the §2.3 status
      table (429/5xx retry; 401/403/404 complete).
    * `TimeoutError` / `URLError` / `OSError`-class (DNS, refused, reset,
      TLS, socket timeout — `TimeoutError` is matched first only so the
      mapping reads explicitly; it is an `OSError` subclass) and
      `http.client.HTTPException` subclasses (`IncompleteRead`,
      `BadStatusLine`, `LineTooLong` raised by `urlopen`/`read`) →
      RETRYABLE `DiffError("request", "transport_error")` with `status`
      None, so the worker raises for the queue.
    * Header-validation `ValueError` (e.g. control chars in an injected or
      corrupt token) → `transport_error`, raised outside the `except` block
      so no token-bearing cause/context is chained into tracebacks or logs.
      The `ValueError` catch is deliberately broad: the URL and header names
      are internally constructed here (no caller-supplied URL/header-name
      surface), so any `ValueError` during request construction is a
      transport-level fault, never a caller-input classification.
    """
    failed_validation = False
    try:
        request = Request(url, headers=dict(headers))  # noqa: S310 (https allow-listed base)
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 (https only)
            return HttpResponse(
                status=response.status,
                body=response.read(),
                headers=dict(response.headers.items()),
            )
    except HTTPError as exc:
        raise DiffError("request", "http_error", status=exc.code) from exc
    except (TimeoutError, URLError, OSError, http.client.HTTPException) as exc:
        raise DiffError("request", "transport_error") from exc
    except ValueError:
        # Raise outside the except block so `__context__` (which would
        # reference the token-bearing ValueError) is not attached.
        failed_validation = True
    if failed_validation:
        raise DiffError("request", "transport_error")


def _check_head_sha(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise DiffError("response", "bad_shape")
    head = payload.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise DiffError("head.sha", "bad_sha")
    return sha


def _check_meta_text(payload: dict, field_name: str) -> str:
    """PR-meta text field: null or absent → `""` (GitHub returns
    `body: null` for description-less PRs — the common case); a present
    non-string value → `bad_shape`."""
    value = payload.get(field_name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DiffError(field_name, "bad_shape")
    return value


def _check_changed_files(payload: dict) -> int | None:
    """PR-meta `changed_files` count, when GitHub supplies a usable non-negative int.

    Missing/null/malformed values are treated as unknown so pagination falls
    back to short-page/full-page stopping instead of guessing.
    """
    value = payload.get("changed_files")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _fetch_pr_meta_full(
    repo_full_name: str,
    pr_number: int,
    *,
    github_token: str,
    _transport: Transport | None = None,
) -> tuple[str, str, str, int | None]:
    url = build_pr_url(repo_full_name, pr_number)
    transport = _transport if _transport is not None else _default_transport
    response = transport(url, _request_headers(github_token))
    if response.status != 200:
        raise DiffError("pr", "http_error", status=response.status)
    try:
        payload = json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        raise DiffError("response", "bad_shape") from None
    return (
        _check_head_sha(payload),
        _check_meta_text(payload, "title"),
        _check_meta_text(payload, "body"),
        _check_changed_files(payload),
    )


def fetch_pr_meta(
    repo_full_name: str,
    pr_number: int,
    *,
    github_token: str,
    _transport: Transport | None = None,
) -> tuple[str, str, str]:
    """GET the PR-meta endpoint; return `(head_sha, title, body)`.

    Same GET, same error table as `fetch_pr_head_sha` — metadata errors are
    diff errors by construction (no new error class, no new error policy).
    Raises `DiffError` with the identical field/reason contract (`bad_sha`
    precedence over `bad_shape`: the head SHA validates first).
    """
    head_sha, title, body, _ = _fetch_pr_meta_full(
        repo_full_name, pr_number, github_token=github_token, _transport=_transport
    )
    return head_sha, title, body


def fetch_pr_head_sha(
    repo_full_name: str,
    pr_number: int,
    *,
    github_token: str,
    _transport: Transport | None = None,
) -> str:
    """GET the PR-meta endpoint and return the shape-validated `head.sha`.

    Raises `DiffError`: `bad_repo`/`bad_pr_number` before any I/O,
    `http_error` (`status` attached) on non-200, `bad_shape` on unparseable
    bodies, `bad_sha` when `head.sha` is not 40-hex, RETRYABLE
    `transport_error` on timeout/DNS/refused/reset/TLS failures.
    """
    return fetch_pr_meta(
        repo_full_name, pr_number, github_token=github_token, _transport=_transport
    )[0]


def parse_files(entries: Any) -> tuple[DiffFile, ...]:
    """Parse a `/files` JSON list into `DiffFile`s; fail closed on shape."""
    if not isinstance(entries, list):
        raise DiffError("files", "bad_shape")
    parsed: list[DiffFile] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise DiffError("files", "bad_shape")
        filename = entry.get("filename")
        if not isinstance(filename, str) or not filename:
            raise DiffError("files", "bad_shape")
        additions = entry.get("additions", 0)
        deletions = entry.get("deletions", 0)
        patch = entry.get("patch", "")
        if (
            not isinstance(additions, int)
            or isinstance(additions, bool)
            or additions < 0
            or not isinstance(deletions, int)
            or isinstance(deletions, bool)
            or deletions < 0
            or not isinstance(patch, str)
        ):
            raise DiffError("files", "bad_shape")
        parsed.append(
            DiffFile(filename=filename, additions=additions, deletions=deletions, patch=patch)
        )
    return tuple(parsed)


def _is_lockfile(filename: str) -> bool:
    return filename.rsplit("/", 1)[-1] in LOCKFILE_NAMES


def summarize_lockfiles(files: Sequence[DiffFile]) -> str:
    """Deterministic dependency-change summary: sorted by filename, no
    timestamps — identical input yields byte-identical text."""
    locked = sorted((f for f in files if _is_lockfile(f.filename)), key=lambda f: f.filename)
    if not locked:
        return EMPTY_LOCKFILE_SUMMARY
    total_add = sum(f.additions for f in locked)
    total_del = sum(f.deletions for f in locked)
    parts = [f"{f.filename}: +{f.additions}/-{f.deletions} lines" for f in locked]
    return f"lockfiles: {len(locked)} files (+{total_add}/-{total_del} lines): " + "; ".join(parts)


def apply_budget(files: Sequence[DiffFile]) -> tuple[tuple[DiffFile, ...], bool, int, int, int]:
    """Enforce the item-3 budget in sorted-filename order; returns
    (kept, truncated, kept_additions, kept_deletions, kept_bytes)."""
    kept: list[DiffFile] = []
    kept_add = kept_del = kept_bytes = 0
    truncated = False
    for candidate in sorted(files, key=lambda f: f.filename):
        patch_bytes = len(candidate.patch.encode("utf-8"))
        if (
            len(kept) >= MAX_FILES
            or kept_add + kept_del + candidate.additions + candidate.deletions > MAX_CHANGED_LINES
            or kept_bytes + patch_bytes > MAX_INPUT_BYTES
        ):
            truncated = True
            continue
        kept.append(candidate)
        kept_add += candidate.additions
        kept_del += candidate.deletions
        kept_bytes += patch_bytes
    return tuple(kept), truncated, kept_add, kept_del, kept_bytes


def fetch_diff(
    repo_full_name: str,
    pr_number: int,
    *,
    github_token: str,
    _transport: Transport | None = None,
) -> DiffResult:
    """Fetch PR meta (validated `head_sha` for the fence) + files, drop
    lockfiles into the deterministic summary, and budget the review content.

    Pagination stops at the meta `changed_files` count when available
    (exact-multiple PRs avoid an extra empty GET), then at a short page, the
    `MAX_FILES` cap, or the page safety cap. Reaching `MAX_FILES` sets
    `truncated=True` when the meta count says more remain or, if the count is
    unknown, when a one-page probe finds leftover entries. Receiving fewer
    files than `changed_files` also sets `truncated=True`, even when the
    fetched subset itself fits `apply_budget`.

    Raises `DiffError` with the same field/reason contract as
    `fetch_pr_head_sha` (plus `bad_shape` for malformed `/files` bodies and
    RETRYABLE `transport_error` for live-transport failures).
    """
    transport = _transport if _transport is not None else _default_transport
    head_sha, title, body, changed_files = _fetch_pr_meta_full(
        repo_full_name, pr_number, github_token=github_token, _transport=transport
    )
    headers = _request_headers(github_token)
    raw: list[DiffFile] = []
    page = 0
    fetch_truncated = False
    while True:
        # Exact stop from the already-fetched meta count (avoids an extra
        # empty /files GET when the PR has an exact multiple of per_page).
        if changed_files is not None and len(raw) >= changed_files:
            break
        at_file_cap = len(raw) >= MAX_FILES
        if at_file_cap and (changed_files is not None or page >= MAX_FILE_PAGES):
            # Known count still exceeds fetched, or no budget to probe.
            fetch_truncated = True
            break
        if page >= MAX_FILE_PAGES:
            fetch_truncated = True
            break
        page += 1
        url = build_pr_files_url(repo_full_name, pr_number, page=page)
        response = transport(url, headers)
        if response.status != 200:
            raise DiffError("files", "http_error", status=response.status)
        try:
            payload = json.loads(response.body)
        except (ValueError, UnicodeDecodeError):
            raise DiffError("files", "bad_shape") from None
        batch = parse_files(payload)
        if at_file_cap:
            # Unknown meta count at the exact cap: probe one page to
            # distinguish a complete diff from leftover files.
            if batch:
                fetch_truncated = True
            break
        raw.extend(batch)
        if len(raw) > MAX_FILES:
            # Over-delivery past the requested page size/fetch cap.
            fetch_truncated = True
            break
        if len(batch) != FILES_PER_PAGE:
            break
    if changed_files is not None and len(raw) < changed_files:
        fetch_truncated = True
    lockfile_summary = summarize_lockfiles(raw)
    review = [f for f in raw if not _is_lockfile(f.filename)]
    kept, truncated, kept_add, kept_del, kept_bytes = apply_budget(review)
    dropped_overflow = len(review) > len(kept)
    return DiffResult(
        head_sha=head_sha,
        files=kept,
        total_additions=kept_add,
        total_deletions=kept_del,
        total_bytes=kept_bytes,
        truncated=truncated or dropped_overflow or fetch_truncated,
        lockfile_summary=lockfile_summary,
        title=title,
        body=body,
    )


# Hunk headers are the only post-image line source the `/files`
# envelope carries: `@@ -old[,count] +new[,count] @@` (a bare count
# means 1). Zero-count new sides (pure deletions) span nothing but
# still bound the file: `+N,0` proves lines 1..N-1 exist post-image.
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def post_image_lengths(diff: DiffResult) -> dict[str, int]:
    """Derive per-file post-image lengths from the diff envelope hunks.

    Length = max(new_start + new_count − 1) over the file's hunks
    (exact for added files whose hunks cover the whole file; pure-
    deletion hunks — new_count 0 — bound the file to new_start − 1).
    Files with no computable span (no hunks, patch absent) are
    OMITTED — `clamp_to_post_image` passes absent files through
    untouched by design, so omission is safe. Never returns None.
    """
    lengths: dict[str, int] = {}
    for entry in diff.files:
        peak = 0
        for match in _HUNK_RE.finditer(entry.patch):
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            peak = max(peak, start + count - 1)
        if peak > 0:
            lengths[entry.filename] = peak
    return lengths
