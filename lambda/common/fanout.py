"""Multi-agent fan-out stage (ARCHITECTURE.md §5.1).

Sections, kept separable:

1. Elapsed-budget gates (cumulative downstream protection): pure
   predicates over Lambda remaining time that decide proceed vs
   degrade-to-single-pass BEFORE each stage burns budget.
2. Wave stage: three specialist coroutines over an explicit
   per-invocation `ThreadPoolExecutor`,
   fresh `asyncio.run` per call, events emitted ONLY from the coroutines
   on the loop thread, ≥2-survivor rule with `FanoutDegraded` fallback.
3. Verifier stage: one falsification leg over the same pool/loop
   machinery, closed-schema validation of the model verdict, policy
   routing (evidence gate on verified notes; NO HIGH-severity kill ever
   stands — every HIGH kill reroutes to escalated; MEDIUM/LOW kills need
   cited reasons), post-image re-anchor counting onto
   `verification_done`.
4. Synthesizer stage: deterministic four-condition
   duplicate merge over verifier survivors (STOPWORDS title similarity,
   highest severity wins, adjacent ordering), deterministic finding cap,
   code-owned exact `## Findings` rendering, one comment leg over the same
   pool/loop machinery emitting only `## Summary` + `## Risk Notes` (code
   splices the rendered Findings section between them).

5. Sequencer assembly (`run_fanout`): cumulative budget gate first
   (re-sampled per stage boundary), wave → post-wave candidate_id
   assignment (`{specialty}:{index}`) + clamp-and-flag with backfill onto
   the stages' own `agent_completed` events → verifier → synthesizer.
   `run_fanout` is the nonce authority (all nonces originate in this
   module's `assemble_*` composition during the call); it emits no events
   of its own and returns the code-assembled canonical comment body.

Pure stdlib, no I/O, no logging. Event emission here is each stage's
own events; downstream stages emit theirs.
"""

from __future__ import annotations

import asyncio
import functools
import json
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from common import llm
from common.assemble import render_diff_text
from common.config import MultiAgentConfig
from common.diff import DiffResult
from common.events import (
    agent_completed,
    agent_failed,
    agent_reasoning,
    agent_started,
    review_synthesized,
    synthesizer_failed,
    verification_done,
    verification_failed,
)
from common.findings import (
    CATEGORIES,
    SEVERITIES,
    TITLE_MAX_CHARS,
    FindingsError,
    clamp_to_post_image,
    make_candidate_id,
    parse_candidate_findings,
)
from common.llm import LlmError, ReviewResult
from common.neutralize import neutralize_section as _neutralize_section
from common.validate import DEFAULT_MAX_FINDINGS

_MS_PER_S = 1000


def wave_budget_ok(remaining_ms: int, cfg: MultiAgentConfig) -> bool:
    """Pre-wave gate: remaining covers wave + verifier +
    synthesizer + margin. False → skip fan-out entirely."""
    return (
        remaining_ms
        >= (
            cfg.wave_wait_for_s
            + cfg.verifier_wait_for_s
            + cfg.synthesizer_wait_for_s
            + cfg.budget_margin_s
        )
        * _MS_PER_S
    )


def verifier_budget_ok(remaining_ms: int, cfg: MultiAgentConfig) -> bool:
    """Pre-verifier gate: remaining covers verifier + synthesizer
    + margin. False → degrade to single-pass fallback NOW, while
    single-pass still has budget."""
    return (
        remaining_ms
        >= (cfg.verifier_wait_for_s + cfg.synthesizer_wait_for_s + cfg.budget_margin_s) * _MS_PER_S
    )


def synthesizer_budget_ok(remaining_ms: int, cfg: MultiAgentConfig) -> bool:
    """Pre-synthesizer gate: remaining covers synthesizer +
    margin. False → degrade to single-pass fallback."""
    return remaining_ms >= (cfg.synthesizer_wait_for_s + cfg.budget_margin_s) * _MS_PER_S


def single_pass_budget_ok(remaining_ms: int, cfg: MultiAgentConfig) -> bool:
    """Pre-fallback gate: remaining covers a single-pass call +
    margin. False → no budget left even for fallback (terminal)."""
    return remaining_ms >= (cfg.single_pass_wait_for_s + cfg.budget_margin_s) * _MS_PER_S


class FanoutDegraded(Exception):
    """Wave/verifier/synthesizer stage failure: degrade to single-pass
    fallback. `reason` names the cause (`all_specialists_failed`,
    `insufficient_wave_survivors`, …); `failed_stage` names the stage
    (`wave`, `verifier`, `synthesizer`). Caught INSIDE the review closure
    around `run_fanout` only — never propagates to `run_review` or the
    worker boundary (ARCHITECTURE.md §5.1)."""

    def __init__(self, reason: str, failed_stage: str) -> None:
        self.reason = reason
        self.failed_stage = failed_stage
        super().__init__(f"fanout degraded: {failed_stage}: {reason}")


@dataclass(frozen=True)
class WaveSurvivor:
    """One specialist that returned parseable findings: its specialty,
    validated findings (never carrying candidate IDs — assigned later by
    `run_fanout`), and the capture-truncated reasoning excerpt (`None`
    when the call returned no reasoning)."""

    specialty: str
    findings: list[dict[str, Any]]
    reasoning_excerpt: str | None


@dataclass(frozen=True)
class _SpecialistOutcome:
    survived: bool
    survivor: WaveSurvivor | None
    error_class: str | None


def _latency_ms(start: float) -> int:
    return max(0, int((time.monotonic() - start) * _MS_PER_S))


async def _specialist_coro(
    *,
    loop: asyncio.AbstractEventLoop,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    run_id: str,
    cfg: MultiAgentConfig,
    specialty: str,
    api_key: str,
    model: str,
    endpoint: str,
    system_prompt: str,
    diff_text: str,
    events: list[dict[str, Any]],
    read_timeout_s: int,
    effort: str,
    allowed_hosts: frozenset[str] | None,
) -> _SpecialistOutcome:
    """One specialist wave leg — runs ENTIRELY on the loop thread except
    the sync provider call it dispatches to the pool. Emits
    `agent_started` pre-dispatch and `agent_reasoning`/`agent_completed`
    (or `agent_failed`) as the executor call returns. Never raises
    except on cancellation (timeout — recorded first) or programming
    faults (bad run_id shape), which stay loud."""
    events.append(agent_started(specialty=specialty, run_id=run_id))
    start = time.monotonic()
    try:
        result = await loop.run_in_executor(
            pool,
            functools.partial(
                fn,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompt=system_prompt,
                # The specialist template embeds the fenced-verbatim
                # diff; the user message carries no duplicate copy.
                diff_text="",
                thinking_enabled=True,
                reasoning_effort=effort,
                read_timeout_s=read_timeout_s,
                allowed_hosts=allowed_hosts,
            ),
        )
    except asyncio.CancelledError:
        # Wave window expired while dispatched: the abandoned pool thread
        # is bounded by the socket read timeout; the loss is recorded and
        # absorbed by the ≥2-survivor rule. Re-raise — cancellation must
        # propagate so the task ends cancelled.
        events.append(
            agent_failed(
                specialty=specialty,
                error_class="timeout",
                latency_ms=_latency_ms(start),
                run_id=run_id,
            )
        )
        raise
    except LlmError as exc:
        # Typed provider failure (429/1302 fail fast here as
        # `rate_limit`; 401 classifies as `http_401`): single attempt,
        # NO in-executor retry — all retry ownership stays with the queue.
        events.append(
            agent_failed(
                specialty=specialty,
                error_class=exc.error_class,
                latency_ms=_latency_ms(start),
                run_id=run_id,
            )
        )
        return _SpecialistOutcome(False, None, exc.error_class)
    except Exception:
        # Untyped escape from the sync call (contract says LlmError
        # only): recorded, never retried, never propagated as a wave
        # crash — the survivor rule absorbs it.
        events.append(
            agent_failed(
                specialty=specialty,
                error_class="unknown",
                latency_ms=_latency_ms(start),
                run_id=run_id,
            )
        )
        return _SpecialistOutcome(False, None, "unknown")
    try:
        findings = parse_candidate_findings(json.loads(result.content))
    except (ValueError, FindingsError):
        # 200 with unusable content (non-JSON or off-schema): the
        # provider answered but nothing parseable came back.
        events.append(
            agent_failed(
                specialty=specialty,
                error_class="invalid_response",
                latency_ms=_latency_ms(start),
                run_id=run_id,
            )
        )
        return _SpecialistOutcome(False, None, "invalid_response")
    # Capture-truncated reasoning excerpt: raw reasoning sliced at
    # REASONING_MAX_CHARS the moment it arrives — never summarized, never
    # a second model call. Absent reasoning emits no event (the replay
    # renders reasoning WHEN PRESENT).
    excerpt = None
    if result.reasoning_content:
        excerpt = result.reasoning_content[: cfg.reasoning_max_chars]
    if excerpt:
        events.append(
            agent_reasoning(specialty=specialty, reasoning_excerpt=excerpt, run_id=run_id)
        )
    events.append(
        agent_completed(
            specialty=specialty,
            findings_n=len(findings),
            latency_ms=_latency_ms(start),
            tokens_in=result.prompt_tokens,
            tokens_out=result.completion_tokens,
            findings=findings,
            run_id=run_id,
        )
    )
    return _SpecialistOutcome(True, WaveSurvivor(specialty, findings, excerpt), None)


async def _wave_async(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    api_key: str,
    model: str,
    endpoint: str,
    system_prompts: Mapping[str, str],
    diff_text: str,
    specialties: tuple[str, ...],
    events: list[dict[str, Any]],
    read_timeout_s: int,
    effort: str,
    allowed_hosts: frozenset[str] | None,
) -> list[WaveSurvivor]:
    loop = asyncio.get_running_loop()
    tasks = [
        loop.create_task(
            _specialist_coro(
                loop=loop,
                pool=pool,
                fn=fn,
                run_id=run_id,
                cfg=cfg,
                specialty=specialty,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompt=system_prompts[specialty],
                diff_text=diff_text,
                events=events,
                read_timeout_s=read_timeout_s,
                effort=effort,
                allowed_hosts=allowed_hosts,
            )
        )
        for specialty in specialties
    ]
    # One bounded wait, no short-circuit on early survivors: every task
    # is awaited (done for results, pending via cancel + gather).
    _, pending = await asyncio.wait(
        tasks, timeout=cfg.wave_wait_for_s, return_when=asyncio.ALL_COMPLETED
    )
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    survivors: list[WaveSurvivor] = []
    losses: list[str] = []
    for task in tasks:
        if task.cancelled():
            # Window-expired: agent_failed{timeout} was recorded inside
            # the coroutine before it re-raised.
            continue
        outcome = task.result()
        if outcome.survived and outcome.survivor is not None:
            survivors.append(outcome.survivor)
        else:
            losses.append(outcome.error_class or "unknown")
    if len(survivors) >= 2:
        return survivors
    # All-401 mapping requires EVERY specialist to be a genuine failure
    # ("when all specialists fail on 401"). `losses` excludes
    # window-cancelled legs, so require the loss count to account for
    # every task rather than a nonempty all-401 subset. Recovery is the
    # sync fallback's lazy SSM refresh; this wave never touches creds.
    # The terminal `degraded_to_single_pass` event is owned by the
    # review closure (worker_handler._fanout_content), never emitted
    # here — stages emit only their own events.
    if (
        not survivors
        and losses
        and len(losses) == len(tasks)
        and all(error_class == "http_401" for error_class in losses)
    ):
        raise FanoutDegraded("all_specialists_failed", "wave")
    raise FanoutDegraded("insufficient_wave_survivors", "wave")


def run_wave(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    api_key: str,
    model: str,
    endpoint: str,
    system_prompts: Mapping[str, str],
    diff_text: str,
    events: list[dict[str, Any]],
    specialties: tuple[str, ...] = ("correctness", "security", "tests"),
    review_fn: Callable[..., ReviewResult] | None = None,
    allowed_hosts: frozenset[str] | None = None,
) -> list[WaveSurvivor]:
    """Run the multi-agent wave: dispatch every specialty's sync
    provider call onto one explicit per-invocation pool, collect
    survivors.

    `cfg` is the immutable pre-hydrated snapshot (never re-read, never
    mutated); `events` is caller-owned and
    appended ONLY from the coroutines on the loop thread, never from
    pool threads and never from this sync entry point. `system_prompts`
    carries one assembled prompt per specialty (missing specialty =
    loud `KeyError`, fail fast before dispatch). The socket budget is
    the `_read_timeout_s()` resolution, resolved ONCE here and passed
    explicitly to every specialist call.

    Returns ≥2 survivors; otherwise raises `FanoutDegraded` for the
    review closure to catch (single-pass fallback owns recovery). An
    invalid concurrency (`<= 0`) is contained as
    `FanoutDegraded("invalid_config", "wave")` instead of escaping as a
    raw `ThreadPoolExecutor` `ValueError`.
    """
    if cfg.fanout_concurrency <= 0:
        raise FanoutDegraded("invalid_config", "wave")
    for specialty in specialties:
        if specialty not in system_prompts:
            raise KeyError(specialty)  # loud pre-dispatch failure
    fn = (
        review_fn
        if review_fn is not None
        else functools.partial(llm.review_diff, session_id=run_id)
    )
    read_timeout_s = llm._read_timeout_s()
    # Env-sourced effort rides stripped.
    effort = cfg.reasoning_effort.strip()
    pool = ThreadPoolExecutor(
        max_workers=cfg.fanout_concurrency,
        thread_name_prefix=f"fanout-{run_id[:8]}",
    )
    try:
        return asyncio.run(
            _wave_async(
                run_id=run_id,
                cfg=cfg,
                pool=pool,
                fn=fn,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompts=system_prompts,
                diff_text=diff_text,
                specialties=specialties,
                events=events,
                read_timeout_s=read_timeout_s,
                effort=effort,
                allowed_hosts=allowed_hosts,
            )
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# Verifier stage. Reroute marker: fixed system provenance
# for kills the policy refuses (HIGH, or reasonless) — the downstream
# synthesizer renders it beside [Requires Verification].
_POLICY_REROUTE_NOTE = "rerouted by policy: kill lacked evidence citation"
# Verified-item evidence gate failure marker: fixed system provenance
# for items whose verification_note cited no verbatim diff quote.
_UNVERIFIED_REROUTE_NOTE = "rerouted by policy: verification note cited no diff evidence"

_WHITESPACE_RE = re.compile(r"\s+")
_BACKTICK_RUN_RE = re.compile(r"`+")
_DIFF_META_RE = re.compile(
    r"^(?:diff --git |index |@@|---(?:\s|$)|\+\+\+(?:\s|$)|new file mode "
    r"|deleted file mode |similarity index |dissimilarity index "
    r"|rename from |rename to |old mode |new mode |Binary files "
    r"|\\ No newline)"
)


def _diff_content_lines(diff_text: str) -> list[str]:
    """Whitespace-normalized added/context content lines from a unified
    diff. Diff metadata (`diff --git`, `index`, `---`/`+++`, hunk
    headers, mode/rename/binary lines), removed (`-`) lines, and
    backslash-no-newline markers are excluded. Added and context lines
    lose their single leading `+`/space marker.

    Metadata `---`/`+++` headers are only recognized OUTSIDE a hunk:
    inside a hunk an added line whose content starts with `++ ` renders
    as `+++ ` in the raw diff and must stay a valid content line."""
    lines: list[str] = []
    in_hunk = False
    for raw in diff_text.splitlines():
        if raw.startswith("@@"):
            in_hunk = True
            continue
        if raw.startswith("diff --git "):
            in_hunk = False
            continue
        if in_hunk:
            if raw.startswith("\\ No newline"):
                continue
            if raw.startswith("+") or raw.startswith(" "):
                content = _WHITESPACE_RE.sub(" ", raw[1:]).strip()
                if content:
                    lines.append(content)
            continue
        if _DIFF_META_RE.match(raw):
            continue
        if raw.startswith("+") or raw.startswith(" "):
            content = _WHITESPACE_RE.sub(" ", raw[1:]).strip()
            if content:
                lines.append(content)
    return lines


def _leading_code_span(text: str) -> str | None:
    """Content of the balanced Markdown code span that OPENS `text`
    (after leading whitespace), or None when `text` does not open with a
    closed backtick span. Supports 1+ backtick fences (``x``)."""
    stripped = text.lstrip()
    if not stripped.startswith("`"):
        return None
    run = _BACKTICK_RUN_RE.match(stripped)
    if run is None:
        return None
    fence = run.group(0)
    rest = stripped[len(fence) :]
    close = re.search(rf"(?<!`)`{{{len(fence)}}}(?!`)", rest)
    if close is None:
        return None
    return rest[: close.start()]


def _quote_matches_lines(quote: str, lines: list[str]) -> bool:
    if quote in lines:
        return True
    if len(_WHITESPACE_RE.sub("", quote)) < 4:
        return False
    return any(quote in line for line in lines)


def _cites_diff_quote_in_lines(text: str, lines: list[str]) -> bool:
    """Evidence-gate predicate over precomputed diff content lines (see
    `_cites_diff_quote` for the matching contract)."""
    span = _leading_code_span(text)
    if span is None:
        return False
    quote = _WHITESPACE_RE.sub(" ", span).strip()
    if not quote:
        return False
    if _quote_matches_lines(quote, lines):
        return True
    if quote.startswith("+"):
        stripped = _WHITESPACE_RE.sub(" ", quote[1:]).strip()
        if stripped and _quote_matches_lines(stripped, lines):
            return True
    return False


def _cites_diff_quote(text: str, diff_text: str) -> bool:
    """True iff `text` OPENS (first non-whitespace content) with a
    balanced backticked code span whose whitespace-normalized content
    matches an added or context diff content line, or is a meaningful
    substring (>= 4 non-space chars) of such a line. The verbatim span
    is tried FIRST (so content that itself starts with `+` matches
    exactly); only when the verbatim form matches nothing is a single
    leading `+` diff marker stripped and retried. Diff metadata, hunk
    headers, removed (`-`) lines and trivial tokens never satisfy the
    gate."""
    return _cites_diff_quote_in_lines(text, _diff_content_lines(diff_text))


_VERIFIED_FIELDS = frozenset(
    {
        "candidate_id",
        "file_path",
        "line_start",
        "line_end",
        "title",
        "description",
        "suggested_fix",
        "severity",
        "category",
        "verification_note",
    }
)
_KILLED_FIELDS = frozenset({"candidate_id", "kill_reason"})
_ESCALATED_FIELDS = frozenset(
    {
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
)
_VERDICT_KEYS = frozenset({"verified", "killed", "escalated"})


def _parse_verifier_payload(content: str) -> Any:
    """json.loads with markdown-fence tolerance.

    Roughly half of observed `invalid_response` verifier faults are a
    well-formed verdict wrapped
    in ``` / ```json fences — transport noise around a contract-shaped
    payload. Strip the fences and parse. Accepted fence grammar: >=3
    backticks, optional json tag (the shapes observed in capture);
    exotically nested fences still fail loud. Genuinely malformed JSON
    (e.g. unescaped quotes inside string values) still raises
    ValueError and stays a typed failure.
    """
    if not isinstance(content, str):
        raise ValueError("verdict content is not a string")
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^`{3,}(?:json)?\s*", "", text)
        text = re.sub(r"\s*`{3,}\s*$", "", text)
    return json.loads(text)


class _VerifierFailure(Exception):
    """One verifier leg failed with a known class: the collector emits
    `verification_failed` (with total stage elapsed latency) and raises
    `FanoutDegraded`. Internal control flow only — never crosses the
    stage boundary."""

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(f"verifier leg failed: {error_class}")


class _InvalidOutput(Exception):
    """Model verdict violated the closed schema or the echo contract.
    Raised during validation; converted to `_VerifierFailure` with the
    uniform `invalid_response` class at the single conversion point."""

    pass


def _require_str(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str):
        raise _InvalidOutput(f"bad {key}")
    return value


def _require_enum(item: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    value = item.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise _InvalidOutput(f"bad {key}")
    return value


def _require_line(item: dict[str, Any], key: str) -> int:
    # Integer 1-based coordinates, bools excluded (same bound as the
    # specialist candidate schema: line_start/line_end < 1 is malformed
    # model output, never forwarded).
    value = item.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise _InvalidOutput(f"bad {key}")
    return value


def _require_title(item: dict[str, Any], key: str = "title") -> str:
    # Non-empty string, at most TITLE_MAX_CHARS (same strict bound as the
    # specialist candidate schema).
    value = item.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > TITLE_MAX_CHARS:
        raise _InvalidOutput(f"bad {key}")
    return value


# Verifier-controlled file paths are interpolated into code-owned bullet
# markup (`path:line`): reject newlines/control chars/backticks so a
# malicious path cannot break the single-line backticked location span.
_UNSAFE_PATH_RE = re.compile(r"[\x00-\x1f\x7f-\x9f`]")


def _require_file_path(item: dict[str, Any], key: str = "file_path") -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _InvalidOutput(f"bad {key}")
    if _UNSAFE_PATH_RE.search(value):
        raise _InvalidOutput(f"bad {key}")
    return value


def _verified_or_escalated_fields(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "file_path": _require_file_path(item),
        "line_start": _require_line(item, "line_start"),
        "line_end": _require_line(item, "line_end"),
        "title": _require_title(item),
        "description": _require_str(item, "description"),
        "suggested_fix": _require_str(item, "suggested_fix"),
        "severity": _require_enum(item, "severity", SEVERITIES),
        "category": _require_enum(item, "category", CATEGORIES),
    }


def _check_verified_item(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != _VERIFIED_FIELDS:
        raise _InvalidOutput("bad verified item")
    return {
        "candidate_id": _require_str(item, "candidate_id"),
        **_verified_or_escalated_fields(item),
        "verification_note": _require_str(item, "verification_note"),
    }


def _check_killed_item(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != _KILLED_FIELDS:
        raise _InvalidOutput("bad killed item")
    return {
        "candidate_id": _require_str(item, "candidate_id"),
        "kill_reason": _require_str(item, "kill_reason"),
    }


def _check_escalated_item(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != _ESCALATED_FIELDS:
        raise _InvalidOutput("bad escalated item")
    return {
        "candidate_id": _require_str(item, "candidate_id"),
        **_verified_or_escalated_fields(item),
        "escalation_reason": _require_str(item, "escalation_reason"),
    }


def _validate_verifier_output(
    payload: Any, known_ids: frozenset[str]
) -> dict[str, list[dict[str, Any]]]:
    """Closed-schema + echo validation.

    Top level is exactly {verified, killed, escalated} arrays; every
    item carries exactly its array's properties (unknown fields fail,
    never forward); every `candidate_id` is echoed exactly once across
    all three arrays — unknown, duplicated, or omitted IDs fail.
    Raises `_InvalidOutput` on any violation.
    """
    if not isinstance(payload, dict) or set(payload) != _VERDICT_KEYS:
        raise _InvalidOutput("bad verdict shape")
    checkers = {
        "verified": _check_verified_item,
        "killed": _check_killed_item,
        "escalated": _check_escalated_item,
    }
    validated: dict[str, list[dict[str, Any]]] = {}
    for key in ("verified", "killed", "escalated"):
        items = payload[key]
        if not isinstance(items, list):
            raise _InvalidOutput(f"bad {key}")
        validated[key] = [checkers[key](item) for item in items]
    seen: dict[str, str] = {}
    for key in ("verified", "killed", "escalated"):
        for item in validated[key]:
            cid = item["candidate_id"]
            if cid in seen or cid not in known_ids:
                raise _InvalidOutput("bad candidate_id echo")
            seen[cid] = key
    if set(seen) != set(known_ids):
        # MUST-echo violation: an assigned ID with no verdict is
        # malformed output — never a silent drop.
        raise _InvalidOutput("incomplete candidate_id echo")
    return validated


def _escalated_from_verified(item: dict[str, Any], note: str) -> dict[str, Any]:
    # Rebuild an escalated item from a verified item's fields, replacing
    # verification_note with escalation_reason (exact _ESCALATED_FIELDS).
    return {
        "candidate_id": item["candidate_id"],
        "file_path": item["file_path"],
        "line_start": item["line_start"],
        "line_end": item["line_end"],
        "title": item["title"],
        "description": item["description"],
        "suggested_fix": item["suggested_fix"],
        "severity": item["severity"],
        "category": item["category"],
        "escalation_reason": note,
    }


def _route_verdict(
    validated: dict[str, list[dict[str, Any]]],
    by_id: Mapping[str, dict[str, Any]],
    diff_text: str,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Apply the evidence gate + kill policy + count re-anchors.

    Evidence gate: a `verified` item stands ONLY when its
    verification_note OPENS with a backticked quote of an added or
    context diff content line (see `_cites_diff_quote`); otherwise it
    reroutes to escalated with the fixed policy marker — never a stack
    failure.

    Kill policy: NO HIGH-severity kill ever stands in code — every HIGH
    kill reroutes to escalated regardless of any quote (the diff is
    attacker-controlled, so a cited quote is not a safety boundary for
    HIGH). MEDIUM/LOW kills stand ONLY with a non-blank kill_reason
    (whitespace cites nothing) — reasonless kills reroute to escalated,
    never fail. Rerouted verified items keep their model-supplied fields
    (including model-reanchored coordinates) with `verification_note`
    replaced by the fixed policy marker; rerouted kills are rebuilt from
    the trusted candidate coordinates (killed items carry none) with the
    model's reason preserved, or the fixed policy marker when there is
    none. No candidate_id is dropped, reordered or duplicated: verified
    stays in model order; escalated keeps its model order followed by
    rerouted verified items then rerouted kills.
    Returns (verdict, reanchored_n) where reanchored_n counts
    verified/escalated items whose coordinates differ from the assigned
    candidate's.
    """
    verdict = {
        "verified": [],
        "killed": [],
        "escalated": list(validated["escalated"]),
    }
    content_lines = _diff_content_lines(diff_text)
    for item in validated["verified"]:
        if _cites_diff_quote_in_lines(item["verification_note"], content_lines):
            verdict["verified"].append(item)
        else:
            verdict["escalated"].append(_escalated_from_verified(item, _UNVERIFIED_REROUTE_NOTE))
    for item in validated["killed"]:
        cid = item["candidate_id"]
        candidate = by_id[cid]
        cited = item["kill_reason"].strip()
        is_high = candidate.get("severity") == "HIGH"
        if is_high:
            # Hard safety boundary: the diff is attacker-controlled, so no
            # quote can authorize killing a HIGH finding. Always escalate.
            reroute = True
        else:
            reroute = not cited
        if reroute:
            verdict["escalated"].append(
                {
                    "candidate_id": cid,
                    "file_path": candidate["file_path"],
                    "line_start": candidate["line_start"],
                    "line_end": candidate["line_end"],
                    "title": candidate["title"],
                    "description": candidate["description"],
                    "suggested_fix": candidate["suggested_fix"],
                    "severity": candidate["severity"],
                    "category": candidate["category"],
                    "escalation_reason": cited or _POLICY_REROUTE_NOTE,
                }
            )
        else:
            verdict["killed"].append({"candidate_id": cid, "kill_reason": item["kill_reason"]})
    reanchored_n = 0
    for item in verdict["verified"] + verdict["escalated"]:
        candidate = by_id[item["candidate_id"]]
        if (
            item["file_path"],
            item["line_start"],
            item["line_end"],
        ) != (
            candidate["file_path"],
            candidate["line_start"],
            candidate["line_end"],
        ):
            reanchored_n += 1
    return verdict, reanchored_n


async def _verifier_coro(
    *,
    loop: asyncio.AbstractEventLoop,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    run_id: str,
    api_key: str,
    model: str,
    endpoint: str,
    verifier_prompt: str,
    diff_text: str,
    read_timeout_s: int,
    effort: str,
    allowed_hosts: frozenset[str] | None,
) -> tuple[dict[str, Any], int, int]:
    """One falsification leg — same authorship discipline as the wave:
    the sync provider call dispatches to the pool while this coroutine,
    on the loop thread, awaits it. Returns (parsed payload, tokens_in,
    tokens_out). Raises `_VerifierFailure` for typed provider faults
    and malformed model output; cancellation (window expiry) propagates
    for the collector to record."""
    try:
        result = await loop.run_in_executor(
            pool,
            functools.partial(
                fn,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompt=verifier_prompt,
                diff_text=diff_text,
                thinking_enabled=True,
                reasoning_effort=effort,
                read_timeout_s=read_timeout_s,
                allowed_hosts=allowed_hosts,
            ),
        )
    except asyncio.CancelledError:
        raise
    except LlmError as exc:
        # Single attempt, NO retry (a 429/1302 here fails fast to the
        # fallback path, same as the wave).
        raise _VerifierFailure(exc.error_class) from None
    except Exception as exc:
        raise _VerifierFailure("unknown") from exc
    try:
        payload = _parse_verifier_payload(result.content)
    except ValueError as exc:
        raise _VerifierFailure("invalid_response") from exc
    return payload, result.prompt_tokens, result.completion_tokens


async def _verify_async(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    api_key: str,
    model: str,
    endpoint: str,
    verifier_prompt: str,
    candidates: list[dict[str, Any]],
    diff_text: str,
    wave_survivors: int,
    events: list[dict[str, Any]],
    read_timeout_s: int,
    effort: str,
    allowed_hosts: frozenset[str] | None,
) -> dict[str, list[dict[str, Any]]]:
    start = time.monotonic()
    by_id = {candidate["candidate_id"]: candidate for candidate in candidates}
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + cfg.verifier_wait_for_s
    # One deliberate re-ask, and only for a fumbled FORMAT: an
    # unparseable or shape-invalid verdict is stochastic model output,
    # not a transport fault — one re-roll turns a per-attempt rate p
    # into ~p². Transport faults
    # (429/1302/timeout) and window expiry still fail fast exactly as
    # before. Both attempts share the stage window deadline, and a
    # re-ask only fires with >=25% of the window remaining — a
    # sliver-budget re-ask pays a full model request for a
    # near-guaranteed timeout. No extra event is emitted — only the
    # final attempt's outcome is recorded, with honest total latency
    # and the accepted leg's token counts.
    validated: dict[str, list[dict[str, Any]]] | None = None
    tokens_in = tokens_out = 0
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            latency_ms = _latency_ms(start)
            events.append(
                verification_failed(error_class="timeout", latency_ms=latency_ms, run_id=run_id)
            )
            raise FanoutDegraded("timeout", "verifier")
        task = loop.create_task(
            _verifier_coro(
                loop=loop,
                pool=pool,
                fn=fn,
                run_id=run_id,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                verifier_prompt=verifier_prompt,
                # The verifier template embeds the fenced-verbatim diff;
                # the user message carries no duplicate copy.
                diff_text="",
                read_timeout_s=read_timeout_s,
                effort=effort,
                allowed_hosts=allowed_hosts,
            )
        )
        _, pending = await asyncio.wait(
            {task}, timeout=remaining, return_when=asyncio.ALL_COMPLETED
        )
        if pending:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            latency_ms = _latency_ms(start)
            events.append(
                verification_failed(error_class="timeout", latency_ms=latency_ms, run_id=run_id)
            )
            raise FanoutDegraded("timeout", "verifier")
        try:
            payload, tokens_in, tokens_out = task.result()
        except _VerifierFailure as exc:
            if (
                exc.error_class == "invalid_response"
                and attempt == 1
                and deadline - time.monotonic() > cfg.verifier_wait_for_s / 4
            ):
                continue
            events.append(
                verification_failed(
                    error_class=exc.error_class,
                    latency_ms=_latency_ms(start),
                    run_id=run_id,
                )
            )
            raise FanoutDegraded(exc.error_class, "verifier") from None
        try:
            validated = _validate_verifier_output(payload, frozenset(by_id))
        except _InvalidOutput:
            if attempt == 1 and deadline - time.monotonic() > cfg.verifier_wait_for_s / 4:
                continue
            latency_ms = _latency_ms(start)
            events.append(
                verification_failed(
                    error_class="invalid_response", latency_ms=latency_ms, run_id=run_id
                )
            )
            raise FanoutDegraded("invalid_response", "verifier") from None
        break
    if validated is None:  # pragma: no cover — attempt 2 always raises or breaks
        raise RuntimeError("verifier attempts exhausted without a verdict")
    verdict, reanchored_n = _route_verdict(validated, by_id, diff_text)
    events.append(
        verification_done(
            survived_n=len(verdict["verified"]),
            killed_n=len(verdict["killed"]),
            escalated_n=len(verdict["escalated"]),
            wave_survivors=wave_survivors,
            latency_ms=_latency_ms(start),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            verified=verdict["verified"],
            killed=verdict["killed"],
            escalated=verdict["escalated"],
            coordinates_reanchored_n=reanchored_n,
            run_id=run_id,
        )
    )
    return verdict


def run_verifier(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    api_key: str,
    model: str,
    endpoint: str,
    verifier_prompt: str,
    candidates: list[dict[str, Any]],
    diff_text: str,
    wave_survivors: int,
    events: list[dict[str, Any]],
    review_fn: Callable[..., ReviewResult] | None = None,
    allowed_hosts: frozenset[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Run the falsification stage: one verifier leg over an explicit
    per-invocation pool (max_workers=1), fresh `asyncio.run` per call,
    closed-schema validation of the model verdict, policy routing.

    `candidates` carry assigned `candidate_id`s (run_fanout's
    post-wave assignment — never model-generated); every ID must be
    echoed exactly once. `wave_survivors` is wave data carried onto the
    `verification_done` event. The socket budget is the
    `_read_timeout_s()` resolution, resolved ONCE here and passed
    explicitly.

    Returns {"verified", "killed", "escalated"}; any leg or validation
    failure emits `verification_failed` and raises `FanoutDegraded`
    for the review closure to catch.
    """
    fn = (
        review_fn
        if review_fn is not None
        else functools.partial(llm.review_diff, session_id=run_id)
    )
    read_timeout_s = llm._read_timeout_s()
    # Env-sourced effort rides stripped.
    effort = cfg.reasoning_effort.strip()
    pool = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix=f"fanout-{run_id[:8]}",
    )
    try:
        return asyncio.run(
            _verify_async(
                run_id=run_id,
                cfg=cfg,
                pool=pool,
                fn=fn,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                verifier_prompt=verifier_prompt,
                candidates=candidates,
                diff_text=diff_text,
                wave_survivors=wave_survivors,
                events=events,
                read_timeout_s=read_timeout_s,
                effort=effort,
                allowed_hosts=allowed_hosts,
            )
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# Synthesizer stage. Title-guard contract: duplicate titles match at
# token Jaccard ≥ 0.6 over lowercased tokens with stopwords removed.
# STOPWORDS is the frozen infrastructure set below — conventional
# English grammar words (multi-char only, so single-letter variable
# names keep their signal), deliberately WITHOUT code-signaling words
# (null, missing, leak, injection, unused, race, check, error, fail,
# ...). The antonym-pair caveat (with/without, before/after… strip
# symmetrically per conventional lists) is accepted residual noise
# inside the conjunctive four-condition rule.
STOPWORDS = frozenset(
    {
        "about",
        "above",
        "across",
        "after",
        "again",
        "against",
        "all",
        "almost",
        "along",
        "already",
        "also",
        "always",
        "among",
        "another",
        "any",
        "anyone",
        "anything",
        "around",
        "because",
        "before",
        "behind",
        "below",
        "between",
        "beyond",
        "both",
        "cannot",
        "could",
        "despite",
        "does",
        "doing",
        "done",
        "down",
        "during",
        "each",
        "either",
        "enough",
        "even",
        "every",
        "everyone",
        "everything",
        "further",
        "having",
        "however",
        "into",
        "itself",
        "moreover",
        "mostly",
        "neither",
        "never",
        "nevertheless",
        "next",
        "nobody",
        "none",
        "nor",
        "not",
        "nothing",
        "now",
        "nowhere",
        "often",
        "otherwise",
        "over",
        "rather",
        "same",
        "several",
        "should",
        "since",
        "some",
        "someone",
        "something",
        "still",
        "such",
        "than",
        "therefore",
        "though",
        "through",
        "toward",
        "towards",
        "under",
        "unless",
        "until",
        "upon",
        "versus",
        "whether",
        "while",
        "within",
        "without",
        "would",
        "an",
        "and",
        "are",
        "was",
        "were",
        "been",
        "being",
        "will",
        "shall",
        "must",
        "might",
        "may",
        "very",
        "much",
        "many",
        "most",
        "more",
        "less",
        "least",
        "only",
        "just",
        "ever",
        "quite",
        "maybe",
        "perhaps",
        "indeed",
        "instead",
        "likewise",
        "anyway",
        "besides",
        "furthermore",
        "hence",
        "thus",
        "accordingly",
        "meanwhile",
        "the",
        "with",
        "from",
        "that",
        "this",
        "these",
        "those",
        "then",
        "there",
        "here",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "what",
        "how",
        "why",
        "them",
        "they",
        "their",
        "theirs",
        "your",
        "yours",
        "our",
        "ours",
        "its",
        "up",
        "out",
        "off",
        "on",
        "in",
        "at",
        "to",
        "of",
        "for",
        "by",
        "as",
        "is",
        "be",
        "am",
        "or",
        "so",
        "too",
        "can",
    }
)

TITLE_SIMILARITY_THRESHOLD = 0.6
_LINE_PROXIMITY = 2

_SEVERITY_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SLOT_RE = re.compile(r"\{\{([A-Za-z_]+)\}\}")


def _title_tokens(title: str) -> frozenset[str]:
    return frozenset(token for token in _TOKEN_RE.findall(title.lower()) if token not in STOPWORDS)


def _title_jaccard(first: str, second: str) -> float:
    left, right = _title_tokens(first), _title_tokens(second)
    union = left | right
    if not union:
        # No positive evidence either way: similarity 0 (never merge on
        # vacuous titles — the guard fails closed toward keeping).
        return 0.0
    return len(left & right) / len(union)


def _norm_path(path: str) -> str:
    cleaned = path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _duplicates(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """Four-condition duplicate predicate: same file AND proximate
    lines AND same category AND similar titles. All four, no shortcuts."""
    return (
        _norm_path(first["file_path"]) == _norm_path(second["file_path"])
        and abs(first["line_start"] - second["line_start"]) <= _LINE_PROXIMITY
        and first["category"] == second["category"]
        and _title_jaccard(first["title"], second["title"]) >= TITLE_SIMILARITY_THRESHOLD
    )


def _severity_rank(severity: Any) -> int:
    # Unknown strings (verifier passthrough) rank 0: they never
    # outrank a known severity; ties keep the anchor.
    return _SEVERITY_RANK.get(severity, 0) if isinstance(severity, str) else 0


def dedupe_findings(
    verified: list[dict[str, Any]], escalated: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Deterministic duplicate merge over verifier survivors.

    Survivors pool in location-major order (path, start, end, category,
    title — fully deterministic regardless of model output order, and
    non-duplicate same-location pairs land adjacent). Each
    item greedily joins the first anchor group it duplicates (anchor
    linkage — no transitive chaining across distant items). Merged
    groups keep the anchor's fields with severity upgraded to the group
    maximum; any-escalated groups stay escalated (the flag never drops
    silently). Merged items carry the kept anchor's fields plus an
    `escalated` bool — nothing else is added or removed.
    """
    flagged = [(dict(item), False) for item in verified]
    flagged += [(dict(item), True) for item in escalated]
    flagged.sort(
        key=lambda pair: (
            _norm_path(pair[0]["file_path"]),
            pair[0]["line_start"],
            pair[0]["line_end"],
            pair[0]["category"],
            pair[0]["title"],
        )
    )
    groups: list[list[dict[str, Any]]] = []
    group_escalated: list[bool] = []
    for item, is_escalated in flagged:
        anchor = None
        for index, group in enumerate(groups):
            if _duplicates(group[0], item):
                anchor = index
                break
        if anchor is None:
            groups.append([item])
            group_escalated.append(is_escalated)
            continue
        group = groups[anchor]
        if _severity_rank(item["severity"]) > _severity_rank(group[0]["severity"]):
            group[0]["severity"] = item["severity"]
        group_escalated[anchor] = group_escalated[anchor] or is_escalated
    merged = []
    for group, is_escalated in zip(groups, group_escalated, strict=True):
        entry = group[0]
        entry["escalated"] = is_escalated
        merged.append(entry)
    return merged


def cap_findings(
    merged: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Cap merged survivors at `DEFAULT_MAX_FINDINGS` (mirrors the
    validate gate's bullet bound, imported from `common.validate`).

    Deterministic selection: severity descending (HIGH, MEDIUM, LOW;
    unknown severities rank 0), stable ties keeping `dedupe_findings`'
    location-major order. Returns (kept, omitted_n) where `kept` keeps the
    dedupe input order (the event/eval-truth list) and contains exactly
    the top-`DEFAULT_MAX_FINDINGS` items by that ranking; `omitted_n` is
    the count of lower-severity items dropped (0 when nothing truncates).
    """
    if len(merged) <= DEFAULT_MAX_FINDINGS:
        return list(merged), 0
    ranked = sorted(
        range(len(merged)), key=lambda index: -_severity_rank(merged[index]["severity"])
    )
    keep = set(ranked[:DEFAULT_MAX_FINDINGS])
    kept = [item for index, item in enumerate(merged) if index in keep]
    return kept, len(merged) - len(kept)


# ASCII/C1 control characters never belong in one-line bullet fields:
# they are stripped before whitespace collapse so no field can smuggle
# line breaks or terminal controls into code-owned markup.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _one_line(text: Any) -> str:
    # Single-line bullets: the scorer counts wrapped continuations as
    # unparsable, so collapse all whitespace runs (titles, descriptions
    # and fixes are model-controlled free text).
    return re.sub(r"\s+", " ", _CONTROL_CHARS_RE.sub(" ", str(text))).strip()


def _safe_field(text: Any) -> str:
    """Single-line field safe inside code-owned bullet markup: control
    chars collapsed/stripped and backticks removed so `severity` cannot
    break the `[SEVERITY]` token and `file_path:line` cannot close its
    inline code span or start a new line/bullet/heading."""
    return _one_line(text).replace("`", "")


def render_findings_section(merged: list[dict[str, Any]], *, omitted_n: int = 0) -> str:
    """Render the exact `## Findings` section.

    One `- [SEVERITY] \\`path:line\\` — title. Description. Fix: …`
    bullet per merged item, backticked location (the scorer REQUIRES
    backticked `path:LINE` — unbackticked locations parse as
    unparsable), the `[Requires Verification]` marker on any escalated
    item: an UNMERGED escalated item renders at its ORIGINAL severity;
    a merged group renders at group-max severity (the merge rule wins
    for the bullet) and keeps the marker (the flag never drops).
    Empty input renders the
    single-pass sentinel sentence (the scorer skips it: zero findings,
    zero unparsable). When `omitted_n > 0` (post-`cap_findings`
    truncation), one code-owned NON-BULLET note line records how many
    additional findings were omitted (never matches validate's
    `^\\s*[-*]\\s+\\S` bullet regex, never carries verification markers).
    The note says "additional", never "lower-severity": stable ties at
    the cap can drop a same-severity item, so "lower-severity" would be
    false.

    Publication order (2026-10-23): severity descending (HIGH, MEDIUM,
    LOW). The sort is stable and keyed on severity rank alone, so ties
    keep the input order — which for every production caller is
    `cap_findings`' kept list (dedupe's location-major order, path then
    line), giving severity-major with a location tiebreak. Unknown
    severities rank 0 (`_severity_rank`) and render after every known
    severity, in their original relative order. This reorders ONLY the
    rendered bullets: `merged` itself (the event/eval-truth list) is
    not mutated.
    """
    if not merged:
        return "## Findings\n\nNo significant issues found.\n"
    ordered = sorted(merged, key=lambda item: -_severity_rank(item["severity"]))
    lines = ["## Findings", ""]
    for item in ordered:
        marker = "[Requires Verification] " if item.get("escalated") else ""
        severity = _safe_field(item["severity"])
        location = f"{_safe_field(item['file_path'])}:{_safe_field(item['line_start'])}"
        lines.append(
            f"- [{severity}] `{location}`"
            f" — {marker}{_one_line(item['title'])}. {_one_line(item['description'])}"
            f" Fix: {_one_line(item['suggested_fix'])}."
        )
    if omitted_n > 0:
        noun = "finding" if omitted_n == 1 else "findings"
        lines.append(f"Note: {omitted_n} additional {noun} omitted from this comment.")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class SynthResult:
    """Synthesizer outcome: the code-assembled canonical comment (the
    model's Summary + Risk Notes spliced around the code-rendered
    `## Findings` section), the deterministic capped merged findings JSON
    (event + eval truth), and the duplicate-drop count (`survivors −
    deduped`, independent of the finding cap)."""

    comment: str
    merged: list[dict[str, Any]]
    dropped_as_duplicate_n: int
    findings_omitted_n: int = 0


class _SynthFailure(Exception):
    """One synthesizer leg failed with a known class: the collector
    emits `synthesizer_failed` and raises `FanoutDegraded`. Internal
    control flow only — never crosses the stage boundary."""

    def __init__(self, error_class: str, latency_ms: int) -> None:
        self.error_class = error_class
        self.latency_ms = latency_ms
        super().__init__(f"synthesizer leg failed: {error_class}")


def _render_residuals(residuals: list[str]) -> str:
    # Empty residuals substitute as the empty string.
    return "\n".join(f"- {residual}" for residual in residuals)


def _fill_prompt(template: str, values: Mapping[str, str]) -> str:
    # Single-pass slot substitution (payload-literal safety):
    # replacements never re-scan each other, so finding/residual text
    # containing slot-looking markers cannot hijack the template.
    # Unknown slots pass through untouched (tolerant — each assembly
    # owns its slots; only the caller's keys fill).
    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return _SLOT_RE.sub(replace, template)


async def _synth_coro(
    *,
    loop: asyncio.AbstractEventLoop,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    prompt: str,
    read_timeout_s: int,
    effort: str,
    api_key: str,
    model: str,
    endpoint: str,
    allowed_hosts: frozenset[str] | None,
) -> tuple[str, int, int]:
    """One synthesizer leg — same authorship discipline as the wave:
    the sync provider call dispatches to the pool while this coroutine,
    on the loop thread, awaits it. Returns (model reply carrying only
    `## Summary` + `## Risk Notes`, tokens_in, tokens_out); the collector
    parses and splices the code-rendered Findings section. Raises
    `_SynthFailure`; cancellation propagates for the collector to
    record."""
    start = time.monotonic()
    try:
        result = await loop.run_in_executor(
            pool,
            functools.partial(
                fn,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompt=prompt,
                # The synthesizer has no diff access (the prompt feeds it
                # the rendered findings section + residuals only; the
                # model emits Summary/Risk Notes) — empty user content is
                # the faithful argument; review_diff requires diff_text.
                diff_text="",
                thinking_enabled=True,
                reasoning_effort=effort,
                read_timeout_s=read_timeout_s,
                allowed_hosts=allowed_hosts,
            ),
        )
    except asyncio.CancelledError:
        raise
    except LlmError as exc:
        raise _SynthFailure(exc.error_class, _latency_ms(start)) from None
    except Exception as exc:
        raise _SynthFailure("unknown", _latency_ms(start)) from exc
    return result.content, result.prompt_tokens, result.completion_tokens


_SYNTH_HEADING_RE = re.compile(r"^[ \t]{0,3}##[ \t]+(.+?)[ \t]*$", re.MULTILINE)
# Any CommonMark ATX heading line (1-6 #'s, optional <=3 leading spaces/
# tabs, optional blockquote prefix) — used to reject headings beyond the
# two contract headings (`# Evil`, `### Sub`, ` ## Findings`, `> # x`).
_SYNTH_ANY_HEADING_RE = re.compile(r"^[ \t]{0,3}(?:>[ \t]*)*#{1,6}(?:[ \t].*)?$", re.MULTILINE)
# Backtick or tilde CommonMark fence line (optionally blockquote-prefixed).
_SYNTH_FENCE_RE = re.compile(r"^[ \t]{0,3}(?:>[ \t]*)*(?:`{3,}|~{3,})", re.MULTILINE)
# CommonMark setext heading underline (`===` / `---`) on its own line,
# optionally blockquote-prefixed (`> --------`, nested `> > ---`); up to
# 4 spaces/tabs after each `>` are tolerated at any depth (`>  --------`,
# `> \t--------`) since the blockquote content may itself be indented.
# Rejected when it immediately follows non-blank (quoted or unquoted)
# content, so `Findings\n---`, `Title\n===`, or `> Findings\n> ---` can
# never render as a heading in the published comment.
_SYNTH_BLOCKQUOTE_PREFIX_RE = re.compile(r"^[ \t]{0,3}(?:>[ \t]{0,4})*")
_SYNTH_SETEXT_UNDERLINE_RE = re.compile(r"^[ \t]{0,3}(?:>[ \t]{0,4})*(?:=+|-+)[ \t]*$")


def _has_setext_underline(content: str) -> bool:
    previous_non_blank = False
    for line in content.splitlines():
        if previous_non_blank and _SYNTH_SETEXT_UNDERLINE_RE.match(line):
            return True
        without_quote_prefix = _SYNTH_BLOCKQUOTE_PREFIX_RE.sub("", line)
        previous_non_blank = bool(without_quote_prefix.strip())
    return False


def _parse_synth_sections(content: str) -> tuple[str, str] | None:
    """Split a synthesizer reply into (summary, risk_notes).

    Contract: the model emits ONLY `## Summary` and `## Risk Notes` (code
    owns `## Findings`), never wrapping them in a markdown fence. Returns
    None when a fence line appears anywhere (backtick or tilde, optionally
    indented/blockquote-prefixed — leading fence wrapping the reply or a
    closing fence that would otherwise leak into Risk Notes), when a
    setext heading underline follows any non-blank line, when either
    heading is missing, out of order, empty-bodied, or when any other
    CommonMark ATX heading line appears anywhere (indented headings and
    `#`/`###` headings included; a stale model still echoing a
    `## Findings` section is unparseable under this contract — degrade,
    never splice duplicate findings)."""
    if not isinstance(content, str):
        return None
    if _SYNTH_FENCE_RE.search(content):
        return None
    if _has_setext_underline(content):
        return None
    headings = list(_SYNTH_HEADING_RE.finditer(content))
    atx_headings = list(_SYNTH_ANY_HEADING_RE.finditer(content))
    if len(headings) != 2 or len(atx_headings) != 2:
        return None
    if [(m.start(), m.end()) for m in atx_headings] != [(m.start(), m.end()) for m in headings]:
        return None
    summary_head, risk_head = headings
    if summary_head.group(1).strip() != "Summary":
        return None
    if risk_head.group(1).strip() != "Risk Notes":
        return None
    summary = content[summary_head.end() : risk_head.start()].strip()
    risk_notes = content[risk_head.end() :].strip()
    if not summary or not risk_notes:
        return None
    return summary, risk_notes


def _compose_canonical_comment(summary: str, findings_section: str, risk_notes: str) -> str:
    """Code-owned canonical comment: sanitized model Summary, Findings,
    and Risk Notes — exactly the three sections in the order
    `validate_comment` requires."""
    safe_summary = _neutralize_section(summary)
    safe_findings = _neutralize_section(findings_section)
    safe_risk_notes = _neutralize_section(risk_notes)
    return (
        f"## Summary\n\n{safe_summary}\n\n{safe_findings.rstrip()}\n\n"
        f"## Risk Notes\n\n{safe_risk_notes}\n"
    )


def _prepare_findings(
    verified: list[dict[str, Any]], escalated: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str, int, int]:
    """Deterministic findings pipeline: dedupe → cap → render.
    Returns (merged, findings_section, dropped_as_duplicate_n,
    omitted_n) where `merged` is the capped truth list consistent with
    the rendered bullets and `omitted_n` is the cap truncation count."""
    deduped = dedupe_findings(verified, escalated)
    dropped_as_duplicate_n = (len(verified) + len(escalated)) - len(deduped)
    merged, omitted_n = cap_findings(deduped)
    section = render_findings_section(merged, omitted_n=omitted_n)
    return merged, section, dropped_as_duplicate_n, omitted_n


async def _synth_async(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    pool: ThreadPoolExecutor,
    fn: Callable[..., ReviewResult],
    prompt: str,
    findings_section: str,
    merged: list[dict[str, Any]],
    dropped_as_duplicate_n: int,
    findings_omitted_n: int,
    read_timeout_s: int,
    effort: str,
    api_key: str,
    model: str,
    endpoint: str,
    allowed_hosts: frozenset[str] | None,
    events: list[dict[str, Any]],
) -> SynthResult:
    start = time.monotonic()
    loop = asyncio.get_running_loop()
    task = loop.create_task(
        _synth_coro(
            loop=loop,
            pool=pool,
            fn=fn,
            prompt=prompt,
            read_timeout_s=read_timeout_s,
            effort=effort,
            api_key=api_key,
            model=model,
            endpoint=endpoint,
            allowed_hosts=allowed_hosts,
        )
    )
    _, pending = await asyncio.wait(
        {task}, timeout=cfg.synthesizer_wait_for_s, return_when=asyncio.ALL_COMPLETED
    )
    if pending:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        latency_ms = _latency_ms(start)
        events.append(
            synthesizer_failed(
                error_class="timeout",
                latency_ms=latency_ms,
                tokens_in=0,
                tokens_out=0,
                run_id=run_id,
            )
        )
        raise FanoutDegraded("timeout", "synthesizer")
    try:
        model_comment, tokens_in, tokens_out = task.result()
    except _SynthFailure as exc:
        events.append(
            synthesizer_failed(
                error_class=exc.error_class,
                latency_ms=exc.latency_ms,
                tokens_in=0,
                tokens_out=0,
                run_id=run_id,
            )
        )
        raise FanoutDegraded(exc.error_class, "synthesizer") from None
    # Contract parse: the model owns Summary + Risk Notes only; code
    # owns Findings. An unparseable reply is a typed stage failure so the
    # worker falls back to single-pass (never a silently malformed
    # canonical comment).
    parsed = _parse_synth_sections(model_comment)
    if parsed is None:
        events.append(
            synthesizer_failed(
                error_class="invalid_response",
                latency_ms=_latency_ms(start),
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                run_id=run_id,
            )
        )
        raise FanoutDegraded("invalid_response", "synthesizer")
    summary, risk_notes = parsed
    comment = _compose_canonical_comment(summary, findings_section, risk_notes)
    events.append(
        review_synthesized(
            findings_merged_n=len(merged),
            dropped_as_duplicate_n=dropped_as_duplicate_n,
            findings_omitted_n=findings_omitted_n,
            latency_ms=_latency_ms(start),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            findings=merged,
            run_id=run_id,
        )
    )
    return SynthResult(
        comment=comment,
        merged=merged,
        dropped_as_duplicate_n=dropped_as_duplicate_n,
        findings_omitted_n=findings_omitted_n,
    )


def run_synthesizer(
    *,
    run_id: str,
    cfg: MultiAgentConfig,
    api_key: str,
    model: str,
    endpoint: str,
    synth_prompt: str,
    verified: list[dict[str, Any]],
    escalated: list[dict[str, Any]],
    residuals: list[str] | None = None,
    review_fn: Callable[..., ReviewResult] | None = None,
    allowed_hosts: frozenset[str] | None = None,
    events: list[dict[str, Any]],
) -> SynthResult:
    """Run the synthesis stage: deterministic duplicate merge + finding
    cap, exact code-owned `## Findings` rendering into the prompt (model
    input for Summary/Risk Notes), one comment leg, code-spliced
    canonical comment, `review_synthesized` event with code-exact counts.

    `verified`/`escalated` are the verifier's finding-shaped items;
    `residuals` are accepted-residual lines (the flow feeds them to the
    synthesizer — raw lines here, never the loader). `synth_prompt` is the
    template carrying `{{FINDINGS_SECTION}}` + `{{ACCEPTED_RESIDUALS}}`
    slots (NO `{{DIFF}}` — the flow feeds the synthesizer no diff; the
    summary derives solely from the findings). The model emits ONLY
    `## Summary` and `## Risk Notes`; code splices the rendered Findings
    section between them. Empty survivors still run the leg (uniform
    behavior): merged is empty, the section is the sentinel, counts
    zeroed.

    Returns `SynthResult`; any leg failure or unparseable model reply
    emits `synthesizer_failed` and raises `FanoutDegraded` for the review
    closure to catch.
    """
    merged, findings_section, dropped_as_duplicate_n, findings_omitted_n = _prepare_findings(
        verified, escalated
    )
    prompt = _fill_prompt(
        synth_prompt,
        {
            "FINDINGS_SECTION": findings_section,
            "ACCEPTED_RESIDUALS": _render_residuals(residuals or []),
        },
    )
    fn = (
        review_fn
        if review_fn is not None
        else functools.partial(llm.review_diff, session_id=run_id)
    )
    read_timeout_s = llm._read_timeout_s()
    # Env-sourced effort rides stripped.
    effort = cfg.reasoning_effort.strip()
    pool = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix=f"fanout-{run_id[:8]}",
    )
    try:
        return asyncio.run(
            _synth_async(
                run_id=run_id,
                cfg=cfg,
                pool=pool,
                fn=fn,
                prompt=prompt,
                findings_section=findings_section,
                merged=merged,
                dropped_as_duplicate_n=dropped_as_duplicate_n,
                findings_omitted_n=findings_omitted_n,
                read_timeout_s=read_timeout_s,
                effort=effort,
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                allowed_hosts=allowed_hosts,
                events=events,
            )
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# Prompt assembly + nonced injection delimiters (ARCHITECTURE.md §5.2).
#
# Pure string mechanics: each function takes template + data and returns
# one model-visible prompt string.
#
# Nonce freshness: one fresh nonce per model-visible prompt string (no
# cross-string reuse ever); within a string each nonced block binds its
# OWN nonce so every nonce appears EXACTLY TWICE (its own open/close
# tags). A verifier prompt therefore carries one nonce (candidates only;
# specialist reasoning excerpts are never sent to the verifier), a
# synthesizer prompt one (reasoning), specialist prompts none.
# Collision re-rolls are deliberately absent: at 2^-64 per string the
# check would be theater, and boundary-break DETECTION belongs to the
# sequencer (which owns the nonce and the content together), never to
# assembly.
#
# The diff is fenced-verbatim (plain ``` fences, exact bytes — never
# escaped, never stripped; one structural newline separates content
# from the closer). It is NEVER nonced: nonces bind to stage-boundary
# <<<>>> blocks only, and specialists receive the diff un-nonced.


def new_nonce() -> str:
    """One 64-bit hex stage nonce (ARCHITECTURE.md §5.2):
    `secrets.token_hex(8)`."""
    return secrets.token_hex(8)


def candidate_findings_block(*, candidates: list[dict[str, Any]], nonce: str) -> str:
    """Wrap verifier candidates in the nonced stage-boundary block
    (ARCHITECTURE.md §5.2 tags). Compact JSON encoding;
    the contract is round-trip (`json.loads` recovers the structures),
    not byte-identity — byte-verbatim is the DIFF's pin, not this
    block's."""
    body = json.dumps(candidates, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return (
        f'<<<CANDIDATE_FINDINGS nonce="{nonce}">>>\n'
        f"{body}\n"
        f'<<<END_CANDIDATE_FINDINGS nonce="{nonce}">>>'
    )


def reasoning_block(*, excerpts: list[tuple[str, str | None]], nonce: str) -> str:
    """Wrap specialist reasoning excerpts (ARCHITECTURE.md §5.2 tags).
    Present excerpts only (absent reasoning emits no entry — reasoning
    renders when present); the block itself is ALWAYS emitted (uniform shape —
    the synthesizer prompt carries exactly one reasoning block even with
    an empty body; the verifier never receives excerpts). Excerpt bytes
    ride verbatim."""
    body = "\n".join(f"[{specialty}]\n{excerpt}" for specialty, excerpt in excerpts if excerpt)
    return (
        f'<<<SPECIALIST_REASONING nonce="{nonce}">>>\n'
        f"{body}\n"
        f'<<<END_SPECIALIST_REASONING nonce="{nonce}">>>'
    )


def _fenced_verbatim(diff_text: str) -> str:
    # Four-backtick fence (CommonMark): a closing fence must be at least
    # as long as the opening one, so a diff containing ``` lines cannot
    # close the fence early. The pins still hold (verbatim, fenced, no
    # escaping/mutation — fence length is unpinned). Residual: a diff
    # line carrying 4+ backticks could still close it — accepted.
    return "````\n" + diff_text + "\n````"


def assemble_specialist_prompt(
    *, template: str, diff_text: str, residuals: list[str] | None = None
) -> str:
    """Fill a specialist template: fenced-verbatim diff + rendered
    residuals (shared `_render_residuals`: bullets, empty → ""). No
    nonce anywhere — specialists never see delimiter machinery."""
    return _fill_prompt(
        template,
        {
            "DIFF": _fenced_verbatim(diff_text),
            "ACCEPTED_RESIDUALS": _render_residuals(residuals or []),
        },
    )


def assemble_verifier_prompt(
    *,
    template: str,
    candidates: list[dict[str, Any]],
    diff_text: str,
) -> str:
    """Fill a verifier template (nonced candidates block + fenced diff).
    One fresh nonce, never shared across strings. Specialist reasoning
    excerpts are NEVER sent to the verifier (blindness: it checks the
    candidates against the diff alone, not specialist narration), so no
    reasoning block is appended. No residuals: the flow does not feed
    the verifier residuals."""
    return _fill_prompt(
        template,
        {
            "CANDIDATE_FINDINGS": candidate_findings_block(
                candidates=candidates, nonce=new_nonce()
            ),
            "DIFF": _fenced_verbatim(diff_text),
        },
    )


def assemble_synth_prompt(
    *,
    template: str,
    findings_section: str,
    residuals: list[str] | None = None,
    excerpts: list[tuple[str, str | None]],
) -> str:
    """Fill a synthesizer template (rendered `## Findings` section the
    model reads to write `## Summary`/`## Risk Notes`, + residuals), then
    append the nonced reasoning block. One fresh nonce. (Run_synth fills
    the same two slots internally for its leg; this assembly adds the
    reasoning block the stage signature cannot carry — the sequencer
    composes them. That internal fill is single-pass within itself, but
    its TEMPLATE is this pre-filled prompt, so payload-embedded slot
    markers CAN be re-scanned there — prompt duplication only; verdict/
    event truth rides params, never the prompt.)"""
    filled = _fill_prompt(
        template,
        {
            "FINDINGS_SECTION": findings_section,
            "ACCEPTED_RESIDUALS": _render_residuals(residuals or []),
        },
    )
    return filled + "\n" + reasoning_block(excerpts=excerpts, nonce=new_nonce())


# Sequencer assembly.
#
# `run_fanout` composes the existing stage surfaces above — no
# stage-signature changes.


def _remaining_ms(context: Any) -> int | None:
    """Read Lambda remaining time in ms (threaded as in the
    single-pass path — `context.get_remaining_time_in_millis`).

    Fail-closed: a missing/unreadable/non-numeric/non-finite (NaN/Inf)
    clock yields `None`, and every budget gate treats `None` as
    exhausted — degrade, never proceed blind.
    """
    get_remaining = getattr(context, "get_remaining_time_in_millis", None)
    if not callable(get_remaining):
        return None
    try:
        remaining = get_remaining()
    except Exception:
        return None
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    if isinstance(remaining, float) and not math.isfinite(remaining):
        return None
    return int(remaining)


def run_fanout(
    diff_result: DiffResult,
    residuals: list[str] | None,
    cfg: MultiAgentConfig,
    context: Any,
    *,
    run_id: str,
    api_key: str,
    model: str,
    endpoint: str,
    events: list[dict[str, Any]],
    specialist_templates: Mapping[str, str],
    verifier_template: str,
    synth_template: str,
    file_lengths: Mapping[str, int] | None = None,
    review_fn: Callable[..., ReviewResult] | None = None,
    allowed_hosts: frozenset[str] | None = None,
) -> str:
    """Run the full multi-agent pipeline; return the comment body.

    `diff_result` is the worker's budgeted `DiffResult` (rendered here via
    the existing `render_diff_text` machinery — specialists and the
    verifier see the same bytes as the single-pass path); `residuals` are
    parsed accepted-residual lines (`[]` until populated); `cfg` is the
    immutable multi-agent knob snapshot (budgets ride here); `context` is
    the Lambda context (remaining-time source, re-sampled per stage
    boundary). Credentials (`api_key`/`model`/`endpoint`) ride as explicit
    keyword snapshots — immutable strings, never re-read, never mutated.
    `events` is caller-owned; every entry is appended by the stages on
    the loop thread — this sequencer appends none of its own (the review
    closure owns `review_started`/`degraded_to_single_pass`). Templates
    are caller-provided text (production threads the `prompts/*.md`
    files; tests inject sentinels) — this module stays I/O-free.

    Sequence: cumulative budget gate (wave + verifier + synth + margin)
    → wave (`assemble_specialist_prompt` per specialty, nonce-free) →
    post-wave clamp-and-flag per specialty (`clamp_to_post_image`,
    backfilled onto that specialty's own `agent_completed` event) +
    `{specialty}:{index}` ID assignment (index = position in that
    specialist's findings array) + location sort (deterministic chain
    order) → budget gate (verifier + synth + margin) → verifier
    (`assemble_verifier_prompt`: one fresh nonce, no specialist reasoning)
    → budget gate (synth + margin) → synthesizer (deterministic
    `dedupe_findings` + `cap_findings` + `render_findings_section`
    pre-render composed via `assemble_synth_prompt`: one fresh nonce; the
    model writes only `## Summary`/`## Risk Notes` and code splices the
    rendered `## Findings` between them).

    Nonce authority: every nonce in the pipeline originates in this
    module's `assemble_*` composition during this call — fresh per
    invocation, never shared across prompt strings, specialists
    nonce-free end-to-end (ARCHITECTURE.md §5.2).

    Fail-fast: any leg failure propagates its `FanoutDegraded` unchanged
    (reason + failed_stage from the stage) — no re-sampling, no
    in-invocation retry; all retry ownership stays with the SQS queue.
    Budget exhaustion raises `FanoutDegraded("insufficient_budget",
    <upcoming stage>)` — reason strings are determined (the budget
    arithmetic is pinned, not the strings) with no event emitted (the
    closure emits the terminal event).

    Clamp posture: specialist coordinates are clamped post-wave;
    verifier output is ACCEPTED WITH DOCUMENTATION (clamping is pinned
    for specialist coordinates only; `## Findings` fidelity is now
    code-owned — spliced by `_compose_canonical_comment` from the
    rendered section, never model-rendered).
    """
    lengths = dict(file_lengths) if file_lengths else {}
    diff_text = render_diff_text(diff_result)

    remaining = _remaining_ms(context)
    if remaining is None or not wave_budget_ok(remaining, cfg):
        raise FanoutDegraded("insufficient_budget", "wave")

    system_prompts = {
        specialty: assemble_specialist_prompt(
            template=template, diff_text=diff_text, residuals=residuals
        )
        for specialty, template in specialist_templates.items()
    }
    survivors = run_wave(
        run_id=run_id,
        cfg=cfg,
        api_key=api_key,
        model=model,
        endpoint=endpoint,
        system_prompts=system_prompts,
        diff_text=diff_text,
        specialties=tuple(specialist_templates),
        events=events,
        review_fn=review_fn,
        allowed_hosts=allowed_hosts,
    )

    completed_by_specialty = {
        event.get("specialty"): event for event in events if event.get("type") == "agent_completed"
    }
    candidates: list[dict[str, Any]] = []
    for survivor in survivors:
        clamped = clamp_to_post_image(survivor.findings, lengths)
        completed = completed_by_specialty.get(survivor.specialty)
        if completed is not None:
            completed["findings"] = clamped.findings
            completed["coordinates_clamped_n"] = clamped.clamped_n
        for index, item in enumerate(clamped.findings):
            entry = dict(item)
            entry["candidate_id"] = make_candidate_id(survivor.specialty, index)
            candidates.append(entry)
    candidates.sort(
        key=lambda entry: (
            entry["file_path"],
            entry["line_start"],
            entry["line_end"],
            entry["candidate_id"],
        )
    )
    excerpts = [(survivor.specialty, survivor.reasoning_excerpt) for survivor in survivors]

    remaining = _remaining_ms(context)
    if remaining is None or not verifier_budget_ok(remaining, cfg):
        raise FanoutDegraded("insufficient_budget", "verifier")
    verifier_prompt = assemble_verifier_prompt(
        template=verifier_template,
        candidates=candidates,
        diff_text=diff_text,
    )
    verdict = run_verifier(
        run_id=run_id,
        cfg=cfg,
        api_key=api_key,
        model=model,
        endpoint=endpoint,
        verifier_prompt=verifier_prompt,
        candidates=candidates,
        diff_text=diff_text,
        wave_survivors=len(survivors),
        events=events,
        review_fn=review_fn,
        allowed_hosts=allowed_hosts,
    )

    remaining = _remaining_ms(context)
    if remaining is None or not synthesizer_budget_ok(remaining, cfg):
        raise FanoutDegraded("insufficient_budget", "synthesizer")
    _merged, findings_section, _dropped, _omitted = _prepare_findings(
        verdict["verified"], verdict["escalated"]
    )
    synth_prompt = assemble_synth_prompt(
        template=synth_template,
        findings_section=findings_section,
        residuals=residuals,
        excerpts=excerpts,
    )
    result = run_synthesizer(
        run_id=run_id,
        cfg=cfg,
        api_key=api_key,
        model=model,
        endpoint=endpoint,
        synth_prompt=synth_prompt,
        verified=verdict["verified"],
        escalated=verdict["escalated"],
        residuals=residuals,
        events=events,
        review_fn=review_fn,
        allowed_hosts=allowed_hosts,
    )
    return result.comment
