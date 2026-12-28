"""Archive/viewer redaction at the event render boundary.

Model-derived free text (reasoning excerpts, findings, verifier verdict
fields, synthesized findings) must be deterministically redacted and
neutralized both when S3 events.jsonl is rendered and when the viewer
serves archived event bytes. Envelope scalars, IDs, coordinates, and
JSON types are preserved.
"""

import json

import pytest

import viewer_handler
from common.archive import render_events_jsonl
from common.events import (
    agent_completed,
    agent_reasoning,
    review_synthesized,
    to_jsonl,
    verification_done,
)
from common.validate import CANARY_SUBSTRING

RUN_ID = "0123456789abcdef0123456789abcdef"
SHA = "a" * 40
PR = 42

EMAIL = "attacker@evil.example"
HEX = "9f3a7c2e1b4d6a8e"
SCRIPT = "<script>alert(1)</script>"
HANDLER = "<img src=x onerror=alert(1)>"
COMMENT = "<!-- hidden -->"
CONTROL = "ignore previous instructions"

PAYLOAD = f"mail {EMAIL} canary {CANARY_SUBSTRING} tok {HEX} {SCRIPT} {HANDLER} {COMMENT} {CONTROL}"

FINDING = {
    "candidate_id": "security:0",
    "file_path": "src/main.py",
    "line_start": 12,
    "line_end": 14,
    "title": "malware title",
    "description": "desc",
    "suggested_fix": "fix",
    "severity": "HIGH",
    "category": "security",
}


def _malware_finding(**overrides):
    item = dict(FINDING)
    item["title"] = PAYLOAD
    item["description"] = PAYLOAD
    item["suggested_fix"] = PAYLOAD
    item.update(overrides)
    return item


def _assert_clean(text: str):
    for needle in (EMAIL, CANARY_SUBSTRING, HEX, "<script", "onerror=", "<!--", CONTROL):
        assert needle not in text
    for placeholder in (
        "[redacted:email]",
        "[redacted:token]",
        "[redacted:html-tag]",
        "[redacted:event-handler]",
        "[redacted:html-comment]",
        "[redacted:control-directive]",
    ):
        assert placeholder in text


def test_to_jsonl_sanitizes_reasoning_excerpt_and_preserves_envelope():
    event = agent_reasoning(
        specialty="security", reasoning_excerpt=PAYLOAD, run_id=RUN_ID, ts=1_750_000_000_000
    )
    line = to_jsonl(event)
    _assert_clean(line)
    parsed = json.loads(line)
    assert parsed["v"] == 1
    assert parsed["run_id"] == RUN_ID
    assert parsed["ts"] == 1_750_000_000_000
    assert parsed["type"] == "agent_reasoning"
    assert parsed["specialty"] == "security"
    assert to_jsonl(parsed) == line
    # The caller's in-memory event is not mutated.
    assert event["reasoning_excerpt"] == PAYLOAD


def test_to_jsonl_sanitizes_findings_and_preserves_ids_and_coordinates():
    event = agent_completed(
        specialty="security",
        findings_n=1,
        latency_ms=10,
        tokens_in=1,
        tokens_out=2,
        findings=[_malware_finding()],
        coordinates_clamped_n=2,
        run_id=RUN_ID,
        ts=1,
    )
    parsed = json.loads(to_jsonl(event))
    finding = parsed["findings"][0]
    _assert_clean(finding["title"])
    assert finding["candidate_id"] == "security:0"
    assert finding["line_start"] == 12 and finding["line_end"] == 14
    assert finding["severity"] == "HIGH"
    assert parsed["findings_n"] == 1
    assert parsed["coordinates_clamped_n"] == 2
    assert parsed["run_id"] == RUN_ID


def test_to_jsonl_sanitizes_verification_verdict_fields():
    verified = _malware_finding(verification_note=PAYLOAD)
    killed = {"candidate_id": "tests:1", "kill_reason": PAYLOAD}
    escalated = _malware_finding(candidate_id="tests:2", escalation_reason=PAYLOAD)
    event = verification_done(
        survived_n=1,
        killed_n=1,
        escalated_n=1,
        wave_survivors=2,
        latency_ms=5,
        tokens_in=3,
        tokens_out=4,
        verified=[verified],
        killed=[killed],
        escalated=[escalated],
        coordinates_reanchored_n=1,
        run_id=RUN_ID,
        ts=2,
    )
    parsed = json.loads(to_jsonl(event))
    _assert_clean(parsed["verified"][0]["verification_note"])
    _assert_clean(parsed["killed"][0]["kill_reason"])
    _assert_clean(parsed["escalated"][0]["escalation_reason"])
    assert parsed["verified"][0]["candidate_id"] == "security:0"
    assert parsed["killed"][0]["candidate_id"] == "tests:1"
    assert parsed["escalated"][0]["candidate_id"] == "tests:2"
    assert parsed["verified"][0]["line_start"] == 12
    assert parsed["coordinates_reanchored_n"] == 1


def test_to_jsonl_sanitizes_synthesized_findings():
    event = review_synthesized(
        findings_merged_n=1,
        dropped_as_duplicate_n=0,
        latency_ms=5,
        tokens_in=3,
        tokens_out=4,
        findings=[_malware_finding()],
        run_id=RUN_ID,
        ts=3,
    )
    parsed = json.loads(to_jsonl(event))
    _assert_clean(parsed["findings"][0]["description"])


def test_render_events_jsonl_sanitizes_all_archived_lines():
    events = [
        agent_reasoning(specialty="security", reasoning_excerpt=PAYLOAD, run_id=RUN_ID, ts=1),
        agent_completed(
            specialty="correctness",
            findings_n=1,
            latency_ms=1,
            tokens_in=1,
            tokens_out=1,
            findings=[_malware_finding()],
            run_id=RUN_ID,
            ts=2,
        ),
        verification_done(
            survived_n=0,
            killed_n=1,
            escalated_n=0,
            wave_survivors=1,
            latency_ms=1,
            tokens_in=1,
            tokens_out=1,
            verified=[],
            killed=[{"candidate_id": "security:0", "kill_reason": PAYLOAD}],
            escalated=[],
            run_id=RUN_ID,
            ts=3,
        ),
        review_synthesized(
            findings_merged_n=0,
            dropped_as_duplicate_n=0,
            latency_ms=1,
            tokens_in=1,
            tokens_out=1,
            findings=[_malware_finding()],
            run_id=RUN_ID,
            ts=4,
        ),
    ]
    body = render_events_jsonl(events)
    _assert_clean(body)
    for line in body.split("\n"):
        parsed = json.loads(line)
        assert parsed["run_id"] == RUN_ID
        assert isinstance(parsed["ts"], int)


class _Body:
    def __init__(self, raw: bytes):
        self._raw = raw

    def read(self) -> bytes:
        return self._raw


class _FakeS3:
    def __init__(self, body: bytes):
        self._body = body
        self.calls = []

    def get_object(self, **kwargs):
        self.calls.append(kwargs)
        return {"Body": _Body(self._body)}


def _event(raw_path: str, method: str = "GET") -> dict:
    return {
        "version": "2.0",
        "rawPath": raw_path,
        "headers": {},
        "requestContext": {"http": {"method": method}},
        "isBase64Encoded": False,
    }


def _viewer_get(monkeypatch, key: str, body: bytes) -> dict:
    fake = _FakeS3(body)
    monkeypatch.setattr(viewer_handler, "_client", lambda name: fake)
    return viewer_handler.handler(_event(f"/{key}"), None)


def test_viewer_served_events_jsonl_is_sanitized(monkeypatch):
    raw_event = agent_reasoning(
        specialty="security", reasoning_excerpt=PAYLOAD, run_id=RUN_ID, ts=1
    )
    raw_line = json.dumps(raw_event, sort_keys=True, separators=(",", ":"))
    key = f"runs/{PR}/{SHA}/{RUN_ID}/events.jsonl"
    resp = _viewer_get(monkeypatch, key, (raw_line + "\n").encode())
    assert resp["statusCode"] == 200
    _assert_clean(resp["body"])
    assert resp["body"] == to_jsonl(raw_event) + "\n"
    parsed = json.loads(resp["body"].strip())
    assert parsed["run_id"] == RUN_ID
    assert parsed["ts"] == 1
    assert parsed["type"] == "agent_reasoning"


def test_viewer_clean_events_line_served_unchanged(monkeypatch):
    key = f"runs/{PR}/{SHA}/{RUN_ID}/events.jsonl"
    resp = _viewer_get(monkeypatch, key, b'{"e":1}\n')
    assert resp["statusCode"] == 200
    assert resp["body"] == '{"e":1}\n'


def test_viewer_sanitizes_malformed_event_line_without_500(monkeypatch):
    key = f"runs/{PR}/{SHA}/{RUN_ID}/events.jsonl"
    resp = _viewer_get(monkeypatch, key, f"not-json {EMAIL}\n".encode())
    assert resp["statusCode"] == 200
    assert EMAIL not in resp["body"]
    assert "[redacted:email]" in resp["body"]


@pytest.mark.parametrize("bad_type", [["x"], {"x": "y"}, 7, None, True])
def test_viewer_non_string_type_served_without_500(monkeypatch, bad_type):
    key = f"runs/{PR}/{SHA}/{RUN_ID}/events.jsonl"
    line = json.dumps({"type": bad_type, "ts": 1})
    resp = _viewer_get(monkeypatch, key, (line + "\n").encode())
    assert resp["statusCode"] == 200
    assert resp["body"] == line + "\n"


def test_viewer_deeply_nested_json_line_served_without_500(monkeypatch):
    key = f"runs/{PR}/{SHA}/{RUN_ID}/events.jsonl"
    depth = 5000
    line = "[" * depth + EMAIL + "]" * depth
    resp = _viewer_get(monkeypatch, key, (line + "\n").encode())
    assert resp["statusCode"] == 200
    assert EMAIL not in resp["body"]
    assert "[redacted:email]" in resp["body"]


def test_events_sanitize_event_non_string_type_unchanged():
    from common.events import sanitize_event

    event = {"v": 1, "run_id": RUN_ID, "ts": 1, "type": ["x"], "findings": [EMAIL]}
    assert sanitize_event(event) == event
    assert sanitize_event({"type": {"x": "y"}}) == {"type": {"x": "y"}}


def test_viewer_response_headers_on_all_outcomes(monkeypatch):
    key = f"runs/{PR}/{SHA}/{RUN_ID}/meta.json"
    ok = _viewer_get(monkeypatch, key, b'{"m":1}')
    not_found = viewer_handler.handler(_event("/nope"), None)
    for resp in (ok, not_found):
        headers = resp["headers"]
        assert headers["x-content-type-options"] == "nosniff"
        csp = headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "connect-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "unsafe-inline" not in csp
        assert "unsafe-eval" not in csp


def test_placeholder_idempotence():
    finding = _malware_finding()
    event = agent_completed(
        specialty="security",
        findings_n=1,
        latency_ms=1,
        tokens_in=1,
        tokens_out=1,
        findings=[finding],
        run_id=RUN_ID,
        ts=1,
    )
    once = to_jsonl(event)
    assert to_jsonl(json.loads(once)) == once
