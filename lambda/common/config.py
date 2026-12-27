"""SSM-backed runtime config (ARCHITECTURE.md §2.3, §2.6; Constitution III).

One batched `GetParameters` call at cold start (cold start always fetches);
cached in warm-container state behind this injectable provider — never
re-fetched mid-warm except on 401 (`invalidate()`/`bust()` → next `get()`
re-fetches immediately) or the 30-minute TTL. The SSM accessor and the clock
are constructor-injected so tests stay parallel-safe and free of
module-global state; this module never constructs clients itself.
Production passes `boto3.client("ssm").get_parameters` in.

Endpoint hydration validates HTTPS scheme + host allow-list
(ARCHITECTURE.md §2.6); the allow-list is injected (secure default:
empty — every host is
rejected until explicitly allowed). Missing/invalid parameters raise typed
`ConfigError` (a `ValueError`) with machine-readable `field`/`reason`.

Secrets never appear in `repr()` or error text (Constitution III).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

TTL_SECONDS = 30 * 60

GITHUB_TOKEN_NAME = "/pr-reviewer/github-token"  # noqa: S105 (SSM path, not a credential)
WEBHOOK_SECRET_NAME = "/pr-reviewer/webhook-secret"  # noqa: S105 (SSM path)
GLM_API_KEY_NAME = "/pr-reviewer/glm-api-key"
GLM_MODEL_NAME = "/pr-reviewer/glm-model"
GLM_ENDPOINT_NAME = "/pr-reviewer/glm-endpoint"

# Worker fetch surface (ARCHITECTURE.md §2.6) — one batched call. The
# webhook secret is NOT in this set: §2.6 gates it "Ingress-only IAM" (the
# ingress fetches it via its singular GetParameter path), and iam.tf grants
# the worker exactly these four ARNs — one unauthorized name in a batched
# GetParameters denies the whole call.
PARAMETER_NAMES = (
    GITHUB_TOKEN_NAME,
    GLM_API_KEY_NAME,
    GLM_MODEL_NAME,
    GLM_ENDPOINT_NAME,
)

_FIELD_BY_NAME = {
    GITHUB_TOKEN_NAME: "github_token",
    GLM_API_KEY_NAME: "glm_api_key",
    GLM_MODEL_NAME: "glm_model",
    GLM_ENDPOINT_NAME: "glm_endpoint",
}


def _printable_ascii(value: str) -> bool:
    """True iff every char is printable ASCII (0x20..0x7e).

    Header values and endpoints must be encodable by http.client; control
    chars/newlines and non-ASCII chars are rejected before transport.
    """
    return all(" " <= ch <= "~" for ch in value)


class ConfigError(ValueError):
    """Typed config rejection: `field` names the logical parameter
    (`github_token`, `glm_api_key`, `glm_model`, `glm_endpoint`),
    `reason` is a machine-readable code (`missing`,
    `empty`, `bad_chars`, `bad_scheme`, `bad_host`, `bad_whitespace`).
    Never carries secret values."""

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"invalid config: {field}: {reason}")


class ConfigFetchError(Exception):
    """SSM accessor failure during a config fetch (provider/network
    exception not expressible without importing botocore — house rule is
    stdlib + boto3 only). Carries only the wrapped exception's class name,
    never its message (which could embed account/parameter detail)."""

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(f"config fetch failed: {error_class}")


@dataclass(frozen=True, repr=False)
class AppConfig:
    """Hydrated runtime config — all values decrypted via `WithDecryption`.
    Worker surface per ARCHITECTURE.md §2.6: the webhook secret is
    ingress-only and is
    fetched by the ingress helper, never through this provider."""

    github_token: str
    glm_api_key: str
    glm_model: str
    glm_endpoint: str

    def __repr__(self) -> str:
        return (
            f"AppConfig(glm_model={self.glm_model!r}, "
            f"glm_endpoint={self.glm_endpoint!r}, secrets=<redacted>)"
        )


# Injected SSM accessor: mirrors `SSM.Client.get_parameters` so production
# can pass the bound method directly. `Names`/`WithDecryption` keep boto3
# casing; response shape is the real GetParameters shape
# (`{"Parameters": [{"Name", "Value"}], "InvalidParameters": [...]}`).
SsmAccessor = Callable[..., dict[str, Any]]

Clock = Callable[[], float]


class ConfigProvider:
    """Cached SSM config with TTL + 401 cache-bust (ARCHITECTURE.md §2.3)."""

    def __init__(
        self,
        ssm_accessor: SsmAccessor,
        clock: Clock | None = None,
        parameter_names: tuple[str, ...] | None = None,
        allowed_endpoint_hosts: tuple[str, ...] = (),
    ) -> None:
        self._ssm = ssm_accessor
        self._clock = clock if clock is not None else time.time
        self._names = tuple(parameter_names) if parameter_names is not None else PARAMETER_NAMES
        self._allowed_hosts = frozenset(h.lower() for h in allowed_endpoint_hosts)
        self._cached: AppConfig | None = None
        self._fetched_at = 0.0

    @property
    def allowed_hosts(self) -> frozenset[str]:
        """Env-configured endpoint host set, lowercased at ingest."""
        return self._allowed_hosts

    def get(self) -> AppConfig:
        """Return the cached config, re-fetching on cold start, TTL expiry,
        or after `invalidate()`/`bust()`.

        A TTL refresh failure (SSM outage or a bad refreshed value) falls
        back to the last good cached config so a warm container that
        already hydrated good config keeps serving it; the fetch timestamp
        is not advanced, so a later `get()` re-attempts the refresh. Cold
        start and post-`invalidate()`/`bust()` fetches have no cached value
        to fall back to and still propagate — the 401 path must observe
        the refresh failure instead of serving rejected credentials.

        A backwards clock (negative elapsed) simply yields no refetch —
        accepted; no spec governs clock behavior, so this documents
        rather than fixes it."""
        now = self._clock()
        if self._cached is None:
            self._cached = self._fetch()
            self._fetched_at = now
        elif (now - self._fetched_at) >= TTL_SECONDS:
            try:
                fresh = self._fetch()
            except (ConfigError, ConfigFetchError, OSError) as exc:
                self._log_refresh_failure(exc)
                return self._cached
            self._cached = fresh
            self._fetched_at = now
        return self._cached

    @staticmethod
    def _log_refresh_failure(exc: Exception) -> None:
        """Surface a stale-serving refresh failure without secret values;
        only the class/field/reason codes reach the log record."""
        if isinstance(exc, ConfigError):
            error_class = f"config_{exc.field}_{exc.reason}"
        elif isinstance(exc, ConfigFetchError):
            error_class = f"config_fetch_{exc.error_class}"
        else:
            error_class = type(exc).__name__
        logger.warning(
            "config_refresh_failed",
            extra={"status": "config_stale", "error_class": error_class},
        )

    def invalidate(self) -> None:
        """Drop the cache (401 path, ARCHITECTURE.md §2.3): the next `get()`
        re-fetches immediately regardless of TTL."""
        self._cached = None

    def bust(self) -> None:
        """Alias of `invalidate()` for the 401 cache-bust entrypoint."""
        self.invalidate()

    def _fetch(self) -> AppConfig:
        try:
            response = self._ssm(Names=list(self._names), WithDecryption=True)
        except OSError:
            # Standard network/IO failure: propagated as-is and absorbed
            # by the TTL stale fallback.
            raise
        except (TypeError, AttributeError, NameError, KeyError, IndexError):
            # Programming/shape faults stay loud — never masked as stale.
            raise
        except Exception as exc:  # noqa: BLE001 (boto3/botocore provider error boundary)
            # Provider-defined transient errors (botocore ClientError /
            # BotoCoreError et al.) without importing botocore.
            raise ConfigFetchError(type(exc).__name__) from exc
        invalid = set(response.get("InvalidParameters", []))
        by_name = {p["Name"]: p["Value"] for p in response.get("Parameters", [])}
        values: dict[str, str] = {}
        for name in self._names:
            field = _FIELD_BY_NAME.get(name, name)
            if name in invalid or name not in by_name:
                raise ConfigError(field, "missing")
            value = by_name[name]
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(field, "empty")
            values[field] = value
        for field in ("github_token", "glm_api_key", "glm_model", "glm_endpoint"):
            if field not in values:
                raise ConfigError(field, "missing")
        for field in ("github_token", "glm_api_key"):
            # Header values must be printable ASCII: control chars/newlines
            # break http.client header construction (embedding the value in
            # a raw ValueError), and non-ASCII chars fail ascii encoding.
            if not _printable_ascii(values[field]):
                raise ConfigError(field, "bad_chars")
        self._check_endpoint(values["glm_endpoint"])
        return AppConfig(
            github_token=values["github_token"],
            glm_api_key=values["glm_api_key"],
            glm_model=values["glm_model"],
            glm_endpoint=values["glm_endpoint"],
        )

    def _check_endpoint(self, endpoint: str) -> None:
        # Raw whitespace (trailing-space typo, newline, embedded space) is
        # invalid in a URL and would otherwise survive hydration to surface
        # as an http.client.InvalidURL at call time; reject it permanently
        # at config validation instead.
        if any(ch.isspace() for ch in endpoint):
            raise ConfigError("glm_endpoint", "bad_whitespace")
        # Non-ASCII/control characters cannot be encoded by http.client's
        # request-line construction (UnicodeEncodeError surfaces at call
        # time as a bare ValueError); reject them at hydration instead.
        if not _printable_ascii(endpoint):
            raise ConfigError("glm_endpoint", "bad_chars")
        parts = urlsplit(endpoint)
        if parts.scheme.lower() != "https":
            raise ConfigError("glm_endpoint", "bad_scheme")
        host = (parts.hostname or "").lower()
        if not host or host not in self._allowed_hosts:
            raise ConfigError("glm_endpoint", "bad_host")


# Multi-agent knobs: the 12 env vars below; `BUDGET_MARGIN_S` is the
# single margin.
#
# Plain environment variables with documented defaults, resolved at CALL
# time on every `multi_agent_config()` read — never import time, never
# cached in module or `ConfigProvider` state — so tests monkeypatch env
# cleanly and `reset_config_cache` (which drops only the SSM provider)
# can never freeze these. This module defines names, defaults, and
# parsing only.
DEFAULT_MULTI_AGENT = 0
DEFAULT_MULTI_AGENT_PHASE0 = 1
DEFAULT_FANOUT_CONCURRENCY = 3
DEFAULT_MUTEX_LEASE_TTL_S = 900
DEFAULT_REASONING_MAX_CHARS = 4000
# Provisional: the ship config is picked from measured p95 — this
# infrastructure default must not pre-decide it.
DEFAULT_REASONING_EFFORT = "low"
DEFAULT_WAVE_WAIT_FOR_S = 300
DEFAULT_VERIFIER_WAIT_FOR_S = 240
DEFAULT_SYNTHESIZER_WAIT_FOR_S = 180
DEFAULT_SINGLE_PASS_WAIT_FOR_S = 240
DEFAULT_SOCKET_READ_TIMEOUT_S = 240
DEFAULT_BUDGET_MARGIN_S = 60


@dataclass(frozen=True)
class MultiAgentConfig:
    """Resolved multi-agent knobs — one `multi_agent_config()` snapshot
    per read (call-time env resolution, no cache)."""

    multi_agent: int
    multi_agent_phase0: int
    fanout_concurrency: int
    mutex_lease_ttl_s: int
    reasoning_max_chars: int
    reasoning_effort: str
    wave_wait_for_s: int
    verifier_wait_for_s: int
    synthesizer_wait_for_s: int
    single_pass_wait_for_s: int
    socket_read_timeout_s: int
    budget_margin_s: int


def _env_int(name: str, default: int) -> int:
    """Parse an int knob; missing/unparseable/empty → the documented
    default (same fail-to-default discipline as `llm._read_timeout_s`).
    Range enforcement belongs to the consuming stage, not the parser."""
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


def replay_base_url() -> str:
    """Viewer Function URL for the canonical comment's replay footer.
    Empty string = footer omitted (feature off). Not a multi-agent var
    — publish decoration only, read directly by the worker publish path.
    Trailing slashes stripped so the footer can append `/runs/...`
    unconditionally."""
    return os.environ.get("REPLAY_BASE_URL", "").strip().rstrip("/")


def multi_agent_config() -> MultiAgentConfig:
    """Read the 12 multi-agent knobs from the environment."""
    return MultiAgentConfig(
        multi_agent=_env_int("MULTI_AGENT", DEFAULT_MULTI_AGENT),
        multi_agent_phase0=_env_int("MULTI_AGENT_PHASE0", DEFAULT_MULTI_AGENT_PHASE0),
        fanout_concurrency=_env_int("FANOUT_CONCURRENCY", DEFAULT_FANOUT_CONCURRENCY),
        mutex_lease_ttl_s=_env_int("MUTEX_LEASE_TTL_S", DEFAULT_MUTEX_LEASE_TTL_S),
        reasoning_max_chars=_env_int("REASONING_MAX_CHARS", DEFAULT_REASONING_MAX_CHARS),
        reasoning_effort=os.environ.get("REASONING_EFFORT", "") or DEFAULT_REASONING_EFFORT,
        wave_wait_for_s=_env_int("WAVE_WAIT_FOR_S", DEFAULT_WAVE_WAIT_FOR_S),
        verifier_wait_for_s=_env_int("VERIFIER_WAIT_FOR_S", DEFAULT_VERIFIER_WAIT_FOR_S),
        synthesizer_wait_for_s=_env_int("SYNTHESIZER_WAIT_FOR_S", DEFAULT_SYNTHESIZER_WAIT_FOR_S),
        single_pass_wait_for_s=_env_int("SINGLE_PASS_WAIT_FOR_S", DEFAULT_SINGLE_PASS_WAIT_FOR_S),
        socket_read_timeout_s=_env_int("SOCKET_READ_TIMEOUT_S", DEFAULT_SOCKET_READ_TIMEOUT_S),
        budget_margin_s=_env_int("BUDGET_MARGIN_S", DEFAULT_BUDGET_MARGIN_S),
    )
