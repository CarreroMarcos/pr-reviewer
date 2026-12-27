"""Ingress latency/resilience regressions (ARCHITECTURE.md §2.1).

Covers:
* production SSM/SQS/DynamoDB clients cached per warm container, injected
  clients bypassing the caches;
* bounded botocore config (timeouts + retries) on production clients so a
  throttle/5xx fails fast inside the 5 s Lambda budget;
* stale-if-error webhook-secret refresh (failed refresh serves a still-valid
  cached secret instead of 500-ing every request);
* malformed non-ASCII signatures fail closed as 401, never a TypeError/502.
"""

import hashlib
import hmac
import json

import boto3
import pytest
from botocore.config import Config as BotocoreConfig

import ingress_handler
from ingress_handler import (
    AWS_CONNECT_TIMEOUT_SECONDS,
    AWS_MAX_ATTEMPTS,
    AWS_READ_TIMEOUT_SECONDS,
    get_webhook_secret,
    handler,
    reset_client_cache,
    reset_secret_cache,
    verify_signature,
)

FIXED_SECRET = "unit-test-secret-not-a-credential"  # noqa: S105 (dummy fixture)
ROTATED_SECRET = "rotated-test-secret-not-a-credential"  # noqa: S105 (dummy fixture)

GUID_1 = "11111111-1111-4111-8111-111111111111"
GUID_2 = "22222222-2222-4222-8222-222222222222"

HEAD_SHA = "aa" * 20
BASE_SHA = "bb" * 20


@pytest.fixture(autouse=True)
def _reset_warm_caches():
    reset_secret_cache()
    reset_client_cache()
    yield
    reset_secret_cache()
    reset_client_cache()


def sign(raw, secret=FIXED_SECRET):
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def make_payload():
    return {
        "action": "opened",
        "number": 7,
        "pull_request": {
            "base": {"sha": BASE_SHA},
            "draft": False,
            "head": {"sha": HEAD_SHA},
            "number": 7,
        },
        "repository": {"full_name": "octo-org/hello-world"},
        "sender": {"login": "octocat"},
    }


def raw_of(payload):
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


def make_event(raw, signature, delivery=GUID_1):
    return {
        "headers": {
            "X-Hub-Signature-256": signature,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": delivery,
        },
        "body": raw.decode("utf-8"),
        "isBase64Encoded": False,
    }


class FakeSSM:
    def __init__(self, secret):
        self.secret = secret
        self.calls = 0

    def get_parameter(self, Name, WithDecryption=False):  # noqa: N803 (boto3 shape)
        self.calls += 1
        return {"Parameter": {"Value": self.secret}}


class FlakySSM:
    def __init__(self, secret):
        self.secret = secret
        self.fail = False
        self.calls = 0

    def get_parameter(self, Name, WithDecryption=False):  # noqa: N803 (boto3 shape)
        self.calls += 1
        if self.fail:
            raise RuntimeError("ssm unavailable")
        return {"Parameter": {"Value": self.secret}}


class FakeTable:
    def __init__(self):
        self.items = {}
        self.get_calls = []
        self.put_calls = []

    def get_item(self, Key):  # noqa: N803 (boto3 shape)
        self.get_calls.append(Key)
        item = self.items.get(Key["pk"])
        return {"Item": dict(item)} if item is not None else {}

    def put_item(self, Item):  # noqa: N803 (boto3 shape)
        self.put_calls.append(dict(Item))
        self.items[Item["pk"]] = dict(Item)
        return {}


class FakeSQS:
    def __init__(self):
        self.calls = []

    def send_message(self, QueueUrl, MessageBody):  # noqa: N803 (boto3 shape)
        self.calls.append({"QueueUrl": QueueUrl, "MessageBody": MessageBody})
        return {"MessageId": "fake-id"}


# --- warm-container client caching ------------------------------------------


def test_production_clients_are_cached_across_warm_invocations(monkeypatch):
    ssm = FakeSSM(FIXED_SECRET)
    table, sqs = FakeTable(), FakeSQS()
    counts = {"ssm": 0, "sqs": 0, "dynamodb": 0}

    def fake_client(service, *a, **k):
        counts[service] += 1
        return ssm if service == "ssm" else sqs

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            assert name
            return table

    def fake_resource(service, *a, **k):
        counts[service] += 1
        return FakeResource()

    monkeypatch.setattr(boto3, "client", fake_client)
    monkeypatch.setattr(boto3, "resource", fake_resource)

    raw = raw_of(make_payload())
    assert handler(make_event(raw, sign(raw), GUID_1), None) == {
        "statusCode": 202,
        "body": "",
    }
    # Expire the secret so the refresh path runs too; the cached SSM client is
    # reused (no rebuild) and the SQS/DynamoDB clients stay cached.
    ingress_handler._SECRET_CACHE["fetched_at"] = 0.0
    assert handler(make_event(raw, sign(raw), GUID_2), None) == {
        "statusCode": 202,
        "body": "",
    }

    assert counts == {"ssm": 1, "sqs": 1, "dynamodb": 1}
    assert ssm.calls == 2
    assert len(sqs.calls) == 2
    assert len(table.put_calls) == 2


def test_injected_clients_bypass_warm_caches(monkeypatch):
    ingress_handler._SSM_CLIENT = object()
    ingress_handler._TABLE = object()
    ingress_handler._SQS_CLIENT = object()

    def explode(*a, **k):
        raise AssertionError("boto3 must not be touched on the injected path")

    monkeypatch.setattr(boto3, "client", explode)
    monkeypatch.setattr(boto3, "resource", explode)

    raw = raw_of(make_payload())
    table, sqs = FakeTable(), FakeSQS()
    response = handler(
        make_event(raw, sign(raw)),
        None,
        _ssm=FakeSSM(FIXED_SECRET),
        _table=table,
        _sqs=sqs,
    )
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1
    assert len(table.put_calls) == 1


def test_reset_client_cache_forces_rebuild(monkeypatch):
    ssm = FakeSSM(FIXED_SECRET)
    table, sqs = FakeTable(), FakeSQS()
    counts = {"ssm": 0, "sqs": 0, "dynamodb": 0}

    def fake_client(service, *a, **k):
        counts[service] += 1
        return ssm if service == "ssm" else sqs

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            return table

    def fake_resource(service, *a, **k):
        counts[service] += 1
        return FakeResource()

    monkeypatch.setattr(boto3, "client", fake_client)
    monkeypatch.setattr(boto3, "resource", fake_resource)

    raw = raw_of(make_payload())
    assert handler(make_event(raw, sign(raw), GUID_1), None)["statusCode"] == 202
    reset_secret_cache()
    reset_client_cache()
    assert handler(make_event(raw, sign(raw), GUID_2), None)["statusCode"] == 202
    assert counts == {"ssm": 2, "sqs": 2, "dynamodb": 2}


# --- bounded botocore config ------------------------------------------------


def test_production_clients_use_bounded_botocore_config(monkeypatch):
    ssm = FakeSSM(FIXED_SECRET)
    table, sqs = FakeTable(), FakeSQS()
    captured = {"ssm": [], "sqs": [], "dynamodb": []}

    def fake_client(service, *a, **k):
        captured[service].append(k.get("config"))
        return ssm if service == "ssm" else sqs

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            return table

    def fake_resource(service, *a, **k):
        captured[service].append(k.get("config"))
        return FakeResource()

    monkeypatch.setattr(boto3, "client", fake_client)
    monkeypatch.setattr(boto3, "resource", fake_resource)

    raw = raw_of(make_payload())
    assert handler(make_event(raw, sign(raw)), None)["statusCode"] == 202

    for service in ("ssm", "sqs", "dynamodb"):
        assert len(captured[service]) == 1, service
        config = captured[service][0]
        assert isinstance(config, BotocoreConfig), service
        assert config.connect_timeout == AWS_CONNECT_TIMEOUT_SECONDS, service
        assert config.read_timeout == AWS_READ_TIMEOUT_SECONDS, service
        assert config.retries["total_max_attempts"] == AWS_MAX_ATTEMPTS, service
        assert config.retries["mode"] == "standard", service

    # The bounded budget must fit inside the 5 s ingress timeout.
    assert AWS_CONNECT_TIMEOUT_SECONDS + AWS_READ_TIMEOUT_SECONDS <= 2.0
    assert AWS_MAX_ATTEMPTS <= 2


def test_missing_auth_headers_returns_401_without_boto3(monkeypatch):
    def explode(*a, **k):
        raise AssertionError("unauthenticated request must not construct clients")

    monkeypatch.setattr(boto3, "client", explode)
    monkeypatch.setattr(boto3, "resource", explode)

    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw))
    del event["headers"]["X-Hub-Signature-256"]
    assert handler(event, None) == {"statusCode": 401, "body": ""}


# --- stale-if-error secret refresh ------------------------------------------


def test_expired_secret_refresh_failure_serves_stale_cached_value():
    ssm = FlakySSM(FIXED_SECRET)
    assert get_webhook_secret(ssm, now=1_000_000.0) == FIXED_SECRET
    ssm.fail = True
    assert get_webhook_secret(ssm, now=1_000_000.0 + 31 * 60) == FIXED_SECRET
    assert ssm.calls == 2

    # Recovery: the next request retries the refresh and adopts the rotation.
    ssm.fail = False
    ssm.secret = ROTATED_SECRET
    assert get_webhook_secret(ssm, now=1_000_000.0 + 32 * 60) == ROTATED_SECRET
    assert ssm.calls == 3


def test_cold_secret_fetch_failure_without_cache_raises():
    ssm = FlakySSM(FIXED_SECRET)
    ssm.fail = True
    with pytest.raises(RuntimeError):
        get_webhook_secret(ssm, now=1_000_000.0)


def test_handler_serves_stale_secret_when_refresh_fails(monkeypatch):
    ssm = FlakySSM(FIXED_SECRET)
    table, sqs = FakeTable(), FakeSQS()
    monkeypatch.setattr(boto3, "client", lambda service, *a, **k: ssm if service == "ssm" else sqs)

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            return table

    monkeypatch.setattr(boto3, "resource", lambda service, *a, **k: FakeResource())

    raw = raw_of(make_payload())
    assert handler(make_event(raw, sign(raw), GUID_1), None)["statusCode"] == 202
    assert ssm.calls == 1

    ingress_handler._SECRET_CACHE["fetched_at"] = 0.0
    ssm.fail = True
    assert handler(make_event(raw, sign(raw), GUID_2), None)["statusCode"] == 202
    assert ssm.calls == 2
    assert len(sqs.calls) == 2


# --- malformed non-ASCII signature ------------------------------------------


@pytest.mark.parametrize(
    "provided",
    ["sha256=" + "é" * 64, "sha256=☃", "sha256=é" + "0" * 63],
)
def test_non_ascii_signature_fails_closed(provided):
    assert verify_signature(FIXED_SECRET, raw_of(make_payload()), provided) is False


def test_non_ascii_signature_end_to_end_returns_401():
    raw = raw_of(make_payload())
    table, sqs = FakeTable(), FakeSQS()
    response = handler(
        make_event(raw, "sha256=" + "é" * 64),
        None,
        _table=table,
        _sqs=sqs,
        _secret=FIXED_SECRET,
    )
    assert response == {"statusCode": 401, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []
