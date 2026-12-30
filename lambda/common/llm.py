"""Provider chat-completions client (ARCHITECTURE.md §2.3, §2.7;
Constitution III).

Sends one `temperature: 0.2` chat-completions POST over stdlib
`http.client` — no model SDKs (Constitution II). Model, endpoint, and API
key arrive as injected parameters: their VALUES originate from SSM
hydration (`common.config`), but this module performs no SSM access
itself — the worker injects the hydrated values, keeping the client pure.

Timeout policy (ARCHITECTURE.md §2.3): connect 2 s, read env-configurable
(`SOCKET_READ_TIMEOUT_S`, default 240 s, clamped to [30, 600] — see
`_read_timeout_s`) with an explicit per-call `read_timeout_s` override
(resolved once at entry, applied at the socket switch below). stdlib
exposes a single socket timeout, so the connection is opened with
`timeout=CONNECT_TIMEOUT_S` and, once connected, the socket is switched
to the resolved read timeout for the response read.
`CONNECT_TIMEOUT_S` and `DEFAULT_READ_TIMEOUT_S` are exported for tests
to pin.

Error semantics: HTTP errors, timeouts, connection failures, and
malformed responses raise typed `LlmError` (machine-readable
`error_class`) — never swallowed, never `None`-as-success — so the queue
owns the retry (visibility redelivery, DLQ after `maxReceiveCount 3`).

Logging is minimal (ARCHITECTURE.md §6.2): one static-message record per
call carrying only `status` / `duration_ms` / token usage
(`prompt_tokens`, `completion_tokens`, `total_tokens`) plus
`error_class` on failure. Prompt, diff, completion, endpoint
credentials, and the API key never reach a log record or an exception
message.

The transport is injected (`_connection_factory(host, port, *, timeout)`)
so tests stub it in-process — no live external calls.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from common.config import _printable_ascii

TEMPERATURE = 0.2
USER_AGENT = "serverless-pr-reviewer/1.0"
# Provider `max_tokens` includes reasoning tokens on thinking-enabled models.
# 16384 truncated multi-agent specialists (correctness/tests hit
# `finish_reason: "length"`) after the DeepSeek switch; 32768 then truncated
# single-pass reviews whose reasoning alone reached ~29-32k tokens (the
# published comment body is ~1k), so 65536 covers the observed reasoning
# budget; the OpenCode Go model's output limit is 384k.
MAX_TOKENS = 65536
CONNECT_TIMEOUT_S = 2
# Default server-wait budget (s): observed endpoint latency straddles a
# 45 s budget, so the default covers the observed p99 with headroom.
# Override per deploy via `SOCKET_READ_TIMEOUT_S` (one of the 12 declared
# multi-agent env knobs, pinned in terraform/compute.tf); resolved at
# request time (not import time) so tests can monkeypatch cleanly. The
# deployed 240 s default is <= the 300 s wave window, so a wave-expired
# abandoned pool thread is bounded inside the window.
DEFAULT_READ_TIMEOUT_S = 240
READ_TIMEOUT_MIN_S = 30
READ_TIMEOUT_MAX_S = 600
READ_TIMEOUT_ENV_VAR = "SOCKET_READ_TIMEOUT_S"

# Thinking portability gate: the `"thinking": {"type": "disabled"}`
# payload key is GLM-specific and is sent ONLY when the model looks like
# a GLM model (`startswith "glm"`) AND the endpoint host is a known GLM
# host below. Any other provider/model may reject an unknown key, so the
# key is omitted entirely there (never an `"enabled"` variant). The
# worker threads its env-configured host set (`GLM_ALLOWED_HOSTS`
# environment, terraform/compute.tf) through
# `review_diff(allowed_hosts=...)`; the set below is the default when
# the caller passes nothing. If infra adds a GLM host, update the
# environment (and this default to match).
GLM_ALLOWED_HOSTS = frozenset({"api.z.ai", "opencode.ai"})

logger = logging.getLogger(__name__)

# Factory seam: mirrors `http.client.HTTPSConnection(host, port, timeout=…)`.
# The returned object must support `connect()`, `.sock.settimeout()`,
# `request(method, path, body, headers)`, `getresponse()` (→ `.status`,
# `.read()`), and `close()`.
ConnectionFactory = Callable[..., Any]

Clock = Callable[[], float]


class LlmError(Exception):
    """Typed LLM failure for queue-retry semantics.

    `error_class` is machine-readable: `bad_endpoint`, `timeout`,
    `connection_error`, `http_{status}`, `invalid_response`, `invalid_key`,
    `length` (truncated at the provider max tokens),
    `rate_limit` (Z.AI concurrency-cap code 1302 on HTTP 429).
    The message never carries prompt, diff, completion, or key material.
    """

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(f"llm request failed: {error_class}")


@dataclass(frozen=True)
class ReviewResult:
    """Parsed completion: Markdown content plus provider-observed usage.

    `reasoning_content` is the provider's reasoning trace when the call
    ran with thinking enabled, else `None` — the raw
    trace is truncated at capture by the caller (`REASONING_MAX_CHARS`),
    never summarized here.
    """

    content: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    reasoning_content: str | None = None


def _default_factory(host: str, port: int, *, timeout: int) -> http.client.HTTPSConnection:
    return http.client.HTTPSConnection(host, port, timeout=timeout)


def _read_timeout_s() -> int:
    """Resolve the read (server-wait) budget in seconds, at request time.

    `SOCKET_READ_TIMEOUT_S` (the declared multi-agent knob, terraform
    pinned) parsed as int; missing/unparseable → the documented default;
    clamped to `[READ_TIMEOUT_MIN_S, READ_TIMEOUT_MAX_S]`. Import-time
    resolution would freeze the value for the container lifetime —
    request-time keeps env-override and test monkeypatching clean.
    """
    try:
        value = int(os.environ.get(READ_TIMEOUT_ENV_VAR, ""))
    except (TypeError, ValueError):
        return DEFAULT_READ_TIMEOUT_S
    return max(READ_TIMEOUT_MIN_S, min(READ_TIMEOUT_MAX_S, value))


def _split_endpoint(endpoint: Any) -> tuple[str, int, str]:
    if not isinstance(endpoint, str):
        raise LlmError("bad_endpoint")
    # Raw whitespace is never valid in a URL (trailing-space config typo);
    # reject it as a permanent caller fault instead of letting it surface
    # later as an http.client.InvalidURL misclassified as transient.
    if any(ch.isspace() for ch in endpoint):
        raise LlmError("bad_endpoint")
    # Non-ASCII/control characters cannot be encoded by http.client's
    # request-line construction (UnicodeEncodeError is a ValueError and
    # would be misclassified as `invalid_key` at request time); reject the
    # endpoint as `bad_endpoint` before any connection work.
    if not _printable_ascii(endpoint):
        raise LlmError("bad_endpoint")
    try:
        parts = urlsplit(endpoint)
        if parts.scheme.lower() != "https":
            raise LlmError("bad_endpoint")
        host = parts.hostname or ""
        if not host:
            raise LlmError("bad_endpoint")
        # `parts.port` raises ValueError for non-numeric/out-of-range ports;
        # contain it as a typed permanent bad_endpoint.
        port = parts.port or 443
    except ValueError:
        raise LlmError("bad_endpoint") from None
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return host, port, path


def _parse_result(payload: Any) -> ReviewResult:
    if not isinstance(payload, dict):
        raise LlmError("invalid_response")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LlmError("invalid_response")
    first = choices[0]
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        # Truncated at the provider max tokens: the partial content is
        # unusable — error, never silent success.
        raise LlmError("length")
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content:
        raise LlmError("invalid_response")
    reasoning = message.get("reasoning_content") if isinstance(message, dict) else None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        usage = {}

    def _tokens(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return ReviewResult(
        content=content,
        prompt_tokens=_tokens("prompt_tokens"),
        completion_tokens=_tokens("completion_tokens"),
        total_tokens=_tokens("total_tokens"),
        reasoning_content=reasoning if isinstance(reasoning, str) else None,
    )


def _is_rate_limit_1302(raw: bytes) -> bool:
    """Z.AI concurrency-cap signal: an HTTP 429 whose
    JSON body carries error code 1302. The code travels as a string in
    Zhipu error envelopes (`{"error": {"code": "1302", ...}}`); the int
    form is accepted too. Anything unparseable or otherwise shaped is
    not a 1302 — the caller keeps the generic `http_429` class."""
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    candidates = []
    if isinstance(error, dict):
        candidates.append(error.get("code"))
    candidates.append(payload.get("code"))
    return any(
        isinstance(code, (int, str)) and not isinstance(code, bool) and str(code) == "1302"
        for code in candidates
    )


def review_diff(
    *,
    api_key: str,
    model: str,
    endpoint: str,
    system_prompt: str,
    diff_text: str,
    allowed_hosts: frozenset[str] | None = None,
    thinking_enabled: bool = False,
    reasoning_effort: str = "low",
    read_timeout_s: int | None = None,
    session_id: str | None = None,
    _connection_factory: ConnectionFactory | None = None,
    _clock: Clock | None = None,
) -> ReviewResult:
    """Run one chat-completions review; raise `LlmError` on any failure.

    `endpoint` is the full HTTPS chat-completions URL from SSM hydration.
    `diff_text` carries the assembled review payload (PR metadata + budgeted
    diff + prior comment), not bare diff text.
    `allowed_hosts` is the env-configured GLM host set threaded through
    by the worker; `None` (default) falls back to `GLM_ALLOWED_HOSTS`.
    `thinking_enabled` sends `thinking: {"type": "enabled"}` plus
    `reasoning_effort` on GLM endpoints (multi-agent
    specialists/verifier/synthesizer) — the default `False` sends the
    single-pass `disabled` payload.
    `read_timeout_s` is the explicit socket read budget: `None`
    (default) resolves `_read_timeout_s()` exactly once at entry; a
    passed value is used verbatim with no env resolution.
    `session_id` sets `x-opencode-session` when non-empty (stripped); on
    `opencode.ai` hosts a missing/empty value generates `ses_<uuid4>`.
    Every request sends `User-Agent: USER_AGENT`.
    """
    if not api_key or not model:
        raise LlmError("bad_endpoint")
    if isinstance(api_key, str) and not api_key.strip():
        # Blank-but-truthy credential (whitespace-only): stdlib header
        # validation accepts bare spaces, so without this guard the key
        # would travel to the provider and fail there. Classify it here
        # as malformed credential material instead — deterministic,
        # non-retryable (`invalid_key`).
        raise LlmError("invalid_key")
    host, port, path = _split_endpoint(endpoint)
    factory = _connection_factory if _connection_factory is not None else _default_factory
    clock = _clock if _clock is not None else time.monotonic
    start = clock()
    if read_timeout_s is None:
        resolved_timeout_s = _read_timeout_s()
    elif (
        not isinstance(read_timeout_s, int)
        or isinstance(read_timeout_s, bool)
        or read_timeout_s < 1
    ):
        # Caller-shape fault (same class as the credential-shape faults
        # above): fail here as typed `LlmError`, never as a raw
        # `TypeError` escaping `sock.settimeout` below.
        raise LlmError("bad_endpoint")
    else:
        resolved_timeout_s = read_timeout_s
    # Thinking portability gate: GLM-only key (see GLM_ALLOWED_HOSTS) —
    # omitted for every other provider so non-GLM endpoints never see it.
    payload: dict[str, Any] = {
        "model": model,
        # Provider default runs GLM reasoning (~1.3K tokens, ~45s)
        # before answering, which overruns the read budget.
        # Thinking-off measured 5-8s.
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": diff_text},
        ],
        "temperature": TEMPERATURE,
        # Explicit ceiling so truncation surfaces as
        # `LlmError("length")` instead of silent success.
        "max_tokens": MAX_TOKENS,
    }
    if model.startswith("glm") and host.lower() in (
        GLM_ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
    ):
        if thinking_enabled:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = reasoning_effort
        else:
            payload["thinking"] = {"type": "disabled"}
    elif host.lower() == "opencode.ai" and model.startswith("deepseek"):
        payload["reasoning_effort"] = reasoning_effort
    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    conn = None
    try:
        conn = factory(host, port, timeout=CONNECT_TIMEOUT_S)
        conn.connect()
        # Read budget starts after the TCP/TLS handshake: switch the
        # connected socket from the connect timeout to the entry-resolved
        # read timeout (`read_timeout_s` override or one `_read_timeout_s()`
        # resolution — never re-resolved mid-call).
        conn.sock.settimeout(resolved_timeout_s)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        }
        cleaned_session_id = session_id.strip() if isinstance(session_id, str) else ""
        if cleaned_session_id:
            headers["x-opencode-session"] = cleaned_session_id
        elif host.lower() == "opencode.ai":
            headers["x-opencode-session"] = f"ses_{uuid.uuid4().hex}"
        conn.request(
            "POST",
            path,
            body=body,
            headers=headers,
        )
        response = conn.getresponse()
        raw = response.read()
        if response.status != 200:
            if response.status == 429 and _is_rate_limit_1302(raw):
                # Z.AI concurrency cap: fail fast to wave survivors —
                # the worker boundary retries it as a transient via the
                # unknown-fault default.
                raise LlmError("rate_limit")
            raise LlmError(f"http_{response.status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise LlmError("invalid_response") from None
        result = _parse_result(payload)
    except LlmError as exc:
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": exc.error_class,
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise
    except TimeoutError:
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": "timeout",
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise LlmError("timeout") from None
    except OSError:
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": "connection_error",
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise LlmError("connection_error") from None
    except ValueError:
        # Request-construction fault: `http.client.putheader` rejects
        # control characters in the Authorization value with a ValueError
        # whose message EMBEDS the full header value (`Bearer <API KEY>`).
        # `from None` (like the decode fault above) keeps key material out
        # of tracebacks; the fixed `error_class` keeps it out of logs.
        # Never include the ValueError text in any message or log field.
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": "invalid_key",
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise LlmError("invalid_key") from None
    except http.client.InvalidURL:
        # Request-construction fault (malformed path/URL escaping the
        # pre-flight `_split_endpoint` checks): deterministic caller/config
        # fault, NEVER transient `connection_error` (which would burn queue
        # redeliveries and DLQ on a typo).
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": "bad_endpoint",
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise LlmError("bad_endpoint") from None
    except http.client.HTTPException:
        # Transport faults escaping the typed handlers above (BadStatusLine,
        # IncompleteRead). Ordered AFTER `OSError` deliberately:
        # RemoteDisconnected subclasses both, and its pre-existing OSError
        # path owns it — this arm covers only the pure-HTTPException rest.
        elapsed_ms = max(0, int((clock() - start) * 1000))
        logger.warning(
            "llm_review",
            extra={
                "status": "llm_error",
                "error_class": "connection_error",
                "duration_ms": elapsed_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        )
        raise LlmError("connection_error") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001, S110 (best-effort close on every path)
                pass
    elapsed_ms = max(0, int((clock() - start) * 1000))
    logger.info(
        "llm_review",
        extra={
            "status": "ok",
            "duration_ms": elapsed_ms,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
        },
    )
    return result
