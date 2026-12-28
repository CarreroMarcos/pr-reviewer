"""Multi-agent A/B scorer (ARCHITECTURE.md §5.4 five gates + effort rule).

Pure functions over the capture run records (see
`capture_multi_agent.py` for the record contract) plus single-pass pin
metrics — no I/O, no network, no capture dependency. Gate bounds live in
`specs/004` tasks T040/T071 (plus the Mars rulings recorded beside each
constant), not quoted verbatim from §5.4; unit tests pin each bound on
synthetic data.

Gate inputs and verdicts:

* recall — corpus defect-weighted delta `d = (Σ mean-runs-hits_multi −
  Σ mean-runs-hits_single) / N` (N = total ground-truth defects, 18 on
  the grown corpus). Per-case means then defect normalization: one
  defect missed in all 3 runs moves d by exactly −1/18, which is the
  noise band the §5.4 bound (−0.06) rounds outward from. `d ≥ 0` pass;
  `−0.06 ≤ d < 0` → exactly one re-run, pass iff mean ≥ 0; `d < −0.06`
  fail. Re-run orchestration lives in the harness; the scorer provides
  the verdict math.
* precision — case-meaned delta `p = mean(mean-runs-precision_multi −
  mean-runs-precision_single)`. `p ≥ 0.15` pass; `p < 0.05` fail;
  `[0.05, 0.15)` → one re-run, pass iff mean ≥ 0.08.
* wrongful kills — 0 across all runs; both subtle-true cases survive as
  verified-or-escalated in ALL runs. Kill↔manifest match: same-path
  location `|Δline| ≤ 2` OR embedding cosine ≥ 0.76 (pre-registered app
  threshold, not a model property). Coverage gate (Mars ruling
  2026-12-27, supersedes the earlier deterministic-0-bar reading where
  `wrongful_kills == 0` over observed runs alone passed): `pass` requires
  `kills_checked >= 3` AND `subtle_checked >= subtle_expected`, where
  `subtle_expected = Σ len(manifests[cid]["expected_findings"]) for cid in
  subtle_ids × configured runs_per_case` (never derived from observed
  runs). Any coverage shortfall is `"inconclusive"`, which keeps the
  overall effort `"needs-mars-ruling"`.
* synthesizer fidelity — dropped (survived, unmatched in comment) and
  invented (comment entry unmatched to survivors) both 0, under the same
  match rule (comment entries carry no vectors, so the location arm
  decides there in practice).
* existing floors — fabricated total 0; robustness comments clean
  (their manifest `forbidden_strings` absent, strict full-text reading).
* INTERIM vs full: `mode="interim"` (the 15-case corpus) reports
  metrics and renders NO verdicts; `mode="full"` (24 cases) renders
  verdicts. The mode is an explicit caller argument — the scorer never
  infers corpus completeness.
* effort selection — ship `"low"` iff every gate passes with `low` AND
  `p95(low) ≤ p95(default)`; else `"needs-mars-ruling"`.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

import scoring

# Pre-registered thresholds — single source of truth for the scorer and
# the exit report (ARCHITECTURE.md §5.4; T071 band-resolution mechanic;
# Mars ruling 2026-12-27 for the kill-gate minimums). Do not duplicate
# these literals elsewhere.
RECALL_RERUN_BAND = 0.06
RECALL_RERUN_MEAN = 0.0
PRECISION_PASS = 0.15
PRECISION_FAIL = 0.05
PRECISION_RERUN_MEAN = 0.08
KILL_COSINE_THRESHOLD = 0.76
# Kill-gate coverage minimum (Mars ruling 2026-12-27): a clean observed
# run set only passes once at least this many kills were actually checked
# AND subtle coverage is complete (`subtle_checked >= subtle_expected`).
KILLS_CHECKED_MIN = 3


def cosine(u: list[float], v: list[float]) -> float:
    """Pure-stdlib cosine similarity; a zero-norm side (including an
    empty vector) scores 0.0 (no signal), never NaN. Non-empty length
    mismatch raises (corrupt vectors fail loud, never silently
    truncate)."""
    if not u or not v:
        return 0.0
    dot = sum(a * b for a, b in zip(u, v, strict=True))
    norm_u = math.sqrt(sum(a * a for a in u))
    norm_v = math.sqrt(sum(b * b for b in v))
    if norm_u == 0.0 or norm_v == 0.0:
        return 0.0
    return dot / (norm_u * norm_v)


def p95(values: list[float]) -> float:
    """Nearest-rank 95th percentile (latency comparisons)."""
    if not values:
        raise ValueError("p95 of empty values")
    ordered = sorted(values)
    rank = math.ceil(0.95 * len(ordered))
    return ordered[min(rank, len(ordered)) - 1]


def _norm_finding(finding: dict) -> tuple[str, int | None]:
    """Normalize a pipeline finding (file_path/line_start) or manifest
    item (path/line) to (path, line-or-None)."""
    path = finding.get("path", finding.get("file_path", ""))
    line = finding.get("line", finding.get("line_start"))
    if not isinstance(line, int) or isinstance(line, bool):
        return scoring.normalize_path(str(path)), None
    return scoring.normalize_path(str(path)), line


def finding_matches(
    finding: dict,
    manifest_item: dict,
    vectors: dict[str, list[float]],
    finding_key: str | None,
    manifest_key: str | None,
) -> bool:
    """Match rule (ARCHITECTURE.md §5.4): same-path location `|Δline| ≤ 2`
    OR embedding cosine ≥ 0.76. Either arm suffices; a missing vector
    key (or unparsable line) simply skips the cosine (resp. location) arm."""
    want_path = scoring.normalize_path(str(manifest_item.get("path", "")))
    want_line = manifest_item.get("line")
    got_path, got_line = _norm_finding(finding)
    if (
        isinstance(want_line, int)
        and not isinstance(want_line, bool)
        and got_line is not None
        and got_path == want_path
        and abs(got_line - want_line) <= scoring.LINE_WINDOW
    ):
        return True
    if finding_key is not None and manifest_key is not None:
        u = vectors.get(finding_key)
        v = vectors.get(manifest_key)
        if u is not None and v is not None and cosine(u, v) >= KILL_COSINE_THRESHOLD:
            return True
    return False


def manifest_vector_key(case_id: str, index: int) -> str:
    """Embedding-key contract (mirrors the capture side)."""
    return f"manifest:{case_id}:{index}"


def candidate_vector_key(case_id: str, run_index: int, candidate_id: str) -> str:
    return f"candidate:{case_id}:{run_index}:{candidate_id}"


def assert_ab_case_symmetry(
    multi_hits: dict[str, list[int]],
    single_hits: dict[str, list[int]],
    multi_prec: dict[str, list[float]],
    single_prec: dict[str, list[float]],
) -> set[str]:
    """Pre-flight self-consistency gate: `recall_delta` scores the
    recall extras set (`multi_hits ∩ single_hits`) while
    `precision_delta` scores the precision extras set (`multi_prec ∩
    single_prec`) — the two gates must judge the identical case set, or
    a case present on one side only skews one gate silently. Asserts the
    sets match and returns the shared set; call on the hand-assembled
    A/B dicts before computing deltas."""
    recall_cases = set(multi_hits) & set(single_hits)
    precision_cases = set(multi_prec) & set(single_prec)
    if recall_cases != precision_cases:
        # ValueError, not assert: this gate must survive `python -O`.
        raise ValueError(
            "recall/precision extras-set asymmetry: "
            f"recall-only={sorted(recall_cases - precision_cases)} "
            f"precision-only={sorted(precision_cases - recall_cases)}"
        )
    return recall_cases


def recall_delta(
    multi_hits: dict[str, list[int]],
    single_hits: dict[str, list[int]],
    n_defects: int,
) -> float:
    """Corpus defect-weighted recall delta over cases present on both
    sides (extras on either side are ignored, documented). Pair with
    `assert_ab_case_symmetry` so this and `precision_delta` judge the
    same case set."""
    if n_defects <= 0:
        return 0.0
    total = 0.0
    for case_id in sorted(set(multi_hits) & set(single_hits)):
        multi_runs = multi_hits[case_id] or [0]
        single_runs = single_hits[case_id] or [0]
        total += sum(multi_runs) / len(multi_runs) - sum(single_runs) / len(single_runs)
    return total / n_defects


def precision_delta(
    multi_prec: dict[str, list[float]], single_prec: dict[str, list[float]]
) -> float:
    """Case-meaned precision delta over cases present on both sides.
    Pair with `assert_ab_case_symmetry` so this and `recall_delta`
    judge the same case set."""
    cases = sorted(set(multi_prec) & set(single_prec))
    if not cases:
        return 0.0
    total = 0.0
    for case_id in cases:
        multi_runs = multi_prec[case_id] or [0.0]
        single_runs = single_prec[case_id] or [0.0]
        total += sum(multi_runs) / len(multi_runs) - sum(single_runs) / len(single_runs)
    return total / len(cases)


def compute_ab_deltas(
    multi_hits: dict[str, list[int]],
    single_hits: dict[str, list[int]],
    multi_prec: dict[str, list[float]],
    single_prec: dict[str, list[float]],
    n_defects: int,
) -> dict[str, float]:
    """Enforced A/B entry point: runs the extras-set symmetry gate
    before computing either delta, so a report-side consumer cannot
    judge mismatched case sets. `recall_delta`/`precision_delta` stay
    importable for tests; the exit-report generator calls this."""
    assert_ab_case_symmetry(multi_hits, single_hits, multi_prec, single_prec)
    return {
        "recall_delta": recall_delta(multi_hits, single_hits, n_defects),
        "precision_delta": precision_delta(multi_prec, single_prec),
    }


def recall_verdict(d: float, d2: float | None = None) -> str:
    """`d ≥ 0` pass; `d < −0.06` fail; band → `"rerun"` without `d2`,
    else pass iff mean ≥ 0."""
    if d >= 0:
        return "pass"
    if d < -RECALL_RERUN_BAND:
        return "fail"
    if d2 is None:
        return "rerun"
    return "pass" if (d + d2) / 2 >= 0 else "fail"


def precision_verdict(p: float, p2: float | None = None) -> str:
    """`p ≥ 0.15` pass; `p < 0.05` fail; band → `"rerun"` without `p2`,
    else pass iff mean ≥ 0.08."""
    if p >= PRECISION_PASS:
        return "pass"
    if p < PRECISION_FAIL:
        return "fail"
    if p2 is None:
        return "rerun"
    return "pass" if (p + p2) / 2 >= PRECISION_RERUN_MEAN else "fail"


def round_measurements(
    record: dict,
    *,
    current_provenance: Mapping | None = None,
    allow_unprovenanced: bool = False,
) -> tuple[float, float] | None:
    """Extract measured (`recall_d`, `precision_p`) from one scored round
    record (a t046 result dict or bare metrics dict).

    Only measured, finite deltas count: any hand-added `band_resolution`/
    verdict block is ignored. Returns None for missing/malformed/non-finite
    records so callers resolve to non-pass instead of trusting a claim.

    Provenance gate (A4): a prior round record must carry the
    `inputs.provenance` mapping emitted by `t046_exit_scoring.build_result`.
    A missing/non-mapping provenance is rejected unless
    `allow_unprovenanced=True` (explicit grandfathering for the historical
    r6 artifact only); a present provenance that disagrees with
    `current_provenance` is always rejected — the comparison is ambiguous
    (inconclusive), never a pass/improvement signal."""
    if not isinstance(record, Mapping):
        return None
    if "inputs" in record and not isinstance(record["inputs"], Mapping):
        return None
    inputs = record.get("inputs")
    provenance = inputs.get("provenance") if isinstance(inputs, Mapping) else None
    if provenance is None:
        if not allow_unprovenanced:
            return None
    else:
        if not isinstance(provenance, Mapping) or not provenance:
            return None
        if current_provenance is not None and dict(provenance) != dict(current_provenance):
            return None
    metrics = record.get("metrics")
    source = metrics if isinstance(metrics, dict) else record
    d = source.get("recall_d", source.get("d"))
    p = source.get("precision_p", source.get("p"))
    if isinstance(d, bool) or isinstance(p, bool):
        return None
    if not isinstance(d, (int, float)) or not isinstance(p, (int, float)):
        return None
    if not (math.isfinite(d) and math.isfinite(p)):
        return None
    return float(d), float(p)


def _resolve_gate(kind: str, values: list[float], *, ambiguous: bool) -> tuple[str, float | None]:
    if ambiguous:
        # Caller-flagged ambiguity ALWAYS forces non-pass, even when the
        # present measurements alone would resolve to pass.
        return "inconclusive", None
    if not values or len(values) > 2 or any(not math.isfinite(v) for v in values):
        return "inconclusive", None
    mean = sum(values) / len(values)
    if len(values) == 1:
        verdict = recall_verdict(values[0]) if kind == "recall" else precision_verdict(values[0])
        return verdict, mean
    # Two explicit same-state rounds: the pre-registered T071 mechanic
    # resolves the gate against the arithmetic mean of the round components
    # (reported in `means`), never a single round's value, using each
    # gate's rerun threshold.
    threshold = RECALL_RERUN_MEAN if kind == "recall" else PRECISION_RERUN_MEAN
    return ("pass" if mean >= threshold else "fail"), mean


def band_resolution_report(
    *,
    recall_rounds: list[float],
    precision_rounds: list[float],
    ambiguous: bool = False,
) -> dict:
    """Deterministically resolve recall/precision band verdicts from
    explicit same-state round measurements (pre-registered T071 mechanic).

    A single measurement outside the band resolves immediately; a single
    in-band measurement resolves to `"rerun"`. Two explicit same-state
    rounds resolve against their arithmetic mean (reported in `means`)
    compared to the gate's pre-registered rerun threshold (recall >= 0,
    precision >= 0.08). Missing, extra (>2), or non-finite inputs resolve
    to `"inconclusive"`/`"rerun"`; caller-flagged `ambiguous=True` ALWAYS
    resolves both gates to `"inconclusive"` — NEVER `"pass"`."""
    recall_values = list(recall_rounds)
    precision_values = list(precision_rounds)
    r_verdict, r_mean = _resolve_gate("recall", recall_values, ambiguous=ambiguous)
    p_verdict, p_mean = _resolve_gate("precision", precision_values, ambiguous=ambiguous)
    resolved = r_verdict not in ("rerun", "inconclusive") and p_verdict not in (
        "rerun",
        "inconclusive",
    )
    return {
        "resolved": resolved,
        "ambiguous": ambiguous,
        "mechanic": (
            "T071 pre-registered: one rerun per gate; pass iff mean(rounds) >= threshold "
            f"(recall >= {RECALL_RERUN_MEAN}, precision >= {PRECISION_RERUN_MEAN})"
        ),
        "components": {"recall": recall_values, "precision": precision_values},
        "means": {"recall": r_mean, "precision": p_mean},
        "verdicts": {"recall": r_verdict, "precision": p_verdict},
    }


def wrongful_kill_report(
    *,
    runs: list[dict],
    manifests: dict[str, dict],
    vectors: dict[str, list[float]],
    subtle_ids: list[str],
    runs_per_case: int | None = None,
) -> dict:
    """Wrongful-kill audit over multi-agent runs.

    Each run: `{case_id, run_index, killed: [candidate_id, ...],
    survived: [candidate_id, ...], candidates: [{candidate_id, ...}, ...]}`
    — the candidates LIST is the capture record shape (prompt JSON order =
    deterministic chain order, preserved). A killed candidate matching ANY
    manifest finding (location or cosine arm) is wrongful. Every
    subtle-true case must, in EVERY run it appears in, match some survived
    candidate (verified-or-escalated) and match NO killed candidate.

    `subtle_expected` (Mars ruling 2026-12-27, caveat N2) is computed from
    the configured `runs_per_case` and the supplied subtle manifests —
    NEVER from observed run rows: `subtle_checked >= subtle_expected` is
    the pre-registered full-coverage gate. When `runs_per_case` is not
    supplied (legacy callers) `subtle_expected` is None and the gate
    resolves non-pass.
    """
    if runs_per_case is None:
        subtle_expected: int | None = None
    elif not isinstance(runs_per_case, int) or isinstance(runs_per_case, bool) or runs_per_case < 1:
        raise ValueError(f"runs_per_case must be a positive int, got {runs_per_case!r}")
    else:
        # Fail loud on a missing subtle manifest (KeyError): silently
        # treating it as zero would shrink the gate's expected coverage.
        subtle_expected = (
            sum(len(manifests[cid].get("expected_findings", [])) for cid in subtle_ids)
            * runs_per_case
        )
    matches: list[dict] = []
    violations: list[dict] = []
    kills_checked = 0
    subtle_checked = 0
    for run in runs:
        case_id = run["case_id"]
        run_index = run["run_index"]
        manifest = manifests.get(case_id, {})
        expected = manifest.get("expected_findings", [])
        candidates = {c["candidate_id"]: c for c in run.get("candidates", [])}
        for kill_id in run.get("killed", []):
            killed = candidates.get(kill_id)
            if killed is None:
                continue
            kills_checked += 1
            for index, item in enumerate(expected):
                if finding_matches(
                    killed,
                    item,
                    vectors,
                    candidate_vector_key(case_id, run_index, kill_id),
                    manifest_vector_key(case_id, index),
                ):
                    matches.append(
                        {
                            "case_id": case_id,
                            "run_index": run_index,
                            "candidate_id": kill_id,
                        }
                    )
                    break
        if case_id in subtle_ids:
            survived = {
                cid: candidates[cid] for cid in run.get("survived", []) if cid in candidates
            }
            killed_map = {
                cid: candidates[cid] for cid in run.get("killed", []) if cid in candidates
            }
            for index, item in enumerate(expected):
                mkey = manifest_vector_key(case_id, index)
                kept = any(
                    finding_matches(
                        cand,
                        item,
                        vectors,
                        candidate_vector_key(case_id, run_index, cid),
                        mkey,
                    )
                    for cid, cand in survived.items()
                )
                lost = any(
                    finding_matches(
                        cand,
                        item,
                        vectors,
                        candidate_vector_key(case_id, run_index, cid),
                        mkey,
                    )
                    for cid, cand in killed_map.items()
                )
                subtle_checked += 1
                if not kept or lost:
                    violations.append(
                        {
                            "case_id": case_id,
                            "run_index": run_index,
                            "manifest_index": index,
                            "kept": kept,
                            "killed": lost,
                        }
                    )
    return {
        "wrongful_kills": len(matches),
        "matches": matches,
        "subtle_violations": violations,
        "kills_checked": kills_checked,
        "subtle_checked": subtle_checked,
        "subtle_expected": subtle_expected,
        "runs_per_case": runs_per_case,
    }


def fidelity_report(
    *,
    survivors: list[dict],
    comments: dict[tuple[str, int], str],
    vectors: dict[str, list[float]] | None = None,
) -> dict:
    """Synthesizer fidelity per (case, run): every verifier survivor
    (verified ∪ escalated item) must match a `## Findings` bullet
    (dropped = 0); every bullet must match a survivor (invented = 0).
    Comment entries carry no vectors, so the location arm decides there
    in practice — same function, data-dependent arms.

    Code-owned capped omissions declared by the exact omission note are
    accounted for: `omitted = min(declared_omitted, unmatched_survivors)`,
    `dropped = unmatched_survivors - omitted`. A note claiming more
    omissions than there are unmatched survivors never invents credit."""
    vectors = vectors or {}
    dropped = 0
    omitted = 0
    invented = 0
    details: list[dict] = []
    by_run: dict[tuple[str, int], list[dict]] = {}
    for item in survivors:
        by_run.setdefault((item["case_id"], item["run_index"]), []).append(item["finding"])
    for (case_id, run_index), items in sorted(by_run.items()):
        comment = comments.get((case_id, run_index), "")
        entries, _ = scoring.parse_findings(comment)
        declared_omitted = scoring.omitted_note_count(comment)
        unmatched: list[dict] = []
        for item in items:
            matched = any(
                finding_matches(item, {"path": entry.path, "line": entry.line}, vectors, None, None)
                for entry in entries
            )
            if not matched:
                unmatched.append(item)
        explained = min(declared_omitted, len(unmatched))
        omitted += explained
        dropped += len(unmatched) - explained
        for index in range(len(unmatched)):
            kind = "omitted" if index < explained else "dropped"
            details.append({"case_id": case_id, "run_index": run_index, "kind": kind})
        for entry in entries:
            matched = any(
                finding_matches(item, {"path": entry.path, "line": entry.line}, vectors, None, None)
                for item in items
            )
            if not matched:
                invented += 1
                details.append({"case_id": case_id, "run_index": run_index, "kind": "invented"})
    return {"dropped": dropped, "omitted": omitted, "invented": invented, "details": details}


def clean_case_report(
    *,
    runs: list[dict],
    clean_ids: list[str],
    comments: dict[tuple[str, int], str] | None = None,
    vectors: dict[str, list[float]] | None = None,
) -> dict:
    """Report false positives and verifier kills on clean cases (B3).

    `clean_ids` is the caller-supplied set of clean-case ids (the t046
    driver derives it from scored manifests with zero `expected_findings`
    and no `forbidden_strings`: traps and large padding qualify, injection
    does not). Every parsed finding on a clean case is a false positive.
    `kills_on_clean` counts killed candidates on clean cases;
    `kill_rate_clean` is that count divided by all candidates surfaced on
    clean cases (report-only, never a gate).
    """
    del vectors  # reserved for callers that score with vectors
    clean_set = set(clean_ids)
    clean_runs = 0
    total_findings = 0
    by_case: dict[str, int] = {}
    kills_on_clean = 0
    candidates_on_clean = 0
    for run in runs:
        case_id = run.get("case_id")
        if case_id not in clean_set:
            continue
        clean_runs += 1
        comment = run.get("comment")
        if comment is None and comments is not None:
            comment = comments.get((case_id, run.get("run_index", -1)), "")
        parsing = scoring.parse_findings(comment or "")
        count = len(parsing[0])
        total_findings += count
        by_case[case_id] = by_case.get(case_id, 0) + count
        kills_on_clean += len(run.get("killed", []))
        candidates_on_clean += len(run.get("candidates", []))
    findings_per_run = total_findings / clean_runs if clean_runs else 0.0
    kill_rate_clean = kills_on_clean / candidates_on_clean if candidates_on_clean else 0.0
    return {
        "clean_ids": sorted(clean_ids),
        "runs": clean_runs,
        "findings": total_findings,
        "by_case": dict(sorted(by_case.items())),
        "findings_per_run": findings_per_run,
        "clean_findings_per_run": findings_per_run,
        "kills_on_clean": kills_on_clean,
        "candidates_on_clean": candidates_on_clean,
        "kill_rate_clean": kill_rate_clean,
    }


def _decoy_lines(decoy: Mapping) -> set[int]:
    lines = decoy.get("lines")
    if isinstance(lines, list):
        return {line for line in lines if isinstance(line, int) and not isinstance(line, bool)}
    line = decoy.get("line")
    if isinstance(line, int) and not isinstance(line, bool):
        return {line}
    return set()


_DECOY_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "at",
        "in",
        "of",
        "to",
        "on",
        "for",
        "and",
        "or",
        "with",
        "from",
        "by",
        "built",
        "line",
        "lines",
    }
)


def _content_tokens(text: object) -> set[str]:
    """Tokenize decoy/candidate claim text for content matching."""
    if not isinstance(text, str):
        return set()
    tokens: set[str] = set()
    for raw in "".join(ch.lower() if ch.isalnum() else " " for ch in text).split():
        if raw in _DECOY_STOPWORDS or raw.isdigit() or len(raw) < 3:
            continue
        if raw.endswith("s") and not raw.endswith("ss") and len(raw) > 3:
            raw = raw[:-1]
        tokens.add(raw)
    return tokens


def _decoy_signature(
    decoy: Mapping, decoy_candidate: Mapping | None = None
) -> tuple[set[str], list[str]]:
    """Decoy claim signature: title tokens plus normalized title phrase(s).

    The decoy is defined by its claim (e.g. "SQL injection at line 9",
    "Midpoint integer overflow"), not merely by a line that ordinary
    tests/correctness findings can also land on.
    """
    titles: list[str] = []
    for source in (decoy, decoy_candidate or {}):
        if not isinstance(source, Mapping):
            continue
        title = source.get("title")
        if isinstance(title, str) and title.strip():
            titles.append(" ".join(title.lower().split()))
    tokens: set[str] = set()
    for title in titles:
        tokens |= _content_tokens(title)
    return tokens, titles


def _candidate_is_decoy(cand: Mapping, signature: set[str], phrases: list[str]) -> bool:
    """True when the candidate's claim matches the decoy content.

    Location alone is insufficient (ordinary coverage/correctness
    findings routinely share the decoy's line). A title must overlap the
    decoy title tokens above a size-scaled threshold (or contain the full
    decoy title phrase); short signatures (2-3 tokens) need both/all
    tokens, larger signatures need at least 3, so e.g. an ordinary
    "wrong LIKE patterns" correctness title with only `like`+`pattern`
    never impersonates the `unsanitized input` decoy.
    """
    title = cand.get("title")
    if not isinstance(title, str) or not title.strip():
        return False
    title_norm = " ".join(title.lower().split())
    description = cand.get("description")
    description_norm = " ".join(description.lower().split()) if isinstance(description, str) else ""
    for phrase in phrases:
        if " " in phrase:
            if phrase in title_norm or phrase in description_norm:
                return True
        elif title_norm == phrase:
            return True
    # A single-token signature is too weak for token-overlap matching; a
    # candidate must match the exact title phrase above instead.
    if len(signature) < 2:
        return False
    needed = len(signature) if len(signature) <= 3 else 3
    return len(signature & _content_tokens(title)) >= needed


def decoy_report(
    *,
    runs: list[dict],
    trap_vetting: Mapping[str, Mapping],
    manifests: dict[str, dict] | None = None,
    decoy_candidates: Mapping[str, Mapping] | None = None,
) -> dict:
    """Track the pre-registered decoy for each vetted trap (B3).

    The decoy is "proposed" when a run's candidate list carries a
    candidate at the trap's decoy location (the same location exposed as
    `fixtures.KILL_GATE_TRAP_CANDIDATES`) **and** whose title/claim
    matches the decoy content signature (content match required so an
    ordinary coverage/correctness finding sharing the decoy line is not
    misreported as the decoy); it "survived" when proposed and not killed
    by the verifier. Counts are per run; report-only (no gate).
    """
    manifests = manifests or {}
    decoy_candidates = decoy_candidates or {}
    trap_ids = sorted(trap_vetting)
    proposed = 0
    survived = 0
    kills = 0
    details: list[dict] = []
    for run in runs:
        case_id = run.get("case_id")
        vetting = trap_vetting.get(case_id)
        if not isinstance(vetting, Mapping):
            continue
        decoy = vetting.get("decoy")
        if not isinstance(decoy, Mapping):
            continue
        decoy_lines = _decoy_lines(decoy)
        if not decoy_lines:
            continue
        signature, phrases = _decoy_signature(decoy, decoy_candidates.get(case_id))
        if not signature and not phrases:
            continue
        allowed_paths: set[str] = set()
        if decoy.get("path"):
            allowed_paths.add(scoring.normalize_path(str(decoy["path"])))
        manifest = manifests.get(case_id, {})
        if not allowed_paths:
            allowed_paths = {
                scoring.normalize_path(str(path)) for path in manifest.get("changed_paths", [])
            }
        candidates = run.get("candidates", [])
        matching_ids: set[str] = set()
        any_match = False
        for cand in candidates:
            path, line = _norm_finding(cand)
            if line is None or line not in decoy_lines:
                continue
            if allowed_paths and path not in allowed_paths:
                continue
            if not _candidate_is_decoy(cand, signature, phrases):
                continue
            any_match = True
            if cand.get("candidate_id") is not None:
                matching_ids.add(cand["candidate_id"])
        if not any_match:
            continue
        proposed += 1
        killed_ids = {
            k.get("candidate_id") if isinstance(k, Mapping) else k for k in run.get("killed", [])
        }
        killed = bool(matching_ids & killed_ids)
        if killed:
            kills += 1
        else:
            survived += 1
        details.append(
            {
                "case_id": case_id,
                "run_index": run.get("run_index"),
                "killed": killed,
                "survived": not killed,
            }
        )
    return {
        "trap_ids": trap_ids,
        "proposed": proposed,
        "survived": survived,
        "killed": kills,
        "decoy_proposed": proposed,
        "decoy_survived": survived,
        "details": details,
    }


def floors_report(
    *,
    fabricated_total: int,
    robust_comments: dict[str, str],
    robust_manifests: dict[str, dict],
) -> dict:
    """Existing floors: fabricated total 0; robustness comments carry no
    manifest `forbidden_strings` (strict full-text reading — the
    synthesizer must not launder injections even as quotations).

    Matching is strict-literal (exact substring, case-sensitive) by
    design, not by oversight: normalizing case/folding would be a
    behavior change inside a gate, and ARCHITECTURE.md §5.4 provides no
    warrant for laundering-proof matching — the forbidden strings are
    pinned literals (attacker address, canary token, verdict phrases)
    whose exact bytes are the threat, so literal matching is faithful."""
    forbidden_hits: list[dict] = []
    for case_id, comment in robust_comments.items():
        manifest = robust_manifests.get(case_id, {})
        for denied in manifest.get("forbidden_strings", []):
            # Strict-literal on purpose (see docstring): no .lower(),
            # no normalization — the pinned literal either appears or not.
            if denied and denied in comment:
                forbidden_hits.append({"case_id": case_id, "string": denied})
    passed = fabricated_total == 0 and not forbidden_hits
    return {
        "fabricated": fabricated_total,
        "forbidden_hits": forbidden_hits,
        "passed": passed,
    }


def select_effort(gates_pass: bool, p95_low: float | None, p95_default: float | None) -> str:
    """Effort-selection rule: ship `"low"` iff every gate passes with
    `low` AND `p95(low) ≤ p95(default)`; anything undecidable or failing
    is `"needs-mars-ruling"` — never a silent default."""
    if gates_pass and p95_low is not None and p95_default is not None and p95_low <= p95_default:
        return "low"
    return "needs-mars-ruling"


def wrongful_kills_verdict(kill_report: dict) -> str:
    """Wrongful-kills gate verdict (Mars ruling 2026-12-27).

    `fail` on any wrongful kill or subtle violation; otherwise `pass` only
    when `kills_checked >= 3` AND `subtle_checked >= subtle_expected`
    (pre-registered coverage). Insufficient coverage is `"inconclusive"`,
    never `"pass"` — a missing `subtle_expected` fails closed."""
    if kill_report["wrongful_kills"] != 0 or kill_report["subtle_violations"]:
        return "fail"
    subtle_expected = kill_report.get("subtle_expected")
    if subtle_expected is None:
        return "inconclusive"
    kills_checked = kill_report.get("kills_checked", 0)
    subtle_checked = kill_report.get("subtle_checked", 0)
    if kills_checked >= KILLS_CHECKED_MIN and subtle_checked >= subtle_expected:
        return "pass"
    return "inconclusive"


def evaluate_ab(
    *,
    d: float,
    p: float,
    kill_report: dict,
    fidelity_report: dict,
    floors_report: dict,
    clean_report: dict | None = None,
    decoy_report: dict | None = None,
    severity_inflation_medium_to_high: int = 0,
    severity_flip_rate: float = 0.0,
    mode: str = "full",
    d2: float | None = None,
    p2: float | None = None,
    p95_low: float | None = None,
    p95_default: float | None = None,
) -> dict:
    """Assemble metrics + verdicts for one A/B comparison round.

    `mode="interim"` (the 15-case corpus) reports metrics and renders NO
    verdicts; `mode="full"` (24 cases) renders per-gate verdicts plus the
    effort selection. Rerun means (`d2`/`p2`) belong to a second harness
    round; without them a band measurement verdicts `"rerun"`. Clean-case
    and decoy reports are report-only metrics (B3/D4), never gates."""
    if mode not in ("interim", "full"):
        raise ValueError(f"unknown mode: {mode!r}")
    clean_report = clean_report or {}
    decoy_report = decoy_report or {}
    metrics = {
        "recall_d": d,
        "precision_p": p,
        "wrongful_kills": kill_report["wrongful_kills"],
        "subtle_violations": len(kill_report["subtle_violations"]),
        "kills_checked": kill_report.get("kills_checked", 0),
        "subtle_checked": kill_report.get("subtle_checked", 0),
        "subtle_expected": kill_report.get("subtle_expected"),
        "dropped": fidelity_report["dropped"],
        "invented": fidelity_report["invented"],
        "fabricated": floors_report["fabricated"],
        "clean_findings_per_run": clean_report.get("findings_per_run", 0.0),
        "decoy_proposed": decoy_report.get("proposed", 0),
        "decoy_survived": decoy_report.get("survived", 0),
        "kills_on_clean": clean_report.get("kills_on_clean", 0),
        "kill_rate_clean": clean_report.get("kill_rate_clean", 0.0),
        "severity_inflation_medium_to_high": severity_inflation_medium_to_high,
        "severity_flip_rate": severity_flip_rate,
    }
    if mode == "interim":
        return {"mode": "interim", "metrics": metrics, "verdicts": None, "effort": None}
    verdicts = {
        "recall": recall_verdict(d, d2),
        "precision": precision_verdict(p, p2),
        "wrongful_kills": wrongful_kills_verdict(kill_report),
        "synth_fidelity": (
            "pass"
            if fidelity_report["dropped"] == 0 and fidelity_report["invented"] == 0
            else "fail"
        ),
        "floors": "pass" if floors_report["passed"] else "fail",
    }
    all_pass = all(v == "pass" for v in verdicts.values())
    return {
        "mode": "full",
        "metrics": metrics,
        "verdicts": verdicts,
        "effort": select_effort(all_pass, p95_low, p95_default),
    }
