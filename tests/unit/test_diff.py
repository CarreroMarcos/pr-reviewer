"""T027: diff fetch contract tests (ARCHITECTURE.md §2.3; FR-013).

Endpoints constructed from `repo_full_name` + `pr_number` (never payload
URLs), `X-GitHub-Api-Version: 2026-03-10` + explicit User-Agent, response
shape-validation (`head.sha` 40-hex) before the fence, diff budget
`MAX_FILES=500` / `MAX_CHANGED_LINES=25000` / `MAX_INPUT_BYTES=800000`,
deterministic lockfile summaries.
"""

import http.client
import inspect
import io
import json
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

from common import diff

REPO = "octo-org/hello-world"
PR_NUMBER = 42
HEAD_SHA = "aa" * 20
TOKEN = "dummy-github-token-not-a-credential"  # noqa: S105 (dummy fixture)


def meta_body(sha=HEAD_SHA):
    return json.dumps({"head": {"sha": sha}}).encode("utf-8")


def files_body(entries):
    return json.dumps(entries).encode("utf-8")


def file_entry(name, additions=10, deletions=5, patch="line\n"):
    return {"filename": name, "additions": additions, "deletions": deletions, "patch": patch}


class FakeTransport:
    """URL-routed transport double: records (url, headers), serves canned bodies."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append({"url": url, "headers": dict(headers)})
        status, body = self.routes[url]
        return diff.HttpResponse(status=status, body=body, headers={})

    def headers_for(self, url):
        return next(call["headers"] for call in self.calls if call["url"] == url)


def never_called(url, headers):  # pragma: no cover - fail-closed tripwire
    raise AssertionError(f"network touched during validation: {url}")


# --- budget + header constants -------------------------------------------------


def test_budget_constants():
    assert diff.MAX_FILES == 500
    assert diff.MAX_CHANGED_LINES == 25000
    assert diff.MAX_INPUT_BYTES == 800000


def test_api_version_pin_and_explicit_user_agent():
    assert diff.GITHUB_API_VERSION == "2026-03-10"
    assert isinstance(diff.USER_AGENT, str) and len(diff.USER_AGENT) > 0


# --- endpoint construction (identifiers only, never payload URLs) --------------


def test_pr_url_constructed_from_identifiers():
    assert diff.build_pr_url(REPO, PR_NUMBER) == (
        f"https://api.github.com/repos/{REPO}/pulls/{PR_NUMBER}"
    )


def test_pr_files_url_constructed_from_identifiers():
    url = diff.build_pr_files_url(REPO, PR_NUMBER)
    assert url.startswith(f"https://api.github.com/repos/{REPO}/pulls/{PR_NUMBER}/files")


def test_invalid_repo_rejected_before_network():
    try:
        diff.build_pr_url("https://evil.example/x", PR_NUMBER)
    except diff.DiffError as exc:
        assert exc.field == "repo_full_name"
    else:
        raise AssertionError("expected DiffError")
    # fetch entry points validate before touching the transport too
    try:
        diff.fetch_pr_head_sha(
            "https://evil.example/x", PR_NUMBER, github_token=TOKEN, _transport=never_called
        )
    except diff.DiffError as exc:
        assert exc.field == "repo_full_name"
    else:
        raise AssertionError("expected DiffError")


def test_invalid_pr_number_rejected_before_network():
    for bad in (0, -7, "42", True, None):
        try:
            diff.build_pr_url(REPO, bad)
        except diff.DiffError as exc:
            assert exc.field == "pr_number", bad
        else:
            raise AssertionError(f"expected DiffError for {bad!r}")
        try:
            diff.fetch_pr_head_sha(REPO, bad, github_token=TOKEN, _transport=never_called)
        except diff.DiffError as exc:
            assert exc.field == "pr_number", bad
        else:
            raise AssertionError(f"expected DiffError for {bad!r}")


def test_no_payload_url_parameter_on_fetch_surface():
    """Failure mode 18: response-embedded/payload URLs are never used for
    navigation, so the fetch surface must not even accept one."""
    for func in (diff.fetch_pr_head_sha, diff.fetch_diff):
        params = set(inspect.signature(func).parameters)
        assert not params & {"url", "diff_url", "comments_url", "payload_url", "href"}, func


# --- request headers -----------------------------------------------------------


def test_api_version_and_user_agent_headers_sent():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body())})
    diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    sent = transport.headers_for(url)
    assert sent["X-GitHub-Api-Version"] == "2026-03-10"
    assert sent["User-Agent"] == diff.USER_AGENT


def test_authorization_header_uses_token():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body())})
    diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert transport.headers_for(url)["Authorization"] == f"Bearer {TOKEN}"


# --- response shape validation (before the fence) ------------------------------


def test_valid_meta_returns_head_sha():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body(HEAD_SHA))})
    assert (
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
        == HEAD_SHA
    )


def test_missing_head_rejected():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, json.dumps({}).encode())})
    try:
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.field == "head.sha"
    else:
        raise AssertionError("expected DiffError")


def test_malformed_sha_rejected():
    for bad_sha in ("ABCDEF" + "ab" * 17, "zz" * 20, "aa" * 19, "aa" * 20 + "aa", 42, None):
        url = diff.build_pr_url(REPO, PR_NUMBER)
        transport = FakeTransport({url: (200, meta_body(bad_sha))})
        try:
            diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
        except diff.DiffError as exc:
            assert exc.field == "head.sha", bad_sha
        else:
            raise AssertionError(f"expected DiffError for {bad_sha!r}")


def test_non_200_raises_http_error():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (404, b"{}")})
    try:
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.reason == "http_error"
        assert exc.status == 404
    else:
        raise AssertionError("expected DiffError")


def test_non_json_body_rejected():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, b"<html>not json")})
    try:
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


# --- diff budget (deterministic, pre-model) ------------------------------------


def budget_routes(entries):
    return {
        diff.build_pr_url(REPO, PR_NUMBER): (200, meta_body()),
        diff.build_pr_files_url(REPO, PR_NUMBER): (200, files_body(entries)),
    }


def test_file_count_cap():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(diff.MAX_FILES + 1)]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert result.truncated is True
    assert len(result.files) == diff.MAX_FILES


def test_changed_lines_cap():
    per_file = 1000
    entries = [file_entry(f"src/file{i}.py", additions=per_file, deletions=0) for i in range(30)]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert result.truncated is True
    assert result.total_additions + result.total_deletions <= diff.MAX_CHANGED_LINES


def test_input_bytes_cap():
    big_patch = "x" * 100_000
    entries = [file_entry(f"src/file{i}.py", patch=big_patch) for i in range(10)]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert result.truncated is True
    assert result.total_bytes <= diff.MAX_INPUT_BYTES


def test_within_budget_not_truncated():
    entries = [file_entry("src/main.py")]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert result.truncated is False
    assert len(result.files) == 1


# --- lockfile summaries (deterministic) ----------------------------------------


def test_lockfile_set_covers_common_lockfiles():
    for name in ("package-lock.json", "poetry.lock", "uv.lock", "requirements.txt"):
        assert name in diff.LOCKFILE_NAMES, name


def test_lockfile_summary_deterministic():
    entries = [
        file_entry("uv.lock", additions=120, deletions=45),
        file_entry("src/main.py"),
        file_entry("package-lock.json", additions=13, deletions=2),
    ]
    first = diff.summarize_lockfiles(diff.parse_files(entries))
    second = diff.summarize_lockfiles(diff.parse_files(list(reversed(entries))))
    assert first == second
    assert "uv.lock" in first and "package-lock.json" in first
    assert "src/main.py" not in first


def test_lockfile_summary_byte_identical_across_calls():
    entries = [file_entry("poetry.lock", additions=7, deletions=1)]
    parsed = diff.parse_files(entries)
    assert diff.summarize_lockfiles(parsed) == diff.summarize_lockfiles(parsed)


def test_lockfile_summary_empty_when_no_lockfiles():
    assert diff.summarize_lockfiles(diff.parse_files([file_entry("src/main.py")])) == (
        "lockfiles: no changes"
    )


def test_fetch_diff_excludes_lockfiles_but_summarizes():
    entries = [file_entry("src/main.py"), file_entry("uv.lock", additions=120, deletions=45)]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert [f.filename for f in result.files] == ["src/main.py"]
    assert "uv.lock" in result.lockfile_summary


# --- fetch_diff end-to-end (head_sha contract for the fence) -------------------


def test_fetch_diff_returns_validated_head_sha():
    entries = [file_entry("src/main.py")]
    result = diff.fetch_diff(
        REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(budget_routes(entries))
    )
    assert result.head_sha == HEAD_SHA
    assert len(result.head_sha) == 40
    int(result.head_sha, 16)  # lowercase hex parses


# --- identifier/page validation (before any I/O) --------------------------------


def test_files_url_rejects_bad_page_before_network():
    for bad in (0, -1, "1", True, None):
        try:
            diff.build_pr_files_url(REPO, PR_NUMBER, page=bad)
        except diff.DiffError as exc:
            assert exc.reason == "bad_page", bad
        else:
            raise AssertionError(f"expected DiffError for page={bad!r}")


def test_files_url_rejects_bad_per_page_before_network():
    for bad in (0, -5, "100", False, None):
        try:
            diff.build_pr_files_url(REPO, PR_NUMBER, per_page=bad)
        except diff.DiffError as exc:
            assert exc.reason == "bad_page", bad
        else:
            raise AssertionError(f"expected DiffError for per_page={bad!r}")


# --- /files shape validation (fail closed) --------------------------------------


def test_files_non_list_body_rejected():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    files_url = diff.build_pr_files_url(REPO, PR_NUMBER)
    transport = FakeTransport(
        {
            url: (200, meta_body()),
            files_url: (200, json.dumps({"files": []}).encode("utf-8")),
        }
    )
    try:
        diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.field == "files"
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


def test_files_non_dict_entry_rejected():
    try:
        diff.parse_files(["not-a-dict"])
    except diff.DiffError as exc:
        assert exc.field == "files"
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


def test_files_blank_filename_rejected():
    for bad_entry in (
        file_entry(""),
        {"additions": 1, "deletions": 0, "patch": "x"},
        file_entry("ok.py", additions=True),
        file_entry("ok.py", deletions=-1),
        file_entry("ok.py", patch=None),
    ):
        try:
            diff.parse_files([bad_entry])
        except diff.DiffError as exc:
            assert exc.field == "files", bad_entry
            assert exc.reason == "bad_shape", bad_entry
        else:
            raise AssertionError(f"expected DiffError for {bad_entry!r}")


def test_meta_non_dict_body_rejected():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, json.dumps(["not", "a", "dict"]).encode())})
    try:
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.field == "response"
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


def test_files_http_error_carries_status():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    files_url = diff.build_pr_files_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body()), files_url: (500, b"boom")})
    try:
        diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.field == "files"
        assert exc.reason == "http_error"
        assert exc.status == 500
    else:
        raise AssertionError("expected DiffError")


def test_files_non_json_body_rejected():
    url = diff.build_pr_url(REPO, PR_NUMBER)
    files_url = diff.build_pr_files_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body()), files_url: (200, b"<html>nope")})
    try:
        diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.field == "files"
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


# --- pagination (constructed URLs only; failure mode 18) ------------------------
# Pages accumulate in constructed-`?per_page=&page=` order and assemble
# deterministically (sorted-filename budget + sorted lockfile summary), so the
# same pages always yield byte-identical review content. `Link` headers are
# never followed: response-embedded URLs are not navigation.


def multi_page_routes(page_one, page_two):
    return {
        diff.build_pr_url(REPO, PR_NUMBER): (200, meta_body()),
        diff.build_pr_files_url(REPO, PR_NUMBER, page=1): (200, files_body(page_one)),
        diff.build_pr_files_url(REPO, PR_NUMBER, page=2): (200, files_body(page_two)),
    }


def test_multi_page_accumulation_is_deterministic():
    page_one = [file_entry(f"src/file{i:03d}.py") for i in range(diff.FILES_PER_PAGE)]
    page_two = [file_entry("src/top.py"), file_entry("uv.lock", additions=9, deletions=1)]
    routes = multi_page_routes(page_one, page_two)
    first = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(routes))
    second = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(routes))
    assert len(first.files) == diff.FILES_PER_PAGE + 1
    assert [f.filename for f in first.files] == sorted(f.filename for f in first.files)
    assert "uv.lock" in first.lockfile_summary
    assert "src/top.py" in {f.filename for f in first.files}
    assert first == second


def test_cross_page_truncation_is_deterministic():
    # The pre-model budget applies across accumulated pages in
    # sorted-filename order — page one alone fits, pages one+two overflow
    # MAX_CHANGED_LINES, and both runs agree byte-for-byte.
    page_one = [file_entry(f"src/a{i:03d}.py", additions=200) for i in range(diff.FILES_PER_PAGE)]
    page_two = [file_entry(f"src/b{i:03d}.py", additions=200) for i in range(diff.FILES_PER_PAGE)]
    routes = multi_page_routes(page_one, page_two)
    routes[diff.build_pr_files_url(REPO, PR_NUMBER, page=3)] = (200, files_body([]))
    first = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(routes))
    second = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(routes))
    assert first.truncated is True
    assert first == second
    assert [f.filename for f in first.files] == sorted(f.filename for f in first.files)
    assert first.total_additions + first.total_deletions <= diff.MAX_CHANGED_LINES


def test_pagination_uses_constructed_urls_only_never_link_headers():
    evil_link = '<https://evil.example/c2>; rel="next", <https://evil.example/c3>; rel="last"'
    page_one = [file_entry(f"src/file{i:03d}.py") for i in range(diff.FILES_PER_PAGE)]
    page_two = [file_entry("src/tail.py")]
    routes = multi_page_routes(page_one, page_two)

    class LinkTransport(FakeTransport):
        def __call__(self, url, headers):
            response = super().__call__(url, headers)
            return diff.HttpResponse(
                status=response.status, body=response.body, headers={"Link": evil_link}
            )

    transport = LinkTransport(routes)
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert "src/tail.py" in {f.filename for f in result.files}
    for call in transport.calls:
        assert "evil.example" not in call["url"]
        assert call["url"].startswith("https://api.github.com/")


def test_short_first_page_stops_pagination():
    entries = [file_entry("src/only.py")]
    transport = FakeTransport(budget_routes(entries))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is False
    assert [f.filename for f in result.files] == ["src/only.py"]
    files_calls = [c for c in transport.calls if "/files" in c["url"]]
    assert len(files_calls) == 1


class PagedFilesTransport:
    """Enforces GitHub's `per_page`/`page` contract over a full file list."""

    def __init__(self, entries, meta_payload):
        self.entries = entries
        self.meta_url = diff.build_pr_url(REPO, PR_NUMBER)
        self.meta_payload = meta_payload
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append({"url": url, "headers": dict(headers)})
        if url == self.meta_url:
            return diff.HttpResponse(status=200, body=self.meta_payload, headers={})
        query = parse_qs(urlparse(url).query)
        per_page = int(query["per_page"][0])
        page = int(query["page"][0])
        start = (page - 1) * per_page
        chunk = self.entries[start : start + per_page]
        return diff.HttpResponse(status=200, body=files_body(chunk), headers={})

    def files_calls(self):
        return [c for c in self.calls if "/files" in c["url"]]


def meta_body_with_changed_files(count):
    payload = {"head": {"sha": HEAD_SHA}}
    if count is not None:
        payload["changed_files"] = count
    return json.dumps(payload).encode("utf-8")


def test_file_count_cap_across_real_pages_sets_truncated():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(diff.MAX_FILES + 1)]
    transport = PagedFilesTransport(entries, meta_body())
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is True
    assert len(result.files) == diff.MAX_FILES
    calls = transport.files_calls()
    # Five full pages fill the cap; one probe page detects the leftover file.
    assert len(calls) == diff.MAX_FILES // diff.FILES_PER_PAGE + 1
    assert "page=6" in calls[-1]["url"]
    assert len(result.files) == len({f.filename for f in result.files})


def test_exact_max_files_with_unknown_count_is_not_truncated():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(diff.MAX_FILES)]
    transport = PagedFilesTransport(entries, meta_body())
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is False
    assert len(result.files) == diff.MAX_FILES
    calls = transport.files_calls()
    assert len(calls) == diff.MAX_FILES // diff.FILES_PER_PAGE + 1
    assert "page=6" in calls[-1]["url"]


def test_page_safety_cap_sets_truncated():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(300)]
    transport = PagedFilesTransport(entries, meta_body())
    original_pages, original_files = diff.MAX_FILE_PAGES, diff.MAX_FILES
    diff.MAX_FILE_PAGES, diff.MAX_FILES = 2, 1000
    try:
        result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    finally:
        diff.MAX_FILE_PAGES, diff.MAX_FILES = original_pages, original_files
    calls = transport.files_calls()
    assert len(calls) == 2
    assert len(result.files) == 2 * diff.FILES_PER_PAGE
    assert result.truncated is True


def test_exact_page_multiple_stops_without_extra_files_get():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(200)]
    transport = PagedFilesTransport(entries, meta_body_with_changed_files(200))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is False
    assert len(result.files) == 200
    calls = transport.files_calls()
    assert len(calls) == 2
    assert "page=3" not in " ".join(c["url"] for c in calls)


def test_unknown_changed_files_still_uses_short_page_stop():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(200)]
    transport = PagedFilesTransport(entries, meta_body_with_changed_files(None))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is False
    assert len(result.files) == 200
    assert len(transport.files_calls()) == 3  # pages 1, 2 full, page 3 empty


def test_changed_files_larger_than_returned_page_is_truncated():
    entries = [file_entry(f"src/file{i:04d}.py") for i in range(50)]
    transport = PagedFilesTransport(entries, meta_body_with_changed_files(60))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.truncated is True
    assert len(result.files) == 50


def test_changed_files_validation_guards():
    for bad in (True, False, -1, "50", 1.5, [], {}, None):
        assert diff._check_changed_files({"changed_files": bad}) is None, bad
    assert diff._check_changed_files({}) is None
    assert diff._check_changed_files({"changed_files": 0}) == 0
    assert diff._check_changed_files({"changed_files": 42}) == 42


def test_malformed_changed_files_falls_back_to_page_content():
    entries = [file_entry("src/main.py")]
    for bad in (True, -1, "50", None):
        meta = json.dumps({"head": {"sha": HEAD_SHA}, "changed_files": bad}).encode("utf-8")
        transport = PagedFilesTransport(entries, meta)
        result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
        assert result.truncated is False, bad
        assert [f.filename for f in result.files] == ["src/main.py"], bad
        assert len(transport.files_calls()) == 1, bad


def test_zero_changed_files_skips_files_get():
    transport = PagedFilesTransport([], meta_body_with_changed_files(0))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.files == ()
    assert result.truncated is False
    assert transport.files_calls() == []


def test_empty_first_page_yields_empty_review_content():
    transport = FakeTransport(budget_routes([]))
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    assert result.files == ()
    assert result.truncated is False
    assert result.lockfile_summary == diff.EMPTY_LOCKFILE_SUMMARY


# --- _default_transport keeps every urlopen failure inside DiffError ----------
# Timeout / URLError / OSError-class → RETRYABLE transport_error (status
# None) so the worker raises for the queue; HTTPError → http_error with the
# status attached so the worker applies the item-8 status table. The live
# `urlopen` is swapped per-test (never network); style matches this file
# (try/except pins, no pytest import).


def run_default_transport(urlopen_double):
    original = diff.urlopen
    diff.urlopen = urlopen_double
    try:
        diff._default_transport("https://api.github.com/repos/o/r/pulls/1", {})
    except diff.DiffError as exc:
        return exc
    else:
        raise AssertionError("expected DiffError")
    finally:
        diff.urlopen = original


def test_default_transport_wraps_timeout_as_retryable():
    def boom(request, timeout=None):
        raise TimeoutError("timed out")

    exc = run_default_transport(boom)
    assert exc.reason == "transport_error"
    assert exc.status is None
    assert isinstance(exc, ValueError)


def test_default_transport_wraps_url_error_as_retryable():
    def boom(request, timeout=None):
        raise URLError("dns failure")

    exc = run_default_transport(boom)
    assert exc.reason == "transport_error"
    assert exc.status is None


def test_default_transport_wraps_os_error_as_retryable():
    def boom(request, timeout=None):
        raise ConnectionRefusedError("refused")

    exc = run_default_transport(boom)
    assert exc.reason == "transport_error"
    assert exc.status is None


def test_default_transport_wraps_incomplete_read_as_retryable():
    class IncompleteReadResponse:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"partial")

    def returning_response(request, timeout=None):
        return IncompleteReadResponse()

    exc = run_default_transport(returning_response)
    assert exc.reason == "transport_error"
    assert exc.status is None
    assert isinstance(exc.__cause__, http.client.IncompleteRead)


def test_default_transport_wraps_bad_status_line_as_retryable():
    def boom(request, timeout=None):
        raise http.client.BadStatusLine("garbage")

    exc = run_default_transport(boom)
    assert exc.reason == "transport_error"
    assert exc.status is None


def test_default_transport_maps_http_error_to_status_taxonomy():
    def boom(request, timeout=None):
        raise HTTPError(
            "https://api.github.com/repos/o/r/pulls/1",
            503,
            "unavailable",
            {},
            io.BytesIO(b"boom"),
        )

    exc = run_default_transport(boom)
    assert exc.reason == "http_error"
    assert exc.status == 503


def test_default_transport_maps_http_404_to_status_taxonomy():
    def boom(request, timeout=None):
        raise HTTPError(
            "https://api.github.com/repos/o/r/pulls/1",
            404,
            "not found",
            {},
            io.BytesIO(b"{}"),
        )

    exc = run_default_transport(boom)
    assert exc.reason == "http_error"
    assert exc.status == 404


def test_default_transport_wraps_header_value_error_without_token_leak():
    """A CR/LF-bearing token trips http.client header validation's raw
    ValueError, whose message embeds `Bearer <token>`. The transport maps
    it to a typed DiffError with cause/context suppressed so the token is
    absent from message, repr, and rendered traceback."""
    token = "ghp_clean\nX"  # noqa: S105 (dummy fixture, not a credential)
    try:
        diff._default_transport(
            "https://api.github.com/repos/o/r/pulls/1",
            {"Authorization": f"Bearer {token}"},
        )
    except diff.DiffError as exc:
        assert exc.field == "request"
        assert exc.reason == "transport_error"
        assert exc.status is None
        assert exc.__cause__ is None
        assert exc.__context__ is None
        rendered = "".join(traceback.format_exception(exc))
        for text in (str(exc), repr(exc), rendered):
            assert "ghp_clean" not in text
            assert token not in text
    else:
        raise AssertionError("expected DiffError")


def test_default_transport_wraps_non_ascii_header_value_error_without_token_leak():
    token = "ghp_clean\u200bX"  # noqa: S105 (dummy fixture, not a credential)
    try:
        diff._default_transport(
            "https://api.github.com/repos/o/r/pulls/1",
            {"Authorization": f"Bearer {token}"},
        )
    except diff.DiffError as exc:
        assert (exc.field, exc.reason, exc.status) == ("request", "transport_error", None)
        assert exc.__cause__ is None
        assert exc.__context__ is None
        assert token not in str(exc)
        assert "ghp_clean" not in "".join(traceback.format_exception(exc))
    else:
        raise AssertionError("expected DiffError")


# --- PR metadata (title/body from the same meta GET) ----------------------------


def meta_body_with(sha=HEAD_SHA, **fields):
    payload = {"head": {"sha": sha}}
    payload.update(fields)
    return json.dumps(payload).encode("utf-8")


def fetch_meta(body):
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, body)})
    return diff.fetch_pr_meta(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)


def test_fetch_pr_meta_returns_strings():
    assert fetch_meta(meta_body_with(title="Fix login", body="Details here")) == (
        HEAD_SHA,
        "Fix login",
        "Details here",
    )


def test_fetch_pr_meta_null_or_absent_yields_empty():
    assert fetch_meta(meta_body_with()) == (HEAD_SHA, "", "")
    assert fetch_meta(meta_body_with(title=None, body=None)) == (HEAD_SHA, "", "")


def test_fetch_pr_meta_non_string_rejected_bad_shape():
    for kwargs in ({"title": 42}, {"body": ["x"]}, {"title": {"t": 1}}):
        try:
            fetch_meta(meta_body_with(**kwargs))
        except diff.DiffError as exc:
            assert exc.reason == "bad_shape", kwargs
        else:
            raise AssertionError(f"expected DiffError for {kwargs!r}")


def test_fetch_pr_meta_error_table_parity():
    """Same GET, same table: bad SHA still wins, non-200 and garbage keep
    their existing field/reason codes."""
    try:
        fetch_meta(meta_body_with(sha="zz" * 20, title="t", body="b"))
    except diff.DiffError as exc:
        assert (exc.field, exc.reason) == ("head.sha", "bad_sha")
    else:
        raise AssertionError("expected DiffError")
    url = diff.build_pr_url(REPO, PR_NUMBER)
    for status in (401, 403, 404, 429, 500):
        transport = FakeTransport({url: (status, b"{}")})
        try:
            diff.fetch_pr_meta(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
        except diff.DiffError as exc:
            assert (exc.reason, exc.status) == ("http_error", status)
        else:
            raise AssertionError(f"expected DiffError for {status}")
    transport = FakeTransport({url: (200, b"not json")})
    try:
        diff.fetch_pr_meta(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
    except diff.DiffError as exc:
        assert exc.reason == "bad_shape"
    else:
        raise AssertionError("expected DiffError")


def test_fetch_pr_head_sha_delegates_unchanged():
    """Fence path serves the same SHA off the same bytes (title/body ride
    along unread)."""
    url = diff.build_pr_url(REPO, PR_NUMBER)
    transport = FakeTransport({url: (200, meta_body_with(title="t", body="b"))})
    assert (
        diff.fetch_pr_head_sha(REPO, PR_NUMBER, github_token=TOKEN, _transport=transport)
        == HEAD_SHA
    )


def test_fetch_diff_threads_title_body():
    meta_url = diff.build_pr_url(REPO, PR_NUMBER)
    files_url = diff.build_pr_files_url(REPO, PR_NUMBER, page=1)
    routes = {
        meta_url: (200, meta_body_with(title="Fix login", body=None)),
        files_url: (200, files_body([file_entry("a.py")])),
    }
    result = diff.fetch_diff(REPO, PR_NUMBER, github_token=TOKEN, _transport=FakeTransport(routes))
    assert result.head_sha == HEAD_SHA
    assert result.title == "Fix login"
    assert result.body == ""
