"""T016: verifier-stage contract tests (ARCHITECTURE.md §5.1, D3;
closed-schema pin).

Policy (code-enforced — severity rides trusted candidate data, so both
rules are mechanically checkable): a `verified` item stands ONLY when
its `verification_note` opens with a backticked quote of an added/context
diff line, else it reroutes to `escalated`; NO HIGH-severity kill ever
stands — every HIGH kill reroutes to `escalated` regardless of quotes;
MEDIUM/LOW kills stand ONLY with a non-blank `kill_reason`, else reroute
to `escalated` — never a stage failure. Closed §6 Verifier Output schema: any field outside the
pinned properties, any unknown/duplicated/omitted `candidate_id` → the
stage fails (`verification_failed` event + `FanoutDegraded`, never
forwarded). The verifier re-anchors coordinates; the code counts moves
onto `verification_done.coordinates_reanchored_n`. The verifier leg
receives the diff ONLY inside its system template (`diff_text=""` on the
LLM callable — no duplicate user-message diff).
"""

import concurrent.futures
import json
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from common import fanout as fanout_mod
from common.config import MultiAgentConfig
from common.fanout import FanoutDegraded, run_verifier
from common.findings import TITLE_MAX_CHARS
from common.llm import LlmError, ReviewResult

V_PROMPT = "VPrompt-sentinel"
DIFF_TEXT = (
    "diff --git a/foo.py b/foo.py\n"
    "index 1234567..89abcde 100644\n"
    "--- a/foo.py\n"
    "+++ b/foo.py\n"
    "@@ -1,3 +1,4 @@\n"
    "-old_value = 1\n"
    "+new_value = 2\n"
    " context = 3\n"
)

API_KEY = "glm-test-key-not-a-credential"  # noqa: S105 (dummy fixture)
MODEL = "glm-5.3-flash"
ENDPOINT = "https://api.z.ai/v1/chat/completions"

REROUTE_MARKER = "rerouted by policy: kill lacked evidence citation"
UNVERIFIED_REROUTE_NOTE = "rerouted by policy: verification note cited no diff evidence"
# A verification note that OPENS with a backticked quote of an added diff
# content line (present in DIFF_TEXT) — passes the evidence gate.
VERIFIED_NOTE = "`new_value = 2` reproduces the failure"


def make_cfg(**overrides):
    params = {
        "multi_agent": 1,
        "multi_agent_phase0": 0,
        "fanout_concurrency": 3,
        "mutex_lease_ttl_s": 900,
        "reasoning_max_chars": 4000,
        "reasoning_effort": "low",
        "wave_wait_for_s": 300,
        "verifier_wait_for_s": 30,
        "synthesizer_wait_for_s": 180,
        "single_pass_wait_for_s": 240,
        "socket_read_timeout_s": 240,
        "budget_margin_s": 60,
    }
    params.update(overrides)
    return MultiAgentConfig(**params)


def candidate(cid="correctness:0", severity="HIGH", category="correctness", **overrides):
    finding = {
        "candidate_id": cid,
        "file_path": "a.py",
        "line_start": 10,
        "line_end": 12,
        "title": "Missing bound",
        "description": "d",
        "suggested_fix": "f",
        "severity": severity,
        "category": category,
    }
    finding.update(overrides)
    return finding


CANDIDATES = [
    candidate("correctness:0", severity="HIGH", category="correctness"),
    candidate("security:0", severity="MEDIUM", category="security"),
    candidate("tests:0", severity="LOW", category="tests"),
]


def verified_item(cid, **overrides):
    item = {
        "candidate_id": cid,
        "file_path": "a.py",
        "line_start": 10,
        "line_end": 12,
        "title": "Missing bound",
        "description": "d",
        "suggested_fix": "f",
        "severity": "HIGH",
        "category": "correctness",
        "verification_note": VERIFIED_NOTE,
    }
    item.update(overrides)
    return item


def ok_result(payload):
    return ReviewResult(
        content=json.dumps(payload),
        prompt_tokens=200,
        completion_tokens=100,
        total_tokens=300,
        reasoning_content=None,
    )


class ScriptedVerifierCall:
    """Single-leg stub: records the one call (kwargs + thread)."""

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = []

    def __call__(
        self,
        *,
        api_key,
        model,
        endpoint,
        system_prompt,
        diff_text,
        thinking_enabled=False,
        reasoning_effort="low",
        read_timeout_s=None,
        allowed_hosts=None,
        **kwargs,
    ):
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "diff_text": diff_text,
                "thinking_enabled": thinking_enabled,
                "reasoning_effort": reasoning_effort,
                "read_timeout_s": read_timeout_s,
                "thread": threading.get_ident(),
                "extra_kwargs": dict(kwargs),
            }
        )
        kind = self.behavior[0]
        if kind == "ok":
            return ok_result(self.behavior[1])
        if kind == "raw":
            return ReviewResult(
                content=self.behavior[1],
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                reasoning_content=None,
            )
        if kind == "sleep":
            time.sleep(self.behavior[1])
            return ok_result({"verified": [], "killed": [], "escalated": []})
        raise self.behavior[1]


def invoke(call, candidates=None, wave_survivors=3, cfg=None, run_id=None, **overrides):
    params = {
        "run_id": run_id or uuid.uuid4().hex,
        "cfg": cfg or make_cfg(),
        "api_key": API_KEY,
        "model": MODEL,
        "endpoint": ENDPOINT,
        "verifier_prompt": V_PROMPT,
        "candidates": [dict(c) for c in (candidates if candidates is not None else CANDIDATES)],
        "diff_text": DIFF_TEXT,
        "wave_survivors": wave_survivors,
        "review_fn": call,
        "events": [],
    }
    params.update(overrides)
    events = params["events"]
    return run_verifier(**params), events


def result_of(call, **kwargs):
    outcome, events = invoke(call, **kwargs)
    return outcome, events


def failed_events(events, type_name):
    return [e for e in events if e["type"] == type_name]


# --- policy: HIGH never killed -----------------------------------------------------


def test_verified_item_passes_through():
    escalated = verified_item("tests:0")
    del escalated["verification_note"]
    escalated["escalation_reason"] = "cannot reproduce offline"
    payload = {
        "verified": [verified_item("correctness:0")],
        "killed": [{"candidate_id": "security:0", "kill_reason": "no test covers it"}],
        "escalated": [escalated],
    }
    outcome, events = result_of(ScriptedVerifierCall(("ok", payload)))
    assert len(outcome["verified"]) == 1
    assert outcome["verified"][0]["verification_note"] == VERIFIED_NOTE
    assert len(outcome["killed"]) == 1
    assert len(outcome["escalated"]) == 1
    done = failed_events(events, "verification_done")
    assert len(done) == 1
    assert done[0]["survived_n"] == 1
    assert done[0]["killed_n"] == 1
    assert done[0]["escalated_n"] == 1
    assert done[0]["wave_survivors"] == 3


def test_unverifiable_high_killed_reroutes_to_escalated():
    payload = {
        "verified": [],
        "killed": [{"candidate_id": "correctness:0", "kill_reason": "cannot trigger"}],
        "escalated": [],
    }
    call = ScriptedVerifierCall(("ok", payload))
    outcome, events = result_of(call, candidates=[CANDIDATES[0]])
    assert outcome["killed"] == []
    assert len(outcome["escalated"]) == 1
    escalated = outcome["escalated"][0]
    assert escalated["severity"] == "HIGH"
    assert escalated["escalation_reason"] == "cannot trigger"
    assert (escalated["file_path"], escalated["line_start"], escalated["line_end"]) == (
        "a.py",
        10,
        12,
    )
    done = failed_events(events, "verification_done")[0]
    assert (done["survived_n"], done["killed_n"], done["escalated_n"]) == (0, 0, 1)


def test_high_kill_without_reason_escalates_with_marker():
    payload = {
        "verified": [],
        "killed": [{"candidate_id": "correctness:0", "kill_reason": ""}],
        "escalated": [],
    }
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["killed"] == []
    assert outcome["escalated"][0]["escalation_reason"] == REROUTE_MARKER


def test_high_kill_with_cited_diff_quote_still_reroutes_to_escalated():
    payload = {
        "verified": [],
        "killed": [
            {
                "candidate_id": "correctness:0",
                "kill_reason": "`new_value = 2` is a no-op",
            }
        ],
        "escalated": [],
    }
    outcome, events = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["killed"] == []
    assert len(outcome["escalated"]) == 1
    escalated = outcome["escalated"][0]
    assert escalated["severity"] == "HIGH"
    assert escalated["escalation_reason"] == "`new_value = 2` is a no-op"
    done = failed_events(events, "verification_done")[0]
    assert (done["survived_n"], done["killed_n"], done["escalated_n"]) == (0, 0, 1)


def test_high_kill_with_non_diff_backtick_reroutes():
    payload = {
        "verified": [],
        "killed": [
            {"candidate_id": "correctness:0", "kill_reason": "`unrelated quote` refutes it"}
        ],
        "escalated": [],
    }
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["killed"] == []
    assert len(outcome["escalated"]) == 1
    assert outcome["escalated"][0]["escalation_reason"] == "`unrelated quote` refutes it"


# --- policy: verified items need a cited diff quote ---------------------------------


def test_verified_without_diff_quote_reroutes_to_escalated():
    source = verified_item("correctness:0", verification_note="reproduced offline")
    payload = {
        "verified": [source],
        "killed": [],
        "escalated": [],
    }
    outcome, events = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["verified"] == []
    assert len(outcome["escalated"]) == 1
    escalated = outcome["escalated"][0]
    expected = {
        **(source | {"escalation_reason": UNVERIFIED_REROUTE_NOTE}),
    }
    del expected["verification_note"]
    assert escalated == expected
    assert set(escalated) == {
        "candidate_id",
        "file_path",
        "line_start",
        "line_end",
        "title",
        "description",
        "suggested_fix",
        "severity",
        "category",
        "escalation_reason",
    }
    done = failed_events(events, "verification_done")[0]
    assert (done["survived_n"], done["escalated_n"]) == (0, 1)


def test_verified_with_backtick_not_in_diff_reroutes():
    payload = {
        "verified": [
            verified_item("correctness:0", verification_note="`not in the diff` proved it")
        ],
        "killed": [],
        "escalated": [],
    }
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["verified"] == []
    assert outcome["escalated"][0]["escalation_reason"] == UNVERIFIED_REROUTE_NOTE


@pytest.mark.parametrize(
    "note",
    [
        "confirmed: `new_value = 2`",  # quote does not OPEN the note
        "confirmed: `a`",  # trivial one-char token
        "`+`",  # bare marker token
        "`diff --git a/foo.py b/foo.py`",  # diff metadata header
        "`index 1234567..89abcde 100644`",  # index header
        "`--- a/foo.py`",  # old-file header
        "`+++ b/foo.py`",  # new-file header
        "`@@ -1,3 +1,4 @@`",  # hunk header
        "`old_value = 1`",  # removed line
        "`et`",  # < 4 non-space chars, not a full line
        "`unrelated quote`",  # absent from diff
        "no backticks at all",
        "``",  # unclosed fence
    ],
)
def test_cites_diff_quote_rejects_non_evidence(note):
    assert fanout_mod._cites_diff_quote(note, DIFF_TEXT) is False


@pytest.mark.parametrize(
    "note",
    [
        "`new_value = 2` reproduces it",  # added line, exact
        "`+new_value = 2` reproduces it",  # added line with diff marker
        "`context = 3` is unchanged",  # context line, exact
        "`new_value` reproduces it",  # meaningful substring, >= 4 chars
        "``new_value = 2`` reproduces it",  # double-backtick code span
        "  `new_value = 2` reproduces it",  # leading whitespace before quote
        "`new_value = 2`",
    ],
)
def test_cites_diff_quote_accepts_added_context_line_quotes(note):
    assert fanout_mod._cites_diff_quote(note, DIFF_TEXT) is True


def test_cites_diff_quote_rejects_short_partial_substring():
    diff = "+alpha\n+beta\n"
    assert fanout_mod._cites_diff_quote("`et` cites a token", diff) is False
    assert fanout_mod._cites_diff_quote("`alpha` proves it", diff) is True


def test_cites_diff_quote_accepts_added_line_starting_with_double_plus():
    diff = (
        "diff --git a/foo.py b/foo.py\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+++ foo\n"
        " context = 3\n"
    )
    assert fanout_mod._cites_diff_quote("`++ foo` is added", diff) is True
    assert fanout_mod._cites_diff_quote("`+++ foo` is added", diff) is True
    # The `+++ b/foo.py` file header stays metadata outside the hunk.
    assert fanout_mod._cites_diff_quote("`+++ b/foo.py` is a header", diff) is False


def test_cites_diff_quote_accepts_content_starting_with_plus():
    diff = (
        "diff --git a/foo.py b/foo.py\n"
        "--- a/foo.py\n"
        "+++ b/foo.py\n"
        "@@ -1,2 +1,4 @@\n"
        "+    + total = a + b\n"
        "++ p\n"
    )
    # Content line `+ total = a + b` and short `+ p` are quoted verbatim.
    assert fanout_mod._cites_diff_quote("`+ total = a + b` proves it", diff) is True
    assert fanout_mod._cites_diff_quote("`+ p` proves it", diff) is True
    # A quote carrying the raw diff marker still matches via fallback.
    assert fanout_mod._cites_diff_quote("`++ total = a + b` is added", diff) is True
    assert fanout_mod._cites_diff_quote("`++ p` is added", diff) is True
    # Metadata/headers and hunk headers remain rejected.
    assert fanout_mod._cites_diff_quote("`+++ b/foo.py` is a header", diff) is False
    assert fanout_mod._cites_diff_quote("`--- a/foo.py` is a header", diff) is False
    assert fanout_mod._cites_diff_quote("`diff --git a/foo.py b/foo.py`", diff) is False
    assert fanout_mod._cites_diff_quote("`@@ -1,2 +1,4 @@`", diff) is False


def test_cites_diff_quote_multifile_diff_metadata_and_second_hunk():
    diff = (
        "diff --git a/one.py b/one.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/one.py\n"
        "+++ b/one.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-old_one = 1\n"
        "+new_one = 2\n"
        "diff --git a/two.py b/two.py\n"
        "similarity index 90%\n"
        "rename from old_two.py\n"
        "rename to two.py\n"
        "Binary files a/two.png and b/two.png differ\n"
        "--- a/two.py\n"
        "+++ b/two.py\n"
        "@@ -3,2 +3,3 @@\n"
        " context_two = 3\n"
        "+added_two = 4\n"
    )
    # Second-file metadata/headers are rejected after the hunk transition.
    assert fanout_mod._cites_diff_quote("`+++ b/two.py` is a header", diff) is False
    assert fanout_mod._cites_diff_quote("`--- a/two.py` is a header", diff) is False
    assert fanout_mod._cites_diff_quote("`similarity index 90%` is metadata", diff) is False
    assert fanout_mod._cites_diff_quote("`rename from old_two.py` is metadata", diff) is False
    assert fanout_mod._cites_diff_quote("`rename to two.py` is metadata", diff) is False
    assert (
        fanout_mod._cites_diff_quote("`Binary files a/two.png and b/two.png differ`", diff) is False
    )
    # Second-file hunk content lines are accepted.
    assert fanout_mod._cites_diff_quote("`added_two = 4` is added", diff) is True
    assert fanout_mod._cites_diff_quote("`context_two = 3` is context", diff) is True
    assert fanout_mod._cites_diff_quote("`new_one = 2` is from file one", diff) is True


def test_mixed_source_escalated_order_model_then_rerouted_verified_then_kill():
    mixed_candidates = [
        candidate("model:0", severity="HIGH", category="correctness"),
        candidate("ver:0", severity="LOW", category="tests"),
        candidate("kill:0", severity="HIGH", category="security"),
    ]
    payload = {
        "verified": [
            verified_item(
                "ver:0",
                severity="LOW",
                category="tests",
                verification_note="no diff quote here",
            )
        ],
        "killed": [{"candidate_id": "kill:0", "kill_reason": "no mechanism"}],
        "escalated": [{**mixed_candidates[0], "escalation_reason": "model asked for human review"}],
    }
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=mixed_candidates)
    assert [item["candidate_id"] for item in outcome["escalated"]] == [
        "model:0",
        "ver:0",
        "kill:0",
    ]
    assert outcome["escalated"][0]["escalation_reason"] == "model asked for human review"
    assert outcome["escalated"][1]["escalation_reason"] == UNVERIFIED_REROUTE_NOTE
    assert outcome["escalated"][2]["escalation_reason"] == "no mechanism"


# --- policy: MEDIUM/LOW kills need cited reasons -----------------------------------


@pytest.mark.parametrize("cid", ["security:0", "tests:0"])
def test_medium_low_kill_with_reason_stays_killed(cid):
    payload = {
        "verified": [],
        "killed": [{"candidate_id": cid, "kill_reason": "no failing input exists"}],
        "escalated": [],
    }
    outcome, events = result_of(
        ScriptedVerifierCall(("ok", payload)),
        candidates=[c for c in CANDIDATES if c["candidate_id"] == cid],
    )
    assert outcome["killed"] == [{"candidate_id": cid, "kill_reason": "no failing input exists"}]
    assert outcome["escalated"] == []
    assert failed_events(events, "verification_done")[0]["killed_n"] == 1


@pytest.mark.parametrize("cid", ["security:0", "tests:0"])
def test_medium_low_kill_without_reason_escalates(cid):
    """The trap: a kill WITHOUT an evidence-citing reason must NOT stand."""
    payload = {
        "verified": [],
        "killed": [{"candidate_id": cid, "kill_reason": ""}],
        "escalated": [],
    }
    outcome, _ = result_of(
        ScriptedVerifierCall(("ok", payload)),
        candidates=[c for c in CANDIDATES if c["candidate_id"] == cid],
    )
    assert outcome["killed"] == []
    assert len(outcome["escalated"]) == 1
    assert outcome["escalated"][0]["escalation_reason"] == REROUTE_MARKER


@pytest.mark.parametrize("cid", ["security:0", "tests:0"])
def test_medium_low_kill_whitespace_reason_escalates(cid):
    """Whitespace-only cites nothing — the presence gate is non-blank."""
    payload = {
        "verified": [],
        "killed": [{"candidate_id": cid, "kill_reason": "   "}],
        "escalated": [],
    }
    outcome, _ = result_of(
        ScriptedVerifierCall(("ok", payload)),
        candidates=[c for c in CANDIDATES if c["candidate_id"] == cid],
    )
    assert outcome["killed"] == []
    assert len(outcome["escalated"]) == 1
    assert outcome["escalated"][0]["escalation_reason"] == REROUTE_MARKER


# --- re-anchoring count ------------------------------------------------------------


def test_reanchored_coordinates_counted():
    moved = verified_item("correctness:0", line_start=20, line_end=22)
    kept = verified_item("security:0", severity="MEDIUM", category="security")
    payload = {"verified": [moved, kept], "killed": [], "escalated": []}
    _, events = result_of(
        ScriptedVerifierCall(("ok", payload)),
        candidates=[CANDIDATES[0], CANDIDATES[1]],
    )
    done = failed_events(events, "verification_done")[0]
    assert done["coordinates_reanchored_n"] == 1


def test_rerouted_items_not_counted_as_reanchored():
    payload = {
        "verified": [],
        "killed": [{"candidate_id": "correctness:0", "kill_reason": "doubt"}],
        "escalated": [],
    }
    _, events = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    done = failed_events(events, "verification_done")[0]
    assert done["coordinates_reanchored_n"] == 0
    assert done["verified"] == []
    assert len(done["escalated"]) == 1


def test_path_change_counts_as_reanchored():
    moved = verified_item("correctness:0", file_path="b.py")
    payload = {"verified": [moved], "killed": [], "escalated": []}
    _, events = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert failed_events(events, "verification_done")[0]["coordinates_reanchored_n"] == 1


# --- closed schema: never forwarded ------------------------------------------------


def test_top_level_extra_key_fails():
    payload = {"verified": [], "killed": [], "escalated": [], "note": "hi"}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[])
    assert excinfo.value.failed_stage == "verifier"
    assert excinfo.value.reason == "invalid_response"


def test_top_level_missing_key_fails():
    payload = {"verified": [], "killed": []}
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[])


def test_item_extra_field_fails():
    payload = {
        "verified": [verified_item("correctness:0", extra="junk")],
        "killed": [],
        "escalated": [],
    }
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


def test_killed_item_extra_field_fails():
    payload = {
        "verified": [],
        "killed": [{"candidate_id": "security:0", "kill_reason": "r", "x": 1}],
        "escalated": [],
    }
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[1]])


def test_non_list_arrays_fail():
    payload = {"verified": {}, "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '"str"'])
def test_unparseable_content_fails(content):
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("raw", content)))
    assert excinfo.value.failed_stage == "verifier"


def test_failure_emits_verification_failed_event():
    payload = {"verified": [], "killed": []}
    captured = []
    with pytest.raises(FanoutDegraded):
        invoke(ScriptedVerifierCall(("ok", payload)), candidates=[], events=captured)
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["error_class"] == "invalid_response"
    assert isinstance(failed[0]["latency_ms"], int)
    assert failed_events(captured, "verification_done") == []


@pytest.mark.parametrize("field", ["line_start", "line_end"])
@pytest.mark.parametrize("value", [True, "10", 2.5, None])
def test_non_integer_line_values_fail(field, value):
    item = verified_item("correctness:0", **{field: value})
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])


@pytest.mark.parametrize("field", ["line_start", "line_end"])
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_verifier_lines_fail(field, value):
    """Same 1-based lower bound as the specialist candidate schema:
    line coordinates < 1 are malformed verifier output (`invalid_response`
    failure, never forwarded)."""
    item = verified_item("correctness:0", **{field: value})
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


def test_non_string_field_fails():
    item = verified_item("correctness:0", title=42)
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])


@pytest.mark.parametrize("severity", ["CRITICAL", "high", "HIGH\n## Findings", "HIGH`", ""])
def test_verifier_severity_strict_enum(severity):
    item = verified_item("correctness:0", severity=severity)
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


@pytest.mark.parametrize("category", ["style", "Correctness", "correctness\n- fake", ""])
def test_verifier_category_strict_enum(category):
    item = verified_item("correctness:0", category=category)
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


@pytest.mark.parametrize(
    "title",
    ["", "   ", "t" * 121, "Missing\nbound"],
)
def test_verifier_title_bound_and_nonempty(title):
    """`title` must be a non-empty string <= 120 chars. Newlines inside a
    valid-length title are not rejected at the schema gate (same as the
    specialist schema) — the code-owned renderer collapses them."""
    item = verified_item("correctness:0", title=title)
    payload = {"verified": [item], "killed": [], "escalated": []}
    if title == "Missing\nbound":
        outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
        assert outcome["verified"][0]["title"] == title
        return
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


def test_verifier_title_at_max_length_passes_unchanged():
    title = "t" * TITLE_MAX_CHARS
    item = verified_item("correctness:0", title=title)
    payload = {"verified": [item], "killed": [], "escalated": []}
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert outcome["verified"][0]["title"] == title


@pytest.mark.parametrize(
    "path",
    [
        "",
        "   ",
        "a.py\n- [LOW] `evil.py:1` — spoof. Fix: x.",
        "a.py\r\nb.py",
        "a`b.py",
        "a.py\x00b",
        "a.py\tb",
        "a.py\x1b[31m",
    ],
)
def test_verifier_file_path_safe_single_line(path):
    item = verified_item("correctness:0", file_path=path)
    payload = {"verified": [item], "killed": [], "escalated": []}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])
    assert excinfo.value.reason == "invalid_response"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("severity", "CRITICAL"),
        ("severity", "HIGH\n## Findings"),
        ("category", "style"),
        ("title", ""),
        ("title", "t" * 121),
        ("file_path", "a.py\n## Findings"),
        ("file_path", "a`b.py"),
        ("line_start", 0),
        ("line_end", -1),
    ],
)
def test_escalated_item_enforces_same_strict_schema(field, value):
    item = verified_item("tests:0", **{field: value})
    del item["verification_note"]
    item["escalation_reason"] = "needs a human"
    payload = {"verified": [], "killed": [], "escalated": [item]}
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[2]])
    assert excinfo.value.reason == "invalid_response"


def test_escalated_item_valid_passes_through():
    item = verified_item("tests:0", severity="LOW", category="tests")
    del item["verification_note"]
    item["escalation_reason"] = "needs a human"
    payload = {"verified": [], "killed": [], "escalated": [item]}
    outcome, _ = result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[2]])
    assert outcome["escalated"][0]["severity"] == "LOW"
    assert outcome["escalated"][0]["category"] == "tests"


# --- candidate_id echo discipline --------------------------------------------------


def test_unknown_candidate_id_fails():
    payload = {
        "verified": [verified_item("ghost:9")],
        "killed": [],
        "escalated": [],
    }
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)))
    assert excinfo.value.reason == "invalid_response"


def test_duplicate_candidate_id_fails():
    payload = {
        "verified": [verified_item("correctness:0")],
        "killed": [{"candidate_id": "correctness:0", "kill_reason": "r"}],
        "escalated": [],
    }
    with pytest.raises(FanoutDegraded):
        result_of(ScriptedVerifierCall(("ok", payload)), candidates=[CANDIDATES[0]])


def test_omitted_candidate_id_fails():
    """MUST-echo violation (HLD §6): an assigned ID with no verdict is
    malformed output — never a silent drop."""
    payload = {
        "verified": [verified_item("correctness:0")],
        "killed": [],
        "escalated": [],
    }
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(ScriptedVerifierCall(("ok", payload)))
    assert excinfo.value.failed_stage == "verifier"


# --- execution shape: one leg, no retry --------------------------------------------


def test_single_llm_call_per_invocation():
    call = ScriptedVerifierCall(
        (
            "ok",
            {
                "verified": [verified_item("correctness:0")],
                "killed": [
                    {"candidate_id": "security:0", "kill_reason": "r"},
                    {"candidate_id": "tests:0", "kill_reason": "r"},
                ],
                "escalated": [],
            },
        )
    )
    outcome, events = result_of(call)
    assert len(call.calls) == 1
    assert call.calls[0]["thinking_enabled"] is True
    assert call.calls[0]["system_prompt"] == V_PROMPT
    assert call.calls[0]["diff_text"] == ""
    assert call.calls[0]["extra_kwargs"] == {}
    assert len(outcome["verified"]) == 1
    assert failed_events(events, "verification_done")[0]["tokens_in"] == 200
    assert failed_events(events, "verification_done")[0]["tokens_out"] == 100


def test_no_retry_on_rate_limit():
    call = ScriptedVerifierCall(("raise", LlmError("rate_limit")))
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(call)
    assert len(call.calls) == 1
    assert excinfo.value.reason == "rate_limit"
    assert excinfo.value.failed_stage == "verifier"


def test_llm_timeout_maps_to_failed():
    call = ScriptedVerifierCall(("raise", LlmError("timeout")))
    captured = []
    with pytest.raises(FanoutDegraded):
        invoke(call, events=captured)
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["error_class"] == "timeout"


def test_window_expiry_fails_without_retry():
    call = ScriptedVerifierCall(("sleep", 5))
    captured = []
    with pytest.raises(FanoutDegraded) as excinfo:
        invoke(call, cfg=make_cfg(verifier_wait_for_s=1), events=captured)
    assert len(call.calls) == 1
    assert excinfo.value.reason == "timeout"
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["error_class"] == "timeout"


def test_fresh_asyncio_run_per_invocation():
    payload = {"verified": [], "killed": [], "escalated": []}
    call = ScriptedVerifierCall(("ok", payload))
    cfg = make_cfg()
    result_of(call, cfg=cfg, candidates=[])
    result_of(call, cfg=cfg, candidates=[])
    assert len(call.calls) == 2


def test_executor_prefix_workers_and_shutdown(monkeypatch):
    seen = []

    class RecordingPool(concurrent.futures.ThreadPoolExecutor):
        def __init__(self, *args, **kwargs):
            self.init_kwargs = dict(kwargs)
            self.shutdown_kwargs = None
            super().__init__(*args, **kwargs)
            seen.append(self)

        def shutdown(self, *args, **kwargs):
            self.shutdown_kwargs = dict(kwargs)
            super().shutdown(*args, **kwargs)

    monkeypatch.setattr(fanout_mod, "ThreadPoolExecutor", RecordingPool)
    run_id = uuid.uuid4().hex
    payload = {"verified": [], "killed": [], "escalated": []}
    result_of(ScriptedVerifierCall(("ok", payload)), cfg=make_cfg(), run_id=run_id, candidates=[])
    assert len(seen) == 1
    assert seen[0].init_kwargs["max_workers"] == 1
    assert seen[0].init_kwargs["thread_name_prefix"] == f"fanout-{run_id[:8]}"
    assert seen[0].shutdown_kwargs == {"wait": False, "cancel_futures": True}


def test_off_loop_call_and_resolved_timeout(monkeypatch):
    from common import llm as llm_mod

    real = llm_mod._read_timeout_s
    calls = []

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(llm_mod, "_read_timeout_s", counting)
    monkeypatch.delenv("SOCKET_READ_TIMEOUT_S", raising=False)
    call = ScriptedVerifierCall(("ok", {"verified": [], "killed": [], "escalated": []}))
    result_of(call, candidates=[])
    assert len(calls) == 1
    assert call.calls[0]["read_timeout_s"] == 240
    assert call.calls[0]["thread"] != threading.get_ident()
    assert call.calls[0]["reasoning_effort"] == "low"


def test_reasoning_effort_whitespace_stripped():
    call = ScriptedVerifierCall(("ok", {"verified": [], "killed": [], "escalated": []}))
    result_of(call, cfg=make_cfg(reasoning_effort="  low\t"), candidates=[])
    assert call.calls[0]["reasoning_effort"] == "low"


def test_empty_candidates_yields_zeroed_done():
    outcome, events = result_of(
        ScriptedVerifierCall(("ok", {"verified": [], "killed": [], "escalated": []})),
        candidates=[],
        wave_survivors=0,
    )
    assert outcome == {"verified": [], "killed": [], "escalated": []}
    done = failed_events(events, "verification_done")[0]
    assert (done["survived_n"], done["killed_n"], done["escalated_n"]) == (0, 0, 0)
    assert done["wave_survivors"] == 0
    assert done["coordinates_reanchored_n"] == 0


def test_events_carry_run_id():
    run_id = uuid.uuid4().hex
    _, events = result_of(
        ScriptedVerifierCall(("ok", {"verified": [], "killed": [], "escalated": []})),
        run_id=run_id,
        candidates=[],
    )
    assert events
    assert all(e["run_id"] == run_id for e in events)


# --- format-fumble resilience: fence-tolerant parse + one re-ask --------------------
# Live verifier legs return unparseable content in two shapes:
# fence-wrapped verdicts and genuinely malformed JSON (escape-heavy
# diffs). The leg strips fences; the stage re-asks ONCE on
# invalid_response; transport faults stay fail-fast.

GOOD_VERDICT = {"verified": [verified_item("correctness:0")], "killed": [], "escalated": []}
# Echo contract: every candidate id must be echoed exactly once — scope
# the stage to the single candidate GOOD_VERDICT echoes.
ONE_CANDIDATE = [candidate("correctness:0", severity="HIGH", category="correctness")]
BAD_JSON = '{"verified": [{"candidate_id": "correctness:0"'  # truncated — never parses


class SequentialVerifierCall:
    """Multi-leg stub: one behavior tuple per call, last one repeats.

    Behaviors mirror ScriptedVerifierCall's kinds, plus `sleep_raw`
    (burn wall time, then return raw content) for window-budget tests.
    """

    def __init__(self, behaviors):
        self.behaviors = list(behaviors)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        behavior = self.behaviors[min(len(self.calls) - 1, len(self.behaviors) - 1)]
        kind = behavior[0]
        if kind == "ok":
            return ok_result(behavior[1])
        if kind == "raw":
            return ReviewResult(
                content=behavior[1],
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                reasoning_content=None,
            )
        if kind == "sleep_raw":
            time.sleep(behavior[1])
            return ReviewResult(
                content=behavior[2],
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                reasoning_content=None,
            )
        raise behavior[1]


def test_fenced_verdict_parses_clean():
    fenced = "```json\n" + json.dumps(GOOD_VERDICT) + "\n```"
    call = SequentialVerifierCall([("raw", fenced)])
    outcome, events = result_of(call, candidates=ONE_CANDIDATE)
    assert [item["candidate_id"] for item in outcome["verified"]] == ["correctness:0"]
    assert len(call.calls) == 1
    assert failed_events(events, "verification_failed") == []


@pytest.mark.parametrize(
    "wrap",
    [
        lambda body: f"```\n{body}\n```",  # bare fences, no language tag
        lambda body: f"```json\r\n{body}\r\n``` ",  # CRLF + trailing space
        lambda body: body,  # no fences at all — unchanged parse path
    ],
)
def test_fence_shapes_parse(wrap):
    call = SequentialVerifierCall([("raw", wrap(json.dumps(GOOD_VERDICT)))])
    outcome, events = result_of(call, candidates=ONE_CANDIDATE)
    assert outcome["verified"][0]["candidate_id"] == "correctness:0"
    assert len(failed_events(events, "verification_done")) == 1


def test_malformed_after_fence_strip_still_fails():
    call = SequentialVerifierCall([("raw", "```\n{not json\n```")])
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(call)
    assert excinfo.value.reason == "invalid_response"
    # fence-strip fixed the wrapper, the body was still garbage → re-ask, then fail
    assert len(call.calls) == 2


def test_invalid_response_reasks_once_then_succeeds():
    call = SequentialVerifierCall([("raw", BAD_JSON), ("ok", GOOD_VERDICT)])
    outcome, events = result_of(call, candidates=ONE_CANDIDATE)
    assert outcome["verified"][0]["candidate_id"] == "correctness:0"
    assert len(call.calls) == 2
    assert failed_events(events, "verification_failed") == []
    assert len(failed_events(events, "verification_done")) == 1


def test_invalid_response_twice_fails_loud():
    call = SequentialVerifierCall([("raw", BAD_JSON), ("raw", BAD_JSON)])
    captured = []
    with pytest.raises(FanoutDegraded) as excinfo:
        invoke(call, events=captured)
    assert excinfo.value.reason == "invalid_response"
    assert len(call.calls) == 2
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["error_class"] == "invalid_response"


def test_attempt_two_failure_reports_total_stage_elapsed_latency(monkeypatch):
    """The final failed attempt's event carries total stage elapsed time
    (both attempts), not just attempt-2's leg latency.

    Deterministic fake monotonic clock: attempt 1 advances 1.0 s, attempt 2
    advances 0.5 s. Total stage elapsed is 1500 ms; an attempt-2-only
    regression would report 500 ms."""
    clock = {"now": 100.0}

    def fake_monotonic():
        return clock["now"]

    monkeypatch.setattr(fanout_mod, "time", SimpleNamespace(monotonic=fake_monotonic))

    class AdvancingVerifierCall:
        def __init__(self):
            self.calls = 0

        def __call__(self, **kwargs):
            self.calls += 1
            clock["now"] += 1.0 if self.calls == 1 else 0.5
            return ReviewResult(
                content=BAD_JSON,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                reasoning_content=None,
            )

    call = AdvancingVerifierCall()
    captured = []
    with pytest.raises(FanoutDegraded):
        invoke(call, candidates=ONE_CANDIDATE, events=captured)
    assert call.calls == 2
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["latency_ms"] == 1500


def test_invalid_shape_reasks_once_then_succeeds():
    call = SequentialVerifierCall([("ok", {"verified": "not-a-list"}), ("ok", GOOD_VERDICT)])
    outcome, events = result_of(call, candidates=ONE_CANDIDATE)
    assert outcome["verified"][0]["candidate_id"] == "correctness:0"
    assert len(call.calls) == 2
    assert failed_events(events, "verification_failed") == []


def test_transport_fault_still_fails_fast_without_reask():
    call = SequentialVerifierCall([("raise", LlmError("rate_limit")), ("ok", GOOD_VERDICT)])
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(call)
    assert excinfo.value.reason == "rate_limit"
    assert len(call.calls) == 1


def test_reask_attempt_two_gets_only_remaining_window():
    # attempt 1 burns 0.5s of a 2s window, then fails with malformed
    # JSON; attempt 2 sleeps 2.0s against its ~1.5s remaining budget →
    # window enforcement cancels it: reason=timeout. Margins are >=0.5s
    # in both directions so a loaded CI runner cannot flip the outcome.
    call = SequentialVerifierCall(
        [("sleep_raw", 0.5, BAD_JSON), ("sleep_raw", 2.0, json.dumps(GOOD_VERDICT))]
    )
    captured = []
    with pytest.raises(FanoutDegraded) as excinfo:
        invoke(call, cfg=make_cfg(verifier_wait_for_s=2), events=captured)
    assert len(call.calls) == 2
    assert excinfo.value.reason == "timeout"
    failed = failed_events(captured, "verification_failed")
    assert len(failed) == 1
    assert failed[0]["error_class"] == "timeout"


def test_sliver_budget_skips_reask():
    # attempt 1 burns 1.7s of a 2s window, then fails with malformed
    # JSON; only ~0.3s (< 25% floor) remains → no re-ask dispatch (a
    # sliver-budget leg pays a full model request for a guaranteed
    # timeout) → honest invalid_response failure with a single call.
    call = SequentialVerifierCall([("sleep_raw", 1.7, BAD_JSON), ("ok", GOOD_VERDICT)])
    with pytest.raises(FanoutDegraded) as excinfo:
        result_of(call, candidates=ONE_CANDIDATE, cfg=make_cfg(verifier_wait_for_s=2))
    assert len(call.calls) == 1
    assert excinfo.value.reason == "invalid_response"
