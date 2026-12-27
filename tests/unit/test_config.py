"""T013: config cache + hydration cases, injected clock/ssm
(ARCHITECTURE.md §2.3, §2.6).

Cold-start fetch, 30-minute TTL refresh, 401 cache-bust via injected clock;
endpoint hydration rejects non-HTTPS / non-allow-list hosts. Every rejection
is typed: tests assert `ConfigError` plus its machine-readable
`field`/`reason`, never a bare `Exception`. The SSM accessor and clock are
injected — the config module never constructs clients itself.
"""

import logging

import pytest

from common.config import (
    _FIELD_BY_NAME,
    PARAMETER_NAMES,
    TTL_SECONDS,
    ConfigError,
    ConfigFetchError,
    ConfigProvider,
)

GITHUB_TOKEN = "/pr-reviewer/github-token"  # noqa: S105 (SSM path, not a credential)
WEBHOOK_SECRET = "/pr-reviewer/webhook-secret"  # noqa: S105 (SSM path, not a credential)
GLM_API_KEY = "/pr-reviewer/glm-api-key"
GLM_MODEL = "/pr-reviewer/glm-model"
GLM_ENDPOINT = "/pr-reviewer/glm-endpoint"

# Worker fetch surface (ARCHITECTURE.md §2.6) — hard-coded here so the tests verify the
# module fetches exactly these names (no invented parameters; the webhook
# secret is ingress-only per §2.6 and must never appear in the batch).
ALL_NAMES = (GITHUB_TOKEN, GLM_API_KEY, GLM_MODEL, GLM_ENDPOINT)

ALLOWED_HOSTS = ("llm.example.com",)
ENDPOINT_URL = "https://llm.example.com/v1"

GITHUB_TOKEN_VALUE = "ghp-test-token-value"  # noqa: S105 (fake fixture, not a credential)
WEBHOOK_SECRET_VALUE = "webhook-secret-value"  # noqa: S105 (fake fixture)
GLM_API_KEY_VALUE = "glm-key-value"


def _values(endpoint=ENDPOINT_URL):
    return {
        GITHUB_TOKEN: GITHUB_TOKEN_VALUE,
        WEBHOOK_SECRET: WEBHOOK_SECRET_VALUE,
        GLM_API_KEY: GLM_API_KEY_VALUE,
        GLM_MODEL: "glm-5.3-flash",
        GLM_ENDPOINT: endpoint,
    }


class FakeSSM:
    """Injected SSM double mirroring the real GetParameters response shape."""

    def __init__(self, values):
        self.values = dict(values)
        self.calls = []
        self.fail = False
        self.fail_with: BaseException | None = None

    def get_parameters(self, Names, WithDecryption=False):  # noqa: N803 (boto3 shape)
        self.calls.append({"Names": list(Names), "WithDecryption": WithDecryption})
        if self.fail:
            raise OSError("ssm unavailable")
        if self.fail_with is not None:
            raise self.fail_with
        params = [
            {"Name": name, "Value": self.values[name]} for name in Names if name in self.values
        ]
        invalid = [name for name in Names if name not in self.values]
        return {"Parameters": params, "InvalidParameters": invalid}


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _provider(ssm, clock, hosts=ALLOWED_HOSTS):
    return ConfigProvider(ssm.get_parameters, clock=clock, allowed_endpoint_hosts=hosts)


def _rejected(provider, field, reason):
    with pytest.raises(ConfigError) as excinfo:
        provider.get()
    assert excinfo.value.field == field
    assert excinfo.value.reason == reason


# --- TTL -----------------------------------------------------------------


def test_ttl_is_thirty_minutes():
    assert TTL_SECONDS == 30 * 60


def test_cold_start_single_batched_fetch():
    ssm = FakeSSM(_values())
    provider = _provider(ssm, FakeClock())

    config = provider.get()

    assert len(ssm.calls) == 1
    call = ssm.calls[0]
    assert call["WithDecryption"] is True
    assert set(call["Names"]) == set(ALL_NAMES)
    assert config.glm_model == "glm-5.3-flash"
    assert config.glm_endpoint == ENDPOINT_URL
    assert config.github_token == GITHUB_TOKEN_VALUE


def test_second_access_within_ttl_does_not_refetch():
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)

    first = provider.get()
    clock.advance(TTL_SECONDS - 1)
    second = provider.get()

    assert len(ssm.calls) == 1
    assert second is first


def test_access_after_ttl_refetches():
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)

    provider.get()
    clock.advance(TTL_SECONDS + 1)
    ssm.values[GLM_MODEL] = "glm-5.3-flash-rotated"
    config = provider.get()

    assert len(ssm.calls) == 2
    assert config.glm_model == "glm-5.3-flash-rotated"


# --- 401 cache-bust ------------------------------------------------------


def test_401_cache_bust_refetches_immediately():
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)

    provider.get()
    assert len(ssm.calls) == 1

    provider.invalidate()  # 401 path: drop cache (ARCHITECTURE.md §2.3)
    ssm.values[GITHUB_TOKEN] = "ghp-rotated-token"
    config = provider.get()  # no clock advance — bust ignores TTL

    assert len(ssm.calls) == 2
    assert config.github_token == "ghp-rotated-token"  # noqa: S105 (fake fixture)


def test_bust_alias_invalidates_cache():
    ssm = FakeSSM(_values())
    provider = _provider(ssm, FakeClock())

    provider.get()
    provider.bust()
    provider.get()

    assert len(ssm.calls) == 2


# --- endpoint hydration --------------------------------------------------


def test_endpoint_rejects_non_https():
    ssm = FakeSSM(_values(endpoint="http://llm.example.com/v1"))
    _rejected(_provider(ssm, FakeClock()), "glm_endpoint", "bad_scheme")


def test_endpoint_rejects_non_allow_list_host():
    ssm = FakeSSM(_values(endpoint="https://evil.example.com/v1"))
    _rejected(_provider(ssm, FakeClock()), "glm_endpoint", "bad_host")


def test_endpoint_missing_path_still_validates_host():
    ssm = FakeSSM(_values(endpoint="https://llm.example.com"))
    config = _provider(ssm, FakeClock()).get()
    assert config.glm_endpoint == "https://llm.example.com"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://llm.example.com/v1 ",
        " https://llm.example.com/v1",
        "https://llm.example.com/v1\n",
        "https://llm.example.com/v 1",
    ],
)
def test_endpoint_rejects_whitespace(endpoint):
    """Trailing-space/embedded-whitespace typos fail permanently at config
    hydration instead of surfacing as transient InvalidURL at call time."""
    _rejected(
        _provider(FakeSSM(_values(endpoint=endpoint)), FakeClock()),
        "glm_endpoint",
        "bad_whitespace",
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://llm.example.com/v1\u200b",
        "https://llm.example.com/v1\x01",
        "https://llm.example.com/v1\u00e9",
    ],
)
def test_endpoint_rejects_non_ascii_and_control_chars(endpoint):
    """Non-ASCII/control endpoint characters fail at hydration as
    `bad_chars` instead of surfacing as a call-time ValueError."""
    _rejected(
        _provider(FakeSSM(_values(endpoint=endpoint)), FakeClock()),
        "glm_endpoint",
        "bad_chars",
    )


@pytest.mark.parametrize(
    ("name", "field"),
    [
        (GITHUB_TOKEN, "github_token"),
        (GLM_API_KEY, "glm_api_key"),
    ],
)
@pytest.mark.parametrize(
    "bad_value",
    [
        "ghp_clean\nX",
        "ghp_clean\rX",
        "ghp_clean\r\nX",
        "ghp_\x01clean",
        "ghp_clean\u200bX",
        "ghp_clean\u00e9X",
    ],
)
def test_secret_rejects_control_and_non_ascii_chars(name, field, bad_value):
    """Header-invalid token/key chars are rejected with a typed ConfigError
    at hydration; the secret value never appears in the error text."""
    values = _values()
    values[name] = bad_value
    with pytest.raises(ConfigError) as excinfo:
        _provider(FakeSSM(values), FakeClock()).get()
    assert (excinfo.value.field, excinfo.value.reason) == (field, "bad_chars")
    assert bad_value not in str(excinfo.value)


# --- typed rejections ----------------------------------------------------


def test_config_error_is_value_error():
    assert issubclass(ConfigError, ValueError)


def test_missing_parameter_typed():
    values = _values()
    del values[GLM_API_KEY]
    _rejected(_provider(FakeSSM(values), FakeClock()), "glm_api_key", "missing")


def test_empty_parameter_value_typed():
    values = _values()
    values[GITHUB_TOKEN] = ""
    _rejected(_provider(FakeSSM(values), FakeClock()), "github_token", "empty")


def test_no_secrets_in_repr_or_errors():
    ssm = FakeSSM(_values())
    config = _provider(ssm, FakeClock()).get()

    redacted = repr(config)
    assert GITHUB_TOKEN_VALUE not in redacted
    assert WEBHOOK_SECRET_VALUE not in redacted
    assert GLM_API_KEY_VALUE not in redacted

    bad = FakeSSM(_values(endpoint="https://evil.example.com/v1"))
    with pytest.raises(ConfigError) as excinfo:
        _provider(bad, FakeClock()).get()
    assert GITHUB_TOKEN_VALUE not in str(excinfo.value)
    assert WEBHOOK_SECRET_VALUE not in str(excinfo.value)
    assert GLM_API_KEY_VALUE not in str(excinfo.value)


# --- subset parameter_names raise typed ConfigError ---------------------------


def test_subset_parameter_names_raise_typed_missing():
    # A provider fetching only a subset of the ARCHITECTURE.md §2.6 worker surface
    ssm = FakeSSM({GITHUB_TOKEN: GITHUB_TOKEN_VALUE})
    provider = ConfigProvider(
        ssm.get_parameters, clock=FakeClock(), parameter_names=(GITHUB_TOKEN,)
    )
    with pytest.raises(ConfigError) as excinfo:
        provider.get()
    assert excinfo.value.field == "glm_api_key"
    assert excinfo.value.reason == "missing"


def test_parameter_surface_excludes_webhook_secret():
    # ARCHITECTURE.md §2.6: the webhook secret is ingress-only IAM — the
    # worker's batched GetParameters must never request it (one unauthorized
    # name denies the whole batch).
    assert WEBHOOK_SECRET not in PARAMETER_NAMES
    assert WEBHOOK_SECRET not in _FIELD_BY_NAME


# --- accessor edge cases --------------------------------------------------------


def test_whitespace_only_value_typed_empty():
    values = _values()
    values[GITHUB_TOKEN] = "   "
    _rejected(_provider(FakeSSM(values), FakeClock()), "github_token", "empty")


def test_non_string_value_typed_empty_without_leak():
    # Non-string SSM value: fail closed as "empty", leaking nothing of the value.
    values = _values()
    values[GITHUB_TOKEN] = 12345
    provider = _provider(FakeSSM(values), FakeClock())
    with pytest.raises(ConfigError) as excinfo:
        provider.get()
    assert excinfo.value.field == "github_token"
    assert excinfo.value.reason == "empty"
    assert "12345" not in str(excinfo.value)


def test_access_exactly_at_ttl_refetches():
    # Access exactly at the TTL boundary refetches (expiry is >=).
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)

    provider.get()
    clock.advance(TTL_SECONDS)
    provider.get()

    assert len(ssm.calls) == 2


# --- TTL refresh failure: serve stale last-good config --------------------


def test_ttl_refresh_failure_serves_last_good_cached_config():
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    first = provider.get()

    clock.advance(TTL_SECONDS + 1)
    ssm.fail = True
    stale = provider.get()

    assert stale is first
    assert len(ssm.calls) == 2
    # Timestamp was not advanced: a later get retries the refresh.
    ssm.fail = False
    ssm.values[GLM_MODEL] = "glm-5.3-flash-rotated"
    fresh = provider.get()
    assert fresh.glm_model == "glm-5.3-flash-rotated"
    assert len(ssm.calls) == 3


def test_ttl_refresh_config_error_serves_last_good_cached_config():
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    first = provider.get()

    clock.advance(TTL_SECONDS + 1)
    ssm.values[GLM_ENDPOINT] = "http://llm.example.com/v1"
    assert provider.get() is first


def test_ttl_refresh_provider_error_wrapped_served_stale_and_logged(caplog):
    """A botocore-style provider failure (not OSError) is wrapped, still
    serves stale, and emits a warning with safe fields only."""
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    first = provider.get()

    clock.advance(TTL_SECONDS + 1)
    ssm.fail_with = RuntimeError(f"provider failed for {GLM_API_KEY_VALUE}")
    with caplog.at_level(logging.WARNING, logger="common.config"):
        stale = provider.get()

    assert stale is first
    records = [r for r in caplog.records if r.name == "common.config"]
    assert len(records) == 1
    assert records[0].status == "config_stale"
    assert records[0].error_class == "config_fetch_RuntimeError"
    assert GLM_API_KEY_VALUE not in records[0].getMessage()
    assert GLM_API_KEY_VALUE not in str(records[0].__dict__)


def test_ttl_refresh_config_error_logs_warning(caplog):
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    first = provider.get()

    clock.advance(TTL_SECONDS + 1)
    ssm.values[GLM_ENDPOINT] = "http://llm.example.com/v1"
    with caplog.at_level(logging.WARNING, logger="common.config"):
        stale = provider.get()

    assert stale is first
    (record,) = [r for r in caplog.records if r.name == "common.config"]
    assert record.status == "config_stale"
    assert record.error_class == "config_glm_endpoint_bad_scheme"


def test_ttl_refresh_unexpected_fetch_bug_propagates():
    """Programming/response-shape faults are never swallowed as stale."""
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    provider.get()

    clock.advance(TTL_SECONDS + 1)
    ssm.fail_with = AttributeError("changed response shape")
    with pytest.raises(AttributeError):
        provider.get()


def test_provider_error_is_typed_fetch_error_on_cold_start():
    ssm = FakeSSM(_values())
    ssm.fail_with = RuntimeError("provider down")
    with pytest.raises(ConfigFetchError) as excinfo:
        _provider(ssm, FakeClock()).get()
    assert excinfo.value.error_class == "RuntimeError"
    assert GLM_API_KEY_VALUE not in str(excinfo.value)


@pytest.mark.parametrize("method", ["invalidate", "bust"])
def test_invalidate_clears_cache_so_refresh_failure_propagates(method):
    """Explicit 401 cache-bust must not fall back to the rejected config."""
    ssm = FakeSSM(_values())
    clock = FakeClock()
    provider = _provider(ssm, clock)
    provider.get()

    getattr(provider, method)()
    ssm.fail = True
    with pytest.raises(OSError):
        provider.get()
