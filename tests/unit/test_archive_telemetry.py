"""Residual telemetry: parse-failure synth token accounting rolls into
the synthesizer bucket without disturbing existing rollups."""

import json

from common.archive import token_rollup
from common.events import (
    agent_completed,
    review_synthesized,
    synthesizer_failed,
    verification_done,
)

RUN_ID = "0123456789abcdef0123456789abcdef"


def _stage_event(event):
    """Stamp an explicit run_id/ts so these match archive event shapes."""
    event["run_id"] = RUN_ID
    event["ts"] = 1
    return event


def test_token_rollup_counts_synthesizer_failed_parse_failure_tokens():
    events = [
        _stage_event(
            agent_completed(
                specialty="correctness",
                findings_n=1,
                latency_ms=10,
                tokens_in=100,
                tokens_out=20,
                findings=[],
            )
        ),
        _stage_event(
            verification_done(
                survived_n=1,
                killed_n=0,
                escalated_n=0,
                wave_survivors=1,
                latency_ms=11,
                tokens_in=200,
                tokens_out=40,
                verified=[],
                killed=[],
                escalated=[],
            )
        ),
        _stage_event(
            synthesizer_failed(
                error_class="invalid_response",
                latency_ms=12,
                tokens_in=300,
                tokens_out=50,
            )
        ),
    ]
    assert token_rollup(events) == {
        "token_usage": 710,
        "token_usage_by_stage": {"wave": 120, "verifier": 240, "synthesizer": 350},
    }


def test_token_rollup_existing_events_unchanged_and_failed_zero_adds_nothing():
    synthesized = _stage_event(
        review_synthesized(
            findings_merged_n=1,
            dropped_as_duplicate_n=0,
            findings_omitted_n=0,
            latency_ms=13,
            tokens_in=300,
            tokens_out=50,
            findings=[],
        )
    )
    failed_zero = _stage_event(
        synthesizer_failed(error_class="timeout", latency_ms=14, tokens_in=0, tokens_out=0)
    )
    assert token_rollup([synthesized]) == {
        "token_usage": 350,
        "token_usage_by_stage": {"wave": 0, "verifier": 0, "synthesizer": 350},
    }
    assert token_rollup([synthesized, failed_zero]) == token_rollup([synthesized])
    assert json.loads(json.dumps(synthesized))["findings_omitted_n"] == 0


def test_token_rollup_tolerates_legacy_synthesizer_failed_without_token_keys():
    """Legacy raw `synthesizer_failed` events predate token fields:
    rollup treats missing keys as 0 and never raises."""
    legacy = {"type": "synthesizer_failed", "error_class": "invalid_response", "latency_ms": 5}
    assert token_rollup([legacy]) == {
        "token_usage": 0,
        "token_usage_by_stage": {"wave": 0, "verifier": 0, "synthesizer": 0},
    }
