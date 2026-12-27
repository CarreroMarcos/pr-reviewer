"""Worker GitHub transport and length-failure notice regressions.

Pins three correctness fixes at the worker boundary:

* A non-2xx GitHub error whose body cannot be read (truncated reply →
  `http.client.IncompleteRead`) keeps its status/headers as a typed
  transport result so the worker's retry/`Retry-After` classification
  still runs — never a raw exception escaping the record boundary.
* Header-injection rejection (`ValueError` from `http.client` header
  validation embedding the bearer token) is prevented before transport:
  the `Authorization` header is validated as printable ASCII and invalid
  material maps to a typed non-retryable `http_401` credential fault with
  no token in the message or chained cause/context. Any other `ValueError`
  from `Request`/`urlopen` maps to retryable `transport_error`.
* `LlmError("length")` (provider output truncated at max_tokens) maps to
  the `LLM_UNUSABLE` notice row, so transient failure notices publish on
  the first delivery and replace in place at the final attempt.
"""

import http.client
import io
import json
import traceback
from urllib.error import HTTPError

import pytest
from dynamodb_stub import InMemoryTable

import worker_handler
from common.config import ConfigProvider
from common.diff import HttpResponse
from common.failure_notice import (
    NoticePhase,
    NoticeTrigger,
    notice_phase,
    should_publish_notice,
)
from common.llm import LlmError
from worker_handler import (
    GitHubError,
    _default_github_transport,
    _error_class,
    _notice_trigger,
    handler,
    is_retryable,
)

REPO = "octo-org/hello-world"
PR_NUMBER = 42
SHA_B = "bb" * 20
BASE_SHA = "00" * 20
GUID_1 = "11111111-1111-4111-8111-111111111111"
NOW = 1_750_000_000
POST_ID = 987654
NOTICE_ID = 888
ENDPOINT = "https://llm.example.test/v1/chat/completions"
QUEUE_URL = "https://sqs.us-west-2.amazonaws.test/123456789012/pr-reviewer-work"

SSM_VALUES = {
    "/pr-reviewer/github-token": "github-token-value",  # noqa: S105 (fake fixture)
    "/pr-reviewer/webhook-secret": "webhook-secret-value",  # noqa: S105 (fake fixture)
    "/pr-reviewer/glm-api-key": "glm-key-value",  # noqa: S105 (fake fixture)
    "/pr-reviewer/glm-model": "glm-5.3-flash",
    "/pr-reviewer/glm-endpoint": ENDPOINT,
}

REVIEW_BODY = (
    "## Summary\nAdds input validation.\n\n"
    "## Findings\n- [HIGH] `src/main.py:12` — Missing bound. Fix: add a check.\n\n"
    "## Risk Notes\nNone.\n"
)


def _envelope():
    return {
        "envelope_version": "v1",
        "event_type": "pull_request",
        "action": "opened",
        "repo_full_name": REPO,
        "pr_number": PR_NUMBER,
        "head_sha": SHA_B,
        "base_sha": BASE_SHA,
        "sender": "octo-user",
        "delivery_guid": GUID_1,
    }


def _sqs_event(payload, *, receive_count="1", receipt="rh-1"):
    return {
        "Records": [
            {
                "body": json.dumps(payload),
                "messageId": "m1",
                "receiptHandle": receipt,
                "attributes": {"ApproximateReceiveCount": receive_count},
            }
        ]
    }


def _completion(content=REVIEW_BODY, finish_reason=None):
    choice = {"message": {"role": "assistant", "content": content}}
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return json.dumps(
        {
            "choices": [choice],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    ).encode()


class _TruncatedBody:
    """Error-body fp whose read fails mid-stream."""

    def read(self):
        raise http.client.IncompleteRead(partial=b'{"id":', expected=20)

    def close(self):
        pass


class _BrokenHeadersHTTPError(HTTPError):
    """HTTPError whose response headers cannot be read either."""

    def __init__(self, *args, error, **kwargs):
        self._error = error
        super().__init__(*args, **kwargs)

    @property
    def headers(self):
        raise self._error

    @headers.setter
    def headers(self, value):
        self._headers = value


class _FailingBody:
    """Error-body fp whose read raises the configured exception."""

    def __init__(self, error):
        self._error = error

    def read(self):
        raise self._error

    def close(self):
        pass


class _FakeSSM:
    def __init__(self, values):
        self.values = dict(values)

    def get_parameters(self, Names, WithDecryption=False):  # noqa: N803 (boto3 shape)
        params = [
            {"Name": name, "Value": self.values[name]} for name in Names if name in self.values
        ]
        invalid = [name for name in Names if name not in self.values]
        return {"Parameters": params, "InvalidParameters": invalid}


class _FakeDiffTransport:
    def __init__(self, meta):
        self._meta = list(meta)

    def __call__(self, url, headers):
        if "/files" in url:
            return HttpResponse(
                status=200,
                body=json.dumps(
                    [
                        {
                            "filename": "src/main.py",
                            "additions": 5,
                            "deletions": 2,
                            "patch": "@@ -1,2 +1,2 @@\n-old\n+new\n",
                        }
                    ]
                ).encode(),
                headers={},
            )
        entry = self._meta.pop(0) if len(self._meta) > 1 else self._meta[0]
        status, sha = entry
        if status != 200:
            return HttpResponse(status=status, body=b"{}", headers={})
        return HttpResponse(
            status=200, body=json.dumps({"head": {"sha": sha}}).encode(), headers={}
        )


class _FakeLLMSocket:
    def settimeout(self, seconds):
        pass


class _FakeLLMResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body


class _FakeLLMConnection:
    def __init__(self, script):
        self._script = script
        self.sock = _FakeLLMSocket()

    def connect(self):
        pass

    def request(self, method, path, body=None, headers=None):
        pass

    def getresponse(self):
        if not self._script:
            return _FakeLLMResponse(200, _completion())
        action = self._script.pop(0)
        if action[0] == "raise":
            raise action[1]
        return _FakeLLMResponse(action[1], action[2])

    def close(self):
        pass


class _FakeGitHub:
    def __init__(self):
        self.calls = []
        self.comments = {}
        self._next_id = POST_ID

    def __call__(self, method, url, headers, body):
        call = {"method": method, "url": url}
        try:
            call["body"] = json.loads(body) if body else None
        except ValueError:
            call["body"] = None
        self.calls.append(call)
        if method == "GET":
            listing = [{"id": cid, "body": text} for cid, text in self.comments.items()]
            return 200, json.dumps(listing).encode()
        if method == "POST":
            comment_id = self._next_id
            self._next_id += 1
            self.comments[comment_id] = call["body"]["body"]
            return 201, json.dumps({"id": comment_id}).encode()
        if method == "PATCH":
            comment_id = int(url.rsplit("/", 1)[-1])
            self.comments[comment_id] = call["body"]["body"]
            return 200, json.dumps({"id": comment_id}).encode()
        if method == "DELETE":
            comment_id = int(url.rsplit("/", 1)[-1])
            self.comments.pop(comment_id, None)
            return 204, b""
        return 200, json.dumps({"id": int(url.rsplit("/", 1)[-1])}).encode()


class _FakeSQS:
    def __init__(self):
        self.visibility_calls = []

    def change_message_visibility(self, **kwargs):
        self.visibility_calls.append(kwargs)


class _UrlopenResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Harness:
    def __init__(self, *, meta=None, llm_script=None, ssm_values=None):
        self.table = InMemoryTable()
        self.ssm = _FakeSSM(dict(SSM_VALUES) if ssm_values is None else ssm_values)
        self.provider = ConfigProvider(
            self.ssm.get_parameters, allowed_endpoint_hosts=("llm.example.test",)
        )
        self.diff = _FakeDiffTransport(meta or [(200, SHA_B)])
        self.llm_script = list(llm_script) if llm_script else []
        self.github = _FakeGitHub()
        self.sqs = _FakeSQS()
        self.sink = []

    def _factory(self, host, port, *, timeout):
        return _FakeLLMConnection(self.llm_script)

    def run(self, payload, *, use_production_github=False, receive_count="1"):
        kwargs = {
            "_table": self.table,
            "_config_provider": self.provider,
            "_now": lambda: NOW,
            "_diff_transport": self.diff,
            "_llm_factory": self._factory,
            "_sink": self.sink.append,
            "_system_prompt": "SYSTEM-PROMPT",
            "_sqs": self.sqs,
        }
        if not use_production_github:
            kwargs["_github_transport"] = self.github
        return handler(_sqs_event(payload, receive_count=receive_count), None, **kwargs)

    def log_lines(self):
        return [json.loads(line) for line in self.sink]


# --- HTTPError non-2xx body read faults ---


def test_httperror_truncated_body_keeps_status_and_headers(monkeypatch):
    """Truncated non-2xx body → `(status, b"", headers)` so 502/5xx and
    `Retry-After` classification still run instead of IncompleteRead escaping."""

    def open_truncated(request, timeout=None):
        raise HTTPError(
            request.full_url,
            502,
            "Bad Gateway",
            {"Retry-After": "7"},
            _TruncatedBody(),
        )

    monkeypatch.setattr(worker_handler, "urlopen", open_truncated)
    status, body, headers = _default_github_transport(
        "POST",
        "https://api.github.com/repos/o/r/issues/1/comments",
        {"Authorization": "Bearer tok"},
        b"{}",
    )
    assert status == 502
    assert body == b""
    assert headers == {"Retry-After": "7"}


def test_httperror_readable_body_is_unchanged(monkeypatch):
    """Normal non-2xx behavior is untouched when the body reads fine."""

    def open_404(request, timeout=None):
        raise HTTPError(
            request.full_url,
            404,
            "Not Found",
            {"X-Test": "1"},
            io.BytesIO(b'{"message":"Not Found"}'),
        )

    monkeypatch.setattr(worker_handler, "urlopen", open_404)
    status, body, headers = _default_github_transport(
        "PATCH", "https://api.github.com/repos/o/r/issues/comments/1", {}, b"{}"
    )
    assert status == 404
    assert body == b'{"message":"Not Found"}'
    assert headers == {"X-Test": "1"}


def test_httperror_unreadable_headers_raises_typed_transport_error(monkeypatch):
    """If even the error headers cannot be read, raise a retryable typed
    transport fault rather than leaking the raw exception."""

    def open_broken(request, timeout=None):
        raise _BrokenHeadersHTTPError(
            request.full_url,
            502,
            "Bad Gateway",
            {"Retry-After": "7"},
            _TruncatedBody(),
            error=http.client.HTTPException("headers unreadable"),
        )

    monkeypatch.setattr(worker_handler, "urlopen", open_broken)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST", "https://api.github.com/repos/o/r/issues/1/comments", {}, b"{}"
        )
    exc = exc_info.value
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    assert _notice_trigger(exc) is NoticeTrigger.TRANSIENT


def test_httperror_none_headers_keeps_status_classification(monkeypatch):
    """Absent response headers (`headers is None`) fall back to `{}` while
    preserving the status — a 401 stays non-retryable `http_401`."""

    def open_401(request, timeout=None):
        raise HTTPError(request.full_url, 401, "Unauthorized", None, io.BytesIO(b""))

    monkeypatch.setattr(worker_handler, "urlopen", open_401)
    result = _default_github_transport(
        "POST",
        "https://api.github.com/repos/o/r/issues/1/comments",
        {"Authorization": "Bearer tok"},
        b"{}",
    )
    assert result == (401, b"", {})
    with pytest.raises(GitHubError) as exc_info:
        worker_handler._github_write(
            lambda *args: result,
            "POST",
            "https://api.github.com/repos/o/r/issues/1/comments",
            "tok",
            "body",
        )
    assert exc_info.value.status == 401
    assert exc_info.value.error_class == "http_401"
    assert is_retryable(exc_info.value) is False


@pytest.mark.parametrize(
    "error",
    [OSError("socket"), TypeError("bad headers"), ValueError("bad header parse")],
)
def test_httperror_unreadable_headers_arm_covers_each_exception(monkeypatch, error):
    """Each exception class in the headers tuple maps to typed retryable
    `transport_error`."""

    def open_broken(request, timeout=None):
        raise _BrokenHeadersHTTPError(
            request.full_url, 502, "Bad Gateway", {}, _TruncatedBody(), error=error
        )

    monkeypatch.setattr(worker_handler, "urlopen", open_broken)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST", "https://api.github.com/repos/o/r/issues/1/comments", {}, b"{}"
        )
    assert exc_info.value.status is None
    assert exc_info.value.error_class == "transport_error"
    assert is_retryable(exc_info.value) is True


@pytest.mark.parametrize(
    "error",
    [
        OSError("socket"),
        TypeError("bad fp"),
        ValueError("bad chunk size"),
        http.client.BadStatusLine("garbled"),
    ],
)
def test_httperror_unreadable_body_arm_covers_each_exception(monkeypatch, error):
    """Each exception class in the body-read tuple keeps the status and
    returns an empty body."""

    def open_truncated(request, timeout=None):
        raise HTTPError(
            request.full_url, 502, "Bad Gateway", {"Retry-After": "7"}, _FailingBody(error)
        )

    monkeypatch.setattr(worker_handler, "urlopen", open_truncated)
    status, body, headers = _default_github_transport(
        "POST", "https://api.github.com/repos/o/r/issues/1/comments", {}, b"{}"
    )
    assert status == 502
    assert body == b""
    assert headers == {"Retry-After": "7"}


class _FaultySuccessResponse:
    """Fake 2xx urlopen response whose read or headers access can fail."""

    status = 200

    def __init__(self, *, read_error=None, headers_error=None):
        self._read_error = read_error
        self._headers_error = headers_error
        self._headers = {}

    @property
    def headers(self):
        if self._headers_error is not None:
            raise self._headers_error
        return self._headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        if self._read_error is not None:
            raise self._read_error
        return b"{}"


@pytest.mark.parametrize(
    "error",
    [
        ValueError("bad chunk size"),
        OSError("connection reset mid-body"),
        http.client.IncompleteRead(partial=b"x", expected=10),
        TypeError("bad read target"),
    ],
)
def test_response_read_fault_is_retryable_transport_error(monkeypatch, error):
    """Any success-path body-read fault (malformed chunk size ValueError,
    mid-body OSError/IncompleteRead, TypeError) is a transient
    `transport_error`, never a misclassified credential fault."""
    response = _FaultySuccessResponse(read_error=error)
    monkeypatch.setattr(worker_handler, "urlopen", lambda request, timeout=None: response)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "GET", "https://api.github.com/repos/o/r/issues/42/comments", {}, None
        )
    exc = exc_info.value
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    assert _notice_trigger(exc) is NoticeTrigger.TRANSIENT


@pytest.mark.parametrize(
    "error",
    [
        TypeError("bad headers"),
        ValueError("bad header parse"),
        OSError("header read failure"),
    ],
)
def test_response_headers_fault_is_retryable_transport_error(monkeypatch, error):
    """A success-path response header-conversion fault is retryable
    `transport_error`, never a credential fault."""
    response = _FaultySuccessResponse(headers_error=error)
    monkeypatch.setattr(worker_handler, "urlopen", lambda request, timeout=None: response)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "GET", "https://api.github.com/repos/o/r/issues/42/comments", {}, None
        )
    exc = exc_info.value
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    assert _notice_trigger(exc) is NoticeTrigger.TRANSIENT


def test_truncated_httperror_worker_boundary_is_retry_queued(monkeypatch):
    """End-to-end: the production transport's truncated 502 reply reaches
    the worker boundary as a typed retryable GitHubError → `retry_queued`,
    RETRYING notice landed, `Retry-After` visibility extended — no raw
    IncompleteRead escapes."""
    monkeypatch.setenv("WORK_QUEUE_URL", QUEUE_URL)
    posts = []

    def open_github(request, timeout=None):
        if request.get_method() == "POST":
            posts.append(request)
            if len(posts) == 1:
                raise HTTPError(
                    request.full_url,
                    502,
                    "Bad Gateway",
                    {"Retry-After": "30"},
                    _TruncatedBody(),
                )
            return _UrlopenResponse(201, json.dumps({"id": NOTICE_ID}).encode())
        return _UrlopenResponse(200, b"[]")

    monkeypatch.setattr(worker_handler, "urlopen", open_github)
    h = _Harness(meta=[(200, SHA_B)])
    with pytest.raises(GitHubError) as exc_info:
        h.run(_envelope(), use_production_github=True, receive_count="1")
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status == 502
    assert exc.error_class == "http_502"
    assert exc.retry_after == 30
    assert is_retryable(exc) is True
    (line,) = h.log_lines()
    assert line["status"] == "retry_queued"
    assert line["error_class"] == "http_502"
    assert line["failure_notice_published"] == "true"
    assert h.sqs.visibility_calls == [
        {"QueueUrl": QUEUE_URL, "ReceiptHandle": "rh-1", "VisibilityTimeout": 30}
    ]
    assert h.github.calls == []  # production transport used; FakeGitHub untouched


# --- header-injection ValueError credential leak ---


@pytest.mark.parametrize("header_name", ["Authorization", "authorization", "AUTHORIZATION"])
@pytest.mark.parametrize(
    "token",
    [
        "ghp_clean-secret-token\nX",
        "ghp_clean-secret-token\rX",
        "ghp_clean-secret-token\x00X",
        "ghp_token\x1fX",
        "ghp_token\x7fX",
        "ghp_cléan-secret-token",
    ],
)
def test_invalid_authorization_header_maps_to_typed_credential_fault_without_secret(
    monkeypatch, token, header_name
):
    """An unusable bearer token (CR/LF, control, non-ASCII) is rejected
    before `Request`/`urlopen` as a typed non-retryable `http_401` with the
    token absent from message, repr, traceback, cause and context — for
    any case variant of the case-insensitive `Authorization` header name."""

    def fail_transport(*args, **kwargs):
        raise AssertionError("transport must not run for an invalid credential header")

    monkeypatch.setattr(worker_handler, "Request", fail_transport)
    monkeypatch.setattr(worker_handler, "urlopen", fail_transport)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST",
            "https://api.github.com/repos/o/r/issues/1/comments",
            {header_name: f"Bearer {token}"},
            b"{}",
        )
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status == 401
    assert exc.error_class == "http_401"
    assert is_retryable(exc) is False
    assert _error_class(exc) == "http_401"
    assert _notice_trigger(exc) is NoticeTrigger.GITHUB_401
    rendered = "".join(traceback.format_exception(exc))
    assert token not in str(exc)
    assert token not in repr(exc)
    assert token not in rendered
    assert "ghp_" not in str(exc) + repr(exc) + rendered
    assert exc.__cause__ is None
    assert exc.__context__ is None


@pytest.mark.parametrize("header_value", [b"Bearer tokens", None, 123])
def test_non_string_authorization_header_maps_to_typed_credential_fault(monkeypatch, header_value):
    """A non-string Authorization value is rejected as the same typed
    non-retryable `http_401` instead of a raw TypeError/AttributeError."""

    def fail_transport(*args, **kwargs):
        raise AssertionError("transport must not run for an invalid credential header")

    monkeypatch.setattr(worker_handler, "Request", fail_transport)
    monkeypatch.setattr(worker_handler, "urlopen", fail_transport)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST",
            "https://api.github.com/repos/o/r/issues/1/comments",
            {"Authorization": header_value},
            b"{}",
        )
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status == 401
    assert exc.error_class == "http_401"
    assert is_retryable(exc) is False
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_printable_ascii_boundary_authorization_header_reaches_transport(monkeypatch):
    """The printable-ASCII boundary bytes 0x20 (space) and 0x7e ('~') are
    accepted and reach transport instead of raising the credential fault."""
    token = "ghp_token ~"  # noqa: S105 (boundary fixture with space and '~')
    seen = {}

    def fake_request(url, data=None, headers=None, method=None):
        seen["headers"] = dict(headers)
        return object()

    response = _UrlopenResponse(200, b"{}")
    monkeypatch.setattr(worker_handler, "Request", fake_request)
    monkeypatch.setattr(worker_handler, "urlopen", lambda request, timeout=None: response)
    status, body, headers = _default_github_transport(
        "GET",
        "https://api.github.com/repos/o/r/issues/1/comments",
        {"Authorization": f"Bearer {token}"},
        None,
    )
    assert (status, body, headers) == (200, b"{}", {})
    assert seen["headers"]["Authorization"] == f"Bearer {token}"
    assert " " in seen["headers"]["Authorization"]
    assert "~" in seen["headers"]["Authorization"]


def test_unrelated_valueerror_from_request_construction_maps_to_transport_error(monkeypatch):
    """A non-credential ValueError from `Request` construction is a
    retryable `transport_error`, never a credential fault."""

    def bad_request(*args, **kwargs):
        raise ValueError("unrelated request construction fault")

    monkeypatch.setattr(worker_handler, "Request", bad_request)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST",
            "https://api.github.com/repos/o/r/issues/1/comments",
            {"Authorization": "Bearer ghp_valid-token"},
            b"{}",
        )
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    assert _notice_trigger(exc) is NoticeTrigger.TRANSIENT
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    rendered = "".join(traceback.format_exception(exc))
    assert "unrelated request construction fault" not in rendered
    assert "ghp_valid-token" not in str(exc) + repr(exc) + rendered


@pytest.mark.parametrize(
    "error",
    [
        ValueError("unrelated transport fault"),
        UnicodeEncodeError("ascii", "https://api.github.com/é", 0, 1, "not in range(128)"),
    ],
)
def test_unrelated_valueerror_from_urlopen_maps_to_retryable_transport_error(monkeypatch, error):
    """Any non-credential ValueError escaping `urlopen` (unrelated parse
    fault, non-ASCII URL path) is retryable `transport_error`, never the
    old broad catch-all `http_401`."""
    token = "ghp_valid-token"  # noqa: S105 (fake fixture)

    def open_with_fault(request, timeout=None):
        raise error

    monkeypatch.setattr(worker_handler, "urlopen", open_with_fault)
    with pytest.raises(GitHubError) as exc_info:
        _default_github_transport(
            "POST",
            "https://api.github.com/repos/o/r/issues/1/comments",
            {"Authorization": f"Bearer {token}"},
            b"{}",
        )
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    assert _error_class(exc) == "transport_error"
    assert _notice_trigger(exc) is NoticeTrigger.TRANSIENT
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    rendered = "".join(traceback.format_exception(exc))
    assert str(error) not in rendered
    assert token not in str(exc) + repr(exc) + rendered


def test_unrelated_valueerror_worker_boundary_is_retry_queued(monkeypatch):
    """End-to-end: an unrelated `ValueError` from the production transport
    surfaces at the worker boundary as retryable `transport_error` →
    `retry_queued`, never `discarded_error`."""
    monkeypatch.setenv("WORK_QUEUE_URL", QUEUE_URL)
    posts = []

    def open_github(request, timeout=None):
        if request.get_method() == "POST":
            posts.append(request)
            if len(posts) == 1:
                raise ValueError("unrelated transport fault")
            return _UrlopenResponse(201, json.dumps({"id": NOTICE_ID}).encode())
        return _UrlopenResponse(200, b"[]")

    monkeypatch.setattr(worker_handler, "urlopen", open_github)
    h = _Harness(meta=[(200, SHA_B)])
    with pytest.raises(GitHubError) as exc_info:
        h.run(_envelope(), use_production_github=True, receive_count="1")
    exc = exc_info.value
    assert type(exc) is GitHubError
    assert exc.status is None
    assert exc.error_class == "transport_error"
    assert is_retryable(exc) is True
    (line,) = h.log_lines()
    assert line["status"] == "retry_queued"
    assert line["error_class"] == "transport_error"
    assert line["failure_notice_published"] == "true"


def test_newline_token_worker_boundary_rejected_without_secret(monkeypatch, caplog):
    """End-to-end: a CR/LF bearer token never escapes as ValueError and
    never reaches a log line or sink event; config hydration rejects it as
    a typed non-retryable fault before transport."""
    token = "ghp_clean\nX"  # noqa: S105 (header-injection fixture)
    values = dict(SSM_VALUES)
    values["/pr-reviewer/github-token"] = token

    def fail_transport(*args, **kwargs):
        raise AssertionError("transport must not run for an invalid credential header")

    monkeypatch.setattr(worker_handler, "urlopen", fail_transport)
    caplog.set_level("INFO", logger="worker_handler")
    h = _Harness(meta=[(200, SHA_B)], ssm_values=values)
    result = h.run(_envelope(), use_production_github=True)
    assert result == {"ok": True, "results": ["discarded_error"]}
    (line,) = h.log_lines()
    assert line["status"] == "discarded_error"
    assert line["error_class"] == "config_github_token_bad_chars"
    assert token not in json.dumps(h.sink)
    assert "ghp_clean" not in caplog.text


# --- `LlmError("length")` failure-notice row ---


def test_notice_trigger_length_maps_to_llm_unusable_and_stays_retryable():
    """Truncated-at-max_tokens provider output is retryable AND maps to
    the LLM_UNUSABLE notice row (never silent completion/DLQ)."""
    exc = LlmError("length")
    assert is_retryable(exc) is True
    assert _error_class(exc) == "length"
    assert _notice_trigger(exc) is NoticeTrigger.LLM_UNUSABLE


def test_length_notice_phase_policy_retrying_intermediate_final():
    """Same phase policy as other transient/LLM-unusable rows: RETRYING
    at the first attempt, silent intermediate, FINAL at maxReceiveCount."""
    trigger = _notice_trigger(LlmError("length"))
    assert trigger is NoticeTrigger.LLM_UNUSABLE
    assert notice_phase(trigger, receive_count=1, max_receive_count=3) is NoticePhase.RETRYING
    assert should_publish_notice(trigger, receive_count=1, max_receive_count=3) is True
    assert notice_phase(trigger, receive_count=2, max_receive_count=3) is None
    assert should_publish_notice(trigger, receive_count=2, max_receive_count=3) is False
    assert notice_phase(trigger, receive_count=3, max_receive_count=3) is NoticePhase.FINAL
    assert should_publish_notice(trigger, receive_count=3, max_receive_count=3) is True


def test_length_failure_publishes_retrying_notice_on_first_delivery():
    """End-to-end: `finish_reason: "length"` raises retryable LlmError
    'length', logs `retry_queued`, and publishes the RETRYING notice on
    the first delivery."""
    h = _Harness(
        meta=[(200, SHA_B)],
        llm_script=[("response", 200, _completion(finish_reason="length"))],
    )
    with pytest.raises(LlmError) as exc_info:
        h.run(_envelope(), receive_count="1")
    assert exc_info.value.error_class == "length"
    (line,) = h.log_lines()
    assert line["status"] == "retry_queued"
    assert line["error_class"] == "length"
    assert line["failure_notice_published"] == "true"
    posts = [call for call in h.github.calls if call["method"] == "POST"]
    assert len(posts) == 1
    assert "retried automatically" in posts[0]["body"]["body"]
    assert len(h.github.comments) == 1


def test_length_failure_replaces_notice_in_place_at_final_attempt():
    """Second delivery at `maxReceiveCount` adopts and PATCHes the same
    notice comment id — never a second POST — and switches it to FINAL."""
    h = _Harness(
        meta=[(200, SHA_B)],
        llm_script=[
            ("response", 200, _completion(finish_reason="length")),
            ("response", 200, _completion(finish_reason="length")),
        ],
    )
    with pytest.raises(LlmError):
        h.run(_envelope(), receive_count="1")
    (notice_id,) = h.github.comments
    assert "retried automatically" in h.github.comments[notice_id]

    with pytest.raises(LlmError) as exc_info:
        h.run(_envelope(), receive_count="3")
    assert exc_info.value.error_class == "length"
    lines = h.log_lines()
    assert lines[-1]["status"] == "retry_queued"
    assert lines[-1]["failure_notice_published"] == "true"
    posts = [call for call in h.github.calls if call["method"] == "POST"]
    patches = [call for call in h.github.calls if call["method"] == "PATCH"]
    assert len(posts) == 1
    assert len(patches) == 1
    assert patches[0]["url"].endswith(f"/issues/comments/{notice_id}")
    assert "3 attempts" in patches[0]["body"]["body"]
    assert "retried automatically" not in patches[0]["body"]["body"]
    assert h.github.comments == {notice_id: patches[0]["body"]["body"]}
