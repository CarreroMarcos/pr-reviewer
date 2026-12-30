"""T026: ingress gating unit tests (ARCHITECTURE.md §2.1; US1.AC4;
FR-006–FR-008).

Full-string constant-time HMAC compare, body >1 MiB → 413 pre-decode,
event-type gate, action allow-list incl. `reopened` / draft skip → 200
discard, processed-GUID → 200 no-op, schema-invalid body → 200, SQS
failure → 500 without marking.
"""

import base64
import json

import pytest

import ingress_handler
import ingress_handler as ingress_module
from ingress_handler import (
    MAX_BODY_BYTES,
    build_envelope_body,
    get_header,
    get_webhook_secret,
    handler,
    normalize_body,
    reset_client_cache,
    reset_secret_cache,
    verify_signature,
)

FIXED_SECRET = "unit-test-secret-not-a-credential"  # noqa: S105 (dummy fixture)


@pytest.fixture(autouse=True)
def _reset_warm_caches():
    """Keep production-path client/secret caches test-local."""
    reset_secret_cache()
    reset_client_cache()
    yield
    reset_secret_cache()
    reset_client_cache()


GUID_NEW = "11111111-1111-4111-8111-111111111111"
GUID_SEEN = "22222222-2222-4222-8222-222222222222"

HEAD_SHA = "aa" * 20
BASE_SHA = "bb" * 20


def sign(raw):
    import hashlib
    import hmac

    return "sha256=" + hmac.new(FIXED_SECRET.encode(), raw, hashlib.sha256).hexdigest()


def make_payload(action="opened", draft=False):
    return {
        "action": action,
        "number": 7,
        "pull_request": {
            "base": {"sha": BASE_SHA},
            "draft": draft,
            "head": {"sha": HEAD_SHA},
            "number": 7,
        },
        "repository": {"full_name": "octo-org/hello-world"},
        "sender": {"login": "octocat"},
    }


def raw_of(payload):
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


def make_event(raw, signature, event_type="pull_request", delivery=GUID_NEW, headers_extra=None):
    headers = {
        "X-Hub-Signature-256": signature,
        "X-GitHub-Event": event_type,
        "X-GitHub-Delivery": delivery,
    }
    if headers_extra:
        headers.update(headers_extra)
    return {"headers": headers, "body": raw.decode("utf-8"), "isBase64Encoded": False}


class FakeTable:
    def __init__(self, seed=None):
        self.items = dict(seed or {})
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
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def send_message(self, QueueUrl, MessageBody):  # noqa: N803 (boto3 shape)
        self.calls.append({"QueueUrl": QueueUrl, "MessageBody": MessageBody})
        if self.fail:
            raise RuntimeError("sqs unavailable")
        return {"MessageId": "fake-id"}


def invoke(event, table=None, sqs=None):
    table = FakeTable() if table is None else table
    sqs = FakeSQS() if sqs is None else sqs
    response = handler(event, None, _table=table, _sqs=sqs, _secret=FIXED_SECRET)
    return response, table, sqs


# --- HMAC: full-string constant-time compare --------------------------------


def test_valid_signature_verifies():
    raw = raw_of(make_payload())
    assert verify_signature(FIXED_SECRET, raw, sign(raw)) is True


def _tampered_suffix(raw, good):
    return good[:-1] + ("0" if good[-1] != "0" else "1")


def _all_zero_hex(raw, good):
    return "sha256=" + "0" * 64


def _truncated(raw, good):
    return good[:20]


def _missing(raw, good):
    return None


def _malformed_prefix(raw, good):
    return "md5=" + "0" * 32


def _uppercase(raw, good):
    return good.upper()


def _non_string_int(raw, good):
    return 12345


def _non_string_list(raw, good):
    return ["sha256=" + "0" * 64]


def _empty_hex(raw, good):
    return "sha256="


def _whitespace_padded(raw, good):
    return " " + good + " "


@pytest.mark.parametrize(
    "forge",
    [
        _tampered_suffix,
        _all_zero_hex,
        _truncated,
        _missing,
        _malformed_prefix,
        _uppercase,
        _non_string_int,
        _non_string_list,
        _empty_hex,
        _whitespace_padded,
    ],
)
def test_malformed_or_wrong_signature_rejected(forge):
    raw = raw_of(make_payload())
    assert verify_signature(FIXED_SECRET, raw, forge(raw, sign(raw))) is False


def test_compare_digest_called_with_full_strings(monkeypatch):
    """Pin the mechanism: one `compare_digest` call over the complete strings."""
    seen = []
    real = ingress_handler.hmac.compare_digest

    def spy(first, second):
        seen.append((first, second))
        return real(first, second)

    monkeypatch.setattr(ingress_handler.hmac, "compare_digest", spy)
    raw = raw_of(make_payload())
    expected = sign(raw)
    assert verify_signature(FIXED_SECRET, raw, expected) is True
    assert len(seen) == 1
    assert seen[0] == (expected, expected)


def test_wrong_secret_rejected_end_to_end():
    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw))
    response, _, sqs = invoke(event, sqs=FakeSQS())
    # Signed with FIXED_SECRET but handler uses another secret → 401.
    other = handler(event, None, _table=FakeTable(), _sqs=FakeSQS(), _secret="other")  # noqa: S106 (dummy fixture)
    assert other == {"statusCode": 401, "body": ""}
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


# --- hostile envelope shapes discard with 200, never raise ---------------------


def _disposition_event_bad_signature():
    raw = raw_of(make_payload())
    return make_event(raw, "sha256=" + "0" * 64)


def _disposition_event_accepted():
    raw = raw_of(make_payload())
    return make_event(raw, sign(raw))


def _disposition_event_oversized():
    return make_event(b"x" * (MAX_BODY_BYTES + 1), "sha256=" + "0" * 64)


def _disposition_event_non_pr():
    raw = raw_of(make_payload())
    return make_event(raw, sign(raw), event_type="ping")


def _disposition_event_duplicate():
    raw = raw_of(make_payload())
    return make_event(raw, sign(raw), delivery=GUID_SEEN)


def _disposition_event_undecodable_body():
    event = make_event(b"!!!-not-base64-!!!", "sha256=" + "0" * 64)
    event["isBase64Encoded"] = True
    return event


def _disposition_event_missing_auth_headers():
    event = _disposition_event_bad_signature()
    del event["headers"]["X-Hub-Signature-256"]
    return event


@pytest.mark.parametrize(
    ("event_builder", "seed_guid", "sqs_fail", "expected"),
    [
        (_disposition_event_bad_signature, None, False, (401, "rejected", "bad_signature")),
        (_disposition_event_accepted, None, False, (202, "allowed", "enqueued")),
        (_disposition_event_oversized, None, False, (413, "rejected", "body_too_large")),
        (_disposition_event_non_pr, None, False, (200, "discarded", "non_pr_event")),
        (_disposition_event_duplicate, GUID_SEEN, False, (200, "discarded", "duplicate_delivery")),
        (_disposition_event_undecodable_body, None, False, (401, "rejected", "undecodable_body")),
        (
            _disposition_event_missing_auth_headers,
            None,
            False,
            (401, "rejected", "missing_auth_headers"),
        ),
        (_disposition_event_accepted, None, True, (500, "error", "dispatch_failed")),
    ],
)
def test_every_disposition_logs_one_structured_status_line(
    capsys, event_builder, seed_guid, sqs_fail, expected
):
    """Every ingress disposition emits exactly one structured
    status line (`statusCode` + `decision` + `reason` via `common.logs`), so
    the 401-spike alarm's filter { $.statusCode = 401 } has signal to match
    and gate decisions are queryable."""
    seed = None
    if seed_guid is not None:
        seed = {f"delivery:{seed_guid}": {"pk": f"delivery:{seed_guid}", "ttl": 123}}
    response = handler(
        event_builder(),
        None,
        _table=FakeTable(seed=seed),
        _sqs=FakeSQS(fail=sqs_fail),
        _secret=FIXED_SECRET,
    )
    assert response == {"statusCode": expected[0], "body": ""}
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines == [{"statusCode": expected[0], "decision": expected[1], "reason": expected[2]}]
    assert all(isinstance(line["statusCode"], int) for line in lines)


# --- 413 pre-decode ----------------------------------------------------------


def test_body_over_1mib_rejected_pre_decode():
    assert MAX_BODY_BYTES == 1_048_576
    raw = b"x" * (MAX_BODY_BYTES + 1)
    event = make_event(raw, "sha256=" + "0" * 64)
    table, sqs = FakeTable(), FakeSQS()
    response = handler(event, None, _table=table, _sqs=sqs, _secret=FIXED_SECRET)
    assert response == {"statusCode": 413, "body": ""}
    assert table.get_calls == []  # rejected before any state touch
    assert table.put_calls == []
    assert sqs.calls == []


def test_base64_encoded_oversized_wire_rejected_pre_decode():
    wire = base64.b64encode(b"y" * 64).decode() * 20_000  # >> 1 MiB on the wire
    assert len(wire.encode()) > MAX_BODY_BYTES
    event = {
        "headers": {
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": GUID_NEW,
        },
        "body": wire,
        "isBase64Encoded": True,
    }
    table, sqs = FakeTable(), FakeSQS()
    response = handler(event, None, _table=table, _sqs=sqs, _secret=FIXED_SECRET)
    assert response == {"statusCode": 413, "body": ""}
    assert table.get_calls == []
    assert sqs.calls == []


def test_content_length_gate_rejects_before_body():
    raw = b"z" * 16
    event = make_event(raw, sign(raw), headers_extra={"Content-Length": str(MAX_BODY_BYTES + 1)})
    table, sqs = FakeTable(), FakeSQS()
    response = handler(event, None, _table=table, _sqs=sqs, _secret=FIXED_SECRET)
    assert response == {"statusCode": 413, "body": ""}
    assert table.get_calls == []
    assert sqs.calls == []


# --- event-type gate ---------------------------------------------------------


def test_non_pull_request_event_discarded():
    raw = raw_of({"action": "opened"})
    event = make_event(raw, sign(raw), event_type="ping")
    response, table, sqs = invoke(event)
    assert response == {"statusCode": 200, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


def test_event_header_lookup_is_case_insensitive():
    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw))
    event["headers"] = {k.lower(): v for k, v in event["headers"].items()}
    response, _, sqs = invoke(event)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


# --- action filter (FR-008, D1) ----------------------------------------------


def test_disallowed_actions_discarded():
    for action in ("labeled", "closed", "edited", "assigned", "review_requested"):
        raw = raw_of(make_payload(action=action))
        event = make_event(raw, sign(raw))
        response, table, sqs = invoke(event)
        assert response == {"statusCode": 200, "body": ""}, action
        assert sqs.calls == [], action
        assert table.put_calls == [], action


def test_reopened_accepted_d1():
    raw = raw_of(make_payload(action="reopened"))
    event = make_event(raw, sign(raw))
    response, _, sqs = invoke(event)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


def test_draft_pr_skipped():
    raw = raw_of(make_payload(action="opened", draft=True))
    event = make_event(raw, sign(raw))
    response, table, sqs = invoke(event)
    assert response == {"statusCode": 200, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


# --- dedup / schema / SQS failure -------------------------------------------


def test_unparseable_body_discarded():
    raw = b"{not json"
    event = make_event(raw, sign(raw))
    response, table, sqs = invoke(event)
    assert response == {"statusCode": 200, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


def test_schema_invalid_body_discarded():
    raw = raw_of({"action": "opened"})  # missing every envelope field
    event = make_event(raw, sign(raw))
    response, table, sqs = invoke(event)
    assert response == {"statusCode": 200, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


# --- hostile envelope shapes discard with 200, never raise ---------------------


def _signed_hostile_event(payload):
    """Sign the exact hostile bytes: HMAC-valid but schema-hostile delivery."""
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return make_event(raw, sign(raw))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("action",), ["opened"]),
        (("repository",), "evil-string"),
        (("sender",), "octocat"),
        (("pull_request", "head"), HEAD_SHA),
        (("pull_request", "base"), [BASE_SHA]),
    ],
)
def test_hostile_envelope_shapes_discarded(path, value):
    # An HMAC-valid payload with a hostile shape at `path` → 200 discard.
    payload = make_payload()
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    table, sqs = FakeTable(), FakeSQS()
    response = handler(
        _signed_hostile_event(payload), None, _table=table, _sqs=sqs, _secret=FIXED_SECRET
    )
    assert response == {"statusCode": 200, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


# --- header handling ---------------------------------------------------


def test_get_header_rejects_non_dict_headers():
    # A non-dict headers shape — lookup yields nothing
    assert get_header(["X-GitHub-Event"], "x-github-event") is None
    assert get_header(None, "x-github-event") is None


def test_get_header_rejects_non_string_value():
    # A numeric header value — lookup yields nothing (→ 401 downstream)
    assert get_header({"X-GitHub-Event": 123}, "x-github-event") is None


def test_bytes_secret_verifies():
    # A bytes webhook secret — the bytes path verifies a matching signature
    import hashlib
    import hmac as hmac_module

    raw = raw_of(make_payload())
    expected = "sha256=" + hmac_module.new(b"bytes-key", raw, hashlib.sha256).hexdigest()
    assert verify_signature(b"bytes-key", raw, expected) is True
    assert verify_signature(b"other-key", raw, expected) is False


# --- body normalization ------------------------------------------------


def test_non_string_body_treated_as_empty():
    # A non-string wire body — normalization yields empty bytes (→ 401, never crash)
    assert normalize_body({"body": 12345, "headers": {}}) == b""


def test_non_numeric_content_length_ignored():
    # Garbage Content-Length with a valid signed delivery
    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw), headers_extra={"Content-Length": "not-a-number"})
    response, _, sqs = invoke(event)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


def test_content_length_within_bound_proceeds():
    # An honest Content-Length under the cap — the delivery proceeds
    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw), headers_extra={"Content-Length": str(len(raw))})
    response, _, sqs = invoke(event)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


def test_valid_base64_body_accepted():
    # A base64-flagged delivery of valid signed bytes — 202 with one enqueue
    import base64 as base64_module

    raw = raw_of(make_payload())
    event = make_event(raw, sign(raw))
    event["body"] = base64_module.b64encode(raw).decode()
    event["isBase64Encoded"] = True
    response, table, sqs = invoke(event)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1
    assert f"delivery:{GUID_NEW}" in table.items


def test_invalid_base64_body_rejected_as_unauthenticated():
    # Undecodable wire bytes — authenticity is unestablishable → 401, nothing touched
    event = make_event(b"!!!-not-base64-!!!", "sha256=" + "0" * 64)
    event["isBase64Encoded"] = True
    table, sqs = FakeTable(), FakeSQS()
    response = handler(event, None, _table=table, _sqs=sqs, _secret=FIXED_SECRET)
    assert response == {"statusCode": 401, "body": ""}
    assert table.get_calls == []
    assert sqs.calls == []


# --- envelope-body extraction ------------------------------------------


def test_non_object_payload_yields_no_envelope():
    # Non-dict payload shapes — no envelope (→ 200 downstream)
    assert build_envelope_body(["opened"], GUID_NEW) is None
    assert build_envelope_body("opened", GUID_NEW) is None
    assert build_envelope_body(None, GUID_NEW) is None


def test_envelope_invalid_payload_yields_no_envelope():
    # A well-shaped dict that fails envelope validation (no repository)
    # Then no envelope (→ 200 downstream)
    payload = make_payload()
    del payload["repository"]
    assert build_envelope_body(payload, GUID_NEW) is None


# --- secret cache (cold fetch, warm hit, TTL, reset) -------------------


class FakeSecretSSM:
    """Singular `get_parameter` double counting fetches."""

    def __init__(self, secret):
        self.secret = secret
        self.calls = []

    def get_parameter(self, Name, WithDecryption=False):  # noqa: N803 (boto3 shape)
        self.calls.append({"Name": Name, "WithDecryption": WithDecryption})
        return {"Parameter": {"Value": self.secret}}


def test_webhook_secret_cached_warm_within_ttl():
    # A cold fetch at t0 — access inside 30 minutes reuses it without refetch
    reset_secret_cache()
    try:
        ssm = FakeSecretSSM(FIXED_SECRET)
        assert get_webhook_secret(ssm, now=1_000_000.0) == FIXED_SECRET
        assert get_webhook_secret(ssm, now=1_000_000.0 + 29 * 60) == FIXED_SECRET
        assert len(ssm.calls) == 1
    finally:
        reset_secret_cache()


def test_webhook_secret_refetched_at_ttl_boundary():
    # A cold fetch at t0 — access exactly at the TTL refetches (expiry is >=)
    reset_secret_cache()
    try:
        ssm = FakeSecretSSM(FIXED_SECRET)
        assert get_webhook_secret(ssm, now=1_000_000.0) == FIXED_SECRET
        assert get_webhook_secret(ssm, now=1_000_000.0 + 30 * 60) == FIXED_SECRET
        assert len(ssm.calls) == 2
    finally:
        reset_secret_cache()


def test_reset_secret_cache_drops_warm_value():
    # A warm cache — reset forces the next access to fetch again
    reset_secret_cache()
    try:
        ssm = FakeSecretSSM(FIXED_SECRET)
        get_webhook_secret(ssm, now=1_000_000.0)
        reset_secret_cache()
        get_webhook_secret(ssm, now=1_000_000.0 + 1)
        assert len(ssm.calls) == 2
    finally:
        reset_secret_cache()


# --- downstream failure mapping ----------------------------------------


class ExplodingSSM:
    def get_parameter(self, Name, WithDecryption=False):  # noqa: N803 (boto3 shape)
        raise RuntimeError("ssm unavailable")


def test_ssm_failure_returns_500():
    # An SSM outage during secret hydration — 500, nothing enqueued or marked
    raw = raw_of(make_payload())
    table, sqs = FakeTable(), FakeSQS()
    response = handler(
        make_event(raw, sign(raw)), None, _ssm=ExplodingSSM(), _table=table, _sqs=sqs
    )
    assert response == {"statusCode": 500, "body": ""}
    assert sqs.calls == []
    assert table.put_calls == []


class ExplodingTable(FakeTable):
    def __init__(self, fail_get=False, fail_put=False):
        super().__init__()
        self.fail_get = fail_get
        self.fail_put = fail_put

    def get_item(self, Key):  # noqa: N803 (boto3 shape)
        if self.fail_get:
            raise RuntimeError("dynamodb unavailable")
        return super().get_item(Key)

    def put_item(self, Item):  # noqa: N803 (boto3 shape)
        if self.fail_put:
            raise RuntimeError("dynamodb unavailable")
        return super().put_item(Item)


def test_dedup_read_failure_returns_500():
    # A DynamoDB outage on the dedup read — 500, nothing enqueued
    raw = raw_of(make_payload())
    table, sqs = ExplodingTable(fail_get=True), FakeSQS()
    response = handler(
        make_event(raw, sign(raw)), None, _table=table, _sqs=sqs, _secret=FIXED_SECRET
    )
    assert response == {"statusCode": 500, "body": ""}
    assert sqs.calls == []


def test_mark_processed_failure_returns_500():
    # Enqueue succeeded but the mark fails — 500 (delivery retries later)
    raw = raw_of(make_payload())
    table, sqs = ExplodingTable(fail_put=True), FakeSQS()
    response = handler(
        make_event(raw, sign(raw)), None, _table=table, _sqs=sqs, _secret=FIXED_SECRET
    )
    assert response == {"statusCode": 500, "body": ""}
    assert len(sqs.calls) == 1
    assert f"delivery:{GUID_NEW}" not in table.items


# --- production wiring (zero-injection path, boto3 doubled) ------------


def _production_wiring(monkeypatch, secret=FIXED_SECRET, fail_ssm=False):
    """Double the boto3 module surface the handler's lazy wiring touches."""
    import boto3

    ssm = FakeSecretSSM(secret)
    table, sqs = FakeTable(), FakeSQS()

    def fake_client(service, *args, **kwargs):
        if fail_ssm and service == "ssm":
            raise RuntimeError("ssm unavailable")
        assert service in ("ssm", "sqs"), service
        return ssm if service == "ssm" else sqs

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            assert name
            return table

    monkeypatch.setattr(boto3, "client", fake_client)
    monkeypatch.setattr(boto3, "resource", lambda service, *a, **k: FakeResource())
    return ssm, table, sqs


def test_production_wiring_accepts_signed_delivery(monkeypatch):
    # Zero injections (the deployed path) — SSM→HMAC→dedup→SQS→mark yields 202
    reset_secret_cache()
    try:
        ssm, table, sqs = _production_wiring(monkeypatch)
        raw = raw_of(make_payload())
        response = ingress_module.handler(make_event(raw, sign(raw)), None)
        assert response == {"statusCode": 202, "body": ""}
        assert len(ssm.calls) == 1
        assert len(sqs.calls) == 1
        assert f"delivery:{GUID_NEW}" in table.items
    finally:
        reset_secret_cache()


def test_production_ssm_outage_returns_500(monkeypatch):
    # Zero injections with SSM down — 500 before any state touch
    reset_secret_cache()
    try:
        _, table, sqs = _production_wiring(monkeypatch, fail_ssm=True)
        raw = raw_of(make_payload())
        response = ingress_module.handler(make_event(raw, sign(raw)), None)
        assert response == {"statusCode": 500, "body": ""}
        assert sqs.calls == []
        assert table.put_calls == []
    finally:
        reset_secret_cache()


def test_injected_table_with_doubled_sqs_client(monkeypatch):
    # An injected table but no SQS client — the lazy SQS wiring fills the gap → 202
    import boto3

    sqs = FakeSQS()
    monkeypatch.setattr(boto3, "client", lambda service, *a, **k: sqs)
    raw = raw_of(make_payload())
    response = handler(make_event(raw, sign(raw)), None, _table=FakeTable(), _secret=FIXED_SECRET)
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1


def test_injected_sqs_with_doubled_table_resource(monkeypatch):
    # An injected SQS client but no table — the lazy table wiring fills the gap → 202
    import boto3

    table = FakeTable()
    sqs = FakeSQS()

    class FakeResource:
        def Table(self, name):  # noqa: N803 (boto3 shape)
            assert name
            return table

    monkeypatch.setattr(boto3, "resource", lambda service, *a, **k: FakeResource())
    raw = raw_of(make_payload())
    response = handler(
        make_event(raw, sign(raw)), None, _table=None, _sqs=sqs, _secret=FIXED_SECRET
    )
    assert response == {"statusCode": 202, "body": ""}
    assert len(sqs.calls) == 1
    assert f"delivery:{GUID_NEW}" in table.items
