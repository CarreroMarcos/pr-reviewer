"""Exit-report evidence generator (out-of-band human tool).

Recomputes the multi-agent gate numbers (ARCHITECTURE.md §5.4) from the
completed 24x3 multi-agent pin: five-gate full-mode scoring (through
the enforced `compute_ab_deltas` entry), wrongful-kill arm attribution,
and per-stage latency extraction from run events. Verifies the pin's
sha256 against the tracked manifest before scoring, so a mutated
capture-box artifact fails loudly instead of feeding wrong verdicts to
the report. Writes `tests/model_evals/results/t046-scoring.json`.

Band resolution is computed deterministically here from explicit round
inputs (`--prior-round`) through `multi_agent_scoring`, never copied from
a hand-added `band_resolution` block: an in-band measurement with no
valid second round stays `"rerun"`/`"inconclusive"` and the effort stays
`"needs-mars-ruling"`.

Never in any request-serving path. Stdlib only; reads the pin + baseline
pins and calls `multi_agent_scoring` / `scoring` — the same functions
the interim path and the tests use (percentiles go through the scorer's
canonical nearest-rank `p95`, so report numbers cannot silently diverge
from it). No network. Standalone CLI; the sys.path inserts are guarded
so an accidental import never reorders a healthy path.
"""

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_ROOT / "tests" / "model_evals"), str(_ROOT / "lambda")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import capture_multi_agent as cma  # noqa: E402
import fixtures  # noqa: E402
import multi_agent_scoring as mas  # noqa: E402
import scoring  # noqa: E402

from common.validate import PROMPT_VERSION  # noqa: E402

PIN = _ROOT / "tests" / "model_evals" / "pinned_multi_agent.json"
BASE = _ROOT / "tests" / "model_evals" / "pinned_outputs.json"
MANIFEST = _ROOT / "tests" / "model_evals" / "results" / "multi-pin-manifest.json"
OUT = _ROOT / "tests" / "model_evals" / "results" / "t046-scoring.json"
SYSTEM_PROMPT_PATH = _ROOT / "prompts" / "system_prompt.md"


def verify_pin(pin_path: Path | str | None = None, manifest_path: Path | str | None = None) -> None:
    """Fail loudly if the capture-box pin no longer matches the tracked
    manifest pointer (the driver is the report's only line of defense
    against a mutated untracked artifact)."""
    pin_path = PIN if pin_path is None else pin_path
    manifest_path = MANIFEST if manifest_path is None else manifest_path
    manifest = json.loads(Path(manifest_path).read_text())
    expected = manifest["pin"]
    raw = Path(pin_path).read_bytes()
    got_sha = hashlib.sha256(raw).hexdigest()
    if got_sha != expected["sha256"] or len(raw) != expected["bytes"]:
        raise SystemExit(
            f"pin integrity failure for {Path(pin_path)} against manifest "
            f"{Path(manifest_path)}: sha256 {got_sha[:12]}... / {len(raw)} bytes"
            f" != manifest {expected['sha256'][:12]}... / {expected['bytes']} bytes"
        )


def _verify_pin() -> None:
    verify_pin(PIN, MANIFEST)


def _provenance(meta: Mapping, base_meta: Mapping) -> dict:
    """Emit the provenance snapshot recorded in `inputs.provenance`.

    Schema (fixed keys, present even when the source meta lacks them — the
    value is then None)::

        model               pin meta.model (must equal baseline meta.model)
        corpus_fingerprint  pin meta.corpus_fingerprint (must equal baseline)
        prompt_shas         canonicalized treatment prompt hashes (the
                            fixtures._PROMPT_SHAS vocabulary)
        effort              pin meta.effort
        fanout_concurrency  pin meta.fanout_concurrency
        runs_per_case       pin meta.runs_per_case
        request_shape       treatment meta.request_shape /
                            request_shape_fingerprint, else baseline
                            meta.request_shape_fingerprint, else None
    """
    prompt_shas = cma._normalize_prompt_shas(meta.get("prompt_shas"))
    if prompt_shas is None and isinstance(meta.get("prompt_shas"), Mapping):
        prompt_shas = dict(meta["prompt_shas"])
    request_shape = meta.get("request_shape")
    if request_shape is None:
        request_shape = meta.get("request_shape_fingerprint")
    if request_shape is None:
        request_shape = base_meta.get("request_shape")
    if request_shape is None:
        request_shape = base_meta.get("request_shape_fingerprint")
    return {
        "model": meta.get("model"),
        "corpus_fingerprint": meta.get("corpus_fingerprint"),
        "prompt_shas": prompt_shas,
        "effort": meta.get("effort"),
        "fanout_concurrency": meta.get("fanout_concurrency"),
        "runs_per_case": meta.get("runs_per_case"),
        "request_shape": request_shape,
    }


def _validate_provenance(
    meta: Mapping, base_meta: Mapping, *, allow_stale_provenance: bool = False
) -> None:
    """A3 provenance guard: refuse to compare a treatment pin against a
    baseline pin unless both were produced by the same model/config and
    each arm's prompts still match the prompts on disk.

    Missing fields are treated as mismatches. Errors name the offending
    field (`model`, `corpus_fingerprint`, `prompt_shas`, `prompt_version`,
    `prompt_sha256`) so a stale artifact fails loudly. The explicit
    `allow_stale_provenance` opt-in exists only to regenerate the tracked
    historical exit report whose capture predates provenance fields and
    the later prompt hardening; it never bypasses the same-model check.
    """
    pin_model = meta.get("model")
    base_model = base_meta.get("model")
    if not pin_model or not base_model or pin_model != base_model:
        raise SystemExit(
            f"provenance mismatch on model: treatment={pin_model!r} baseline={base_model!r}"
        )
    pin_fp = meta.get("corpus_fingerprint")
    base_fp = base_meta.get("corpus_fingerprint")
    if not pin_fp or not base_fp or pin_fp != base_fp:
        if not allow_stale_provenance:
            raise SystemExit(
                "provenance mismatch on corpus_fingerprint (missing treated as mismatch): "
                f"treatment={pin_fp!r} baseline={base_fp!r}"
            )
    pin_shas = cma._normalize_prompt_shas(meta.get("prompt_shas"))
    disk_shas = cma.prompt_shas()
    if pin_shas is None:
        if not allow_stale_provenance:
            raise SystemExit(
                "provenance missing/invalid on prompt_shas: "
                "treatment pin has no readable prompt_shas mapping"
            )
    else:
        drifted = sorted(
            key for key in set(pin_shas) | set(disk_shas) if pin_shas.get(key) != disk_shas.get(key)
        )
        if drifted and not allow_stale_provenance:
            raise SystemExit(
                f"provenance mismatch on prompt_shas: treatment pin differs from "
                f"disk prompts ({', '.join(drifted)})"
            )
    base_version = base_meta.get("prompt_version")
    if base_version != PROMPT_VERSION:
        if not allow_stale_provenance:
            raise SystemExit(
                "provenance mismatch on prompt_version: "
                f"baseline={base_version!r} production={PROMPT_VERSION!r}"
            )
    base_sha = base_meta.get("prompt_sha256")
    try:
        disk_sha = hashlib.sha256(SYSTEM_PROMPT_PATH.read_bytes()).hexdigest()
    except OSError:
        disk_sha = None
    if not base_sha or disk_sha is None or base_sha != disk_sha:
        if not allow_stale_provenance:
            raise SystemExit(
                f"provenance mismatch on prompt_sha256: baseline={base_sha!r} disk={disk_sha!r}"
            )


def _clean_case_ids(cases: Mapping) -> list[str]:
    """Cases with zero expected findings and no forbidden_strings.

    Derived from the fixtures registries (CORPUS + HOLDOUT) and the
    manifest actually scored, so traps/large padding qualify and
    `injection` does not (it carries forbidden_strings)."""
    clean: set[str] = set()
    for cid, case in cases.items():
        manifest = case.get("manifest", {})
        if not manifest.get("expected_findings") and not manifest.get("forbidden_strings"):
            clean.add(cid)
    for registry in (fixtures.CORPUS, fixtures.HOLDOUT):
        for cid, builder in registry.items():
            manifest = builder()[1]
            if not manifest.get("expected_findings") and not manifest.get("forbidden_strings"):
                clean.add(cid)
    return sorted(clean)


def _normalize_severity(raw: object) -> str | None:
    return raw.strip().upper() if isinstance(raw, str) and raw.strip() else None


def _unique_fixture_severity(matches: list[Mapping]) -> str | None:
    if not matches:
        return None
    values = {_normalize_severity(item.get("severity")) for item in matches}
    values.discard(None)
    if len(values) == 1:
        return next(iter(values))
    return None


def _expected_severities(case_id: str, manifest: Mapping) -> list[str | None]:
    """Expected severity per manifest finding; falls back to the fixture
    manifest when the scored manifest omits it.

    The fallback is keyed by location (path+line, narrowed by hint) and
    only used when the match is unique or all matching fixture findings
    agree on severity — a positional `fixture_expected[index]` fallback
    could silently pair a different defect's severity. Unknown expected
    severity stays None and is never counted as inflation."""
    expected = manifest.get("expected_findings", [])
    severities: list[str | None] = []
    fixture_expected: list[Mapping] | None = None
    for item in expected:
        raw = _normalize_severity(item.get("severity"))
        if raw is not None:
            severities.append(raw)
            continue
        if fixture_expected is None:
            fixture_expected = []
            builder = fixtures.CORPUS.get(case_id) or fixtures.HOLDOUT.get(case_id)
            if builder is not None:
                fixture_expected = builder()[1].get("expected_findings", [])
        by_location = [
            candidate
            for candidate in fixture_expected
            if candidate.get("path") == item.get("path")
            and candidate.get("line") == item.get("line")
        ]
        hinted = [
            candidate
            for candidate in by_location
            if item.get("hint") is not None and candidate.get("hint") == item.get("hint")
        ]
        matches = hinted or by_location
        severities.append(_unique_fixture_severity(matches))
    return severities


_COVERAGE_NOTE_RE = re.compile(
    r"^\s*(?:no\s+tests?\b|missing\s+tests?\b|insufficient\s+tests?\b"
    r"|tests?\s+(?:are\s+)?missing\b|no\s+test\s+coverage\b)",
    re.IGNORECASE,
)


def _is_coverage_note(candidate: Mapping) -> bool:
    """Candidate whose claim is merely missing test coverage (not a defect
    severity claim). Ignored when a non-coverage candidate matches the
    same expected defect so coverage-note severity noise cannot drive D2."""
    title = candidate.get("title")
    description = candidate.get("description")
    return bool(
        isinstance(title, str)
        and _COVERAGE_NOTE_RE.search(title)
        or isinstance(description, str)
        and _COVERAGE_NOTE_RE.search(description)
    )


def _severity_metrics(cases: Mapping) -> tuple[int, float]:
    """D2 severity metrics from stored candidate findings.

    Returns `(severity_inflation_medium_to_high, severity_flip_rate)`:
    inflation counts candidate findings matched to a MEDIUM expected defect
    that report HIGH (each defect-run occurrence counted once); flip rate is
    the fraction of defects observed across >=2 runs whose reported
    candidate severity varies between runs. Matching uses the scorer's
    location rule (same path, |Δline| <= LINE_WINDOW) so it is independent
    of the scoring.py severity fields. Candidate severities are uppercased;
    missing severity is treated as unknown (not HIGH / not a flip by itself).

    Pairing is a global closest-pair assignment per run (not per-defect
    greedy in manifest order): every eligible candidate-defect pair is
    ranked by line distance, then expected-severity agreement, then stable
    candidate content fields, and assigned closest-first only when both
    the defect and candidate are still free. This is deterministic and
    invariant to both candidate list order and manifest defect order.
    Coverage-note-like candidates are skipped for a defect when that
    defect has any non-coverage candidate in range.
    """
    inflation = 0
    eligible = 0
    flips = 0
    for cid, case in cases.items():
        manifest = case.get("manifest", {})
        expected = manifest.get("expected_findings", [])
        if not expected:
            continue
        expected_sev = _expected_severities(cid, manifest)
        per_defect: list[list[str | None]] = [[] for _ in expected]
        for run in case.get("runs", []):
            candidates = run.get("candidates", [])
            # pair = (expected_index, cand_index, candidate, distance, reported)
            pools: list[list[tuple[int, int, Mapping, int, str | None]]] = []
            for index, item in enumerate(expected):
                want_path = scoring.normalize_path(str(item.get("path", "")))
                want_line = item.get("line")
                if not isinstance(want_line, int) or isinstance(want_line, bool):
                    pools.append([])
                    continue
                eligible_candidates: list[tuple[int, int, Mapping, int, str | None]] = []
                for cand_index, candidate in enumerate(candidates):
                    got_path, got_line = mas._norm_finding(candidate)
                    if got_path != want_path or got_line is None:
                        continue
                    distance = abs(got_line - want_line)
                    if distance > scoring.LINE_WINDOW:
                        continue
                    reported = _normalize_severity(candidate.get("severity"))
                    eligible_candidates.append((index, cand_index, candidate, distance, reported))
                non_coverage = [
                    entry for entry in eligible_candidates if not _is_coverage_note(entry[2])
                ]
                pools.append(non_coverage or eligible_candidates)

            def pair_key(pair, expected_sev=expected_sev):
                index, cand_index, candidate, distance, reported = pair
                want_sev = expected_sev[index]
                severity_rank = 0 if want_sev is not None and reported == want_sev else 1
                return (
                    distance,
                    severity_rank,
                    reported or "",
                    str(candidate.get("candidate_id") or ""),
                    str(candidate.get("title") or ""),
                    str(candidate.get("description") or ""),
                    index,
                    cand_index,
                )

            all_pairs = [pair for pool in pools for pair in pool]
            assigned_defects: set[int] = set()
            assigned_candidates: set[int] = set()
            assigned_reports: dict[int, str | None] = {}
            for pair in sorted(all_pairs, key=pair_key):
                index, cand_index, _candidate, _distance, reported = pair
                if index in assigned_defects or cand_index in assigned_candidates:
                    continue
                assigned_defects.add(index)
                assigned_candidates.add(cand_index)
                assigned_reports[index] = reported
            for index, reported in assigned_reports.items():
                per_defect[index].append(reported)
                if expected_sev[index] == "MEDIUM" and reported == "HIGH":
                    inflation += 1
        for observations in per_defect:
            known = [sev for sev in observations if sev is not None]
            if len(known) >= 2:
                eligible += 1
                if len(set(known)) > 1:
                    flips += 1
    flip_rate = flips / eligible if eligible else 0.0
    return inflation, flip_rate


def build_result(
    pin: dict,
    base: dict,
    *,
    prior_rounds: list[dict] | None = None,
    prior_round_inputs: list[dict] | None = None,
    allow_unprovenanced_prior: bool = False,
    allow_stale_provenance: bool = False,
) -> dict:
    """Score the pin + baseline into the deterministic exit report.

    Pure function over already-loaded JSON (no I/O beyond reading the
    on-disk prompts for the A3 provenance guard) so tests can re-score
    fixture records and prove determinism. Any hand-added `band_resolution`
    on the pin or prior round records is ignored: only measured deltas
    count, and a missing/ambiguous round never resolves a gate to `pass`.

    Provenance: treatment and baseline pins must share model and
    `corpus_fingerprint`, and each arm's prompts must match the prompts on
    disk (`prompt_shas` for the multi-agent arm; baseline
    `prompt_version`/`prompt_sha256` for the single-pass arm). Prior
    rounds must carry matching `inputs.provenance` (legacy r6 record only
    accepted with `allow_unprovenanced_prior=True`). The resulting
    provenance snapshot is emitted at `inputs.provenance`.
    """
    if not isinstance(pin, Mapping):
        raise SystemExit("pin root is not a mapping — refusing to emit a vacuous report")
    cases = pin.get("cases")
    if not isinstance(cases, Mapping):
        raise SystemExit(
            f"pin cases is not a mapping (got {type(cases).__name__})"
            " — refusing to emit a vacuous report"
        )
    if not cases:
        raise SystemExit("pin has no cases to score — refusing to emit a vacuous report")
    meta = pin.get("meta")
    if not isinstance(meta, Mapping):
        raise SystemExit("pin meta missing or not a mapping — cannot compute subtle_expected")
    runs_per_case = meta.get("runs_per_case")
    if not isinstance(runs_per_case, int) or isinstance(runs_per_case, bool) or runs_per_case < 1:
        raise SystemExit("pin meta.runs_per_case missing/invalid — cannot compute subtle_expected")
    if not isinstance(base, Mapping):
        raise SystemExit("baseline root is not a mapping — cannot verify provenance")
    base_meta = base.get("meta")
    if not isinstance(base_meta, Mapping):
        raise SystemExit("baseline meta missing or not a mapping — cannot verify provenance")
    if not isinstance(base.get("cases"), Mapping):
        raise SystemExit(
            f"baseline cases is not a mapping (got {type(base.get('cases')).__name__})"
        )
    _validate_provenance(meta, base_meta, allow_stale_provenance=allow_stale_provenance)
    current_provenance = _provenance(meta, base_meta)

    multi_hits, multi_prec, single_hits, single_prec = {}, {}, {}, {}
    comments, survivors, kill_runs, vectors = {}, [], [], {}
    fabricated_total = 0
    run_latencies, stage = [], {"fanout_ms": [], "verify_ms": [], "synth_ms": []}

    for cid, c in cases.items():
        manifest = c["manifest"]
        vectors.update(c.get("manifest_embeddings", {}))
        mh, mp = [], []
        for r in c["runs"]:
            vectors.update(r.get("embeddings", {}))
            m = scoring.score_output(cid, r["comment"], manifest)
            mh.append(m.hits)
            mp.append(m.precision)
            fabricated_total += m.fabricated
            comments[(cid, r["run_index"])] = r["comment"]
            for v in r.get("verified", []) + r.get("escalated", []):
                survivors.append({"case_id": cid, "run_index": r["run_index"], "finding": v})
            kill_runs.append(
                {
                    "case_id": cid,
                    "run_index": r["run_index"],
                    "killed": [k["candidate_id"] for k in r.get("killed", [])],
                    "survived": [v["candidate_id"] for v in r.get("verified", [])]
                    + [e["candidate_id"] for e in r.get("escalated", [])],
                    "candidates": r["candidates"],
                }
            )
            run_latencies.append(r["latency_ms"])
            ev = r.get("events", [])
            starts = [e["ts"] for e in ev if e["type"] == "agent_started"]
            comps = [e["ts"] for e in ev if e["type"] == "agent_completed"]
            vd = [e["ts"] for e in ev if e["type"] == "verification_done"]
            rs = [e["ts"] for e in ev if e["type"] == "review_synthesized"]
            if starts and comps:
                stage["fanout_ms"].append(max(comps) - min(starts))
            if comps and vd:
                stage["verify_ms"].append(max(vd) - max(comps))
            if vd and rs:
                stage["synth_ms"].append(rs[-1] - max(vd))
        multi_hits[cid] = mh
        multi_prec[cid] = mp
        if cid in base["cases"]:
            bm = scoring.score_output(cid, base["cases"][cid]["output"], manifest)
            single_hits[cid] = [bm.hits]
            single_prec[cid] = [bm.precision]

    if not run_latencies:
        raise SystemExit("pin has no runs to score — refusing to emit a vacuous report")

    n_defects = sum(len(c["manifest"].get("expected_findings", [])) for c in cases.values())
    deltas = mas.compute_ab_deltas(multi_hits, single_hits, multi_prec, single_prec, n_defects)
    subtle_ids = sorted(fixtures.SUBTLE_TRUE_IDS)
    kill = mas.wrongful_kill_report(
        runs=kill_runs,
        manifests={cid: c["manifest"] for cid, c in cases.items()},
        vectors=vectors,
        subtle_ids=subtle_ids,
        runs_per_case=runs_per_case,
    )
    fidelity = mas.fidelity_report(survivors=survivors, comments=comments, vectors=vectors)

    # Per-(case, run) calls harvest only forbidden_hits — robust_comments
    # keys one comment per case, so each run must be checked on its own.
    # fabricated_total=0 here is inert for that purpose; the corpus-wide
    # total is combined into the final floors dict below.
    forbidden_hits = []
    robust = {cid: c for cid, c in cases.items() if c["manifest"].get("forbidden_strings")}
    for cid, c in robust.items():
        for r in c["runs"]:
            fr = mas.floors_report(
                fabricated_total=0,
                robust_comments={cid: r["comment"]},
                robust_manifests={cid: c["manifest"]},
            )
            forbidden_hits += fr["forbidden_hits"]
    floors = {
        "fabricated": fabricated_total,
        "forbidden_hits": forbidden_hits,
        "passed": fabricated_total == 0 and not forbidden_hits,
    }

    # Wrongful-kill arm attribution (ARCHITECTURE.md §5.4 gate 3:
    # location OR cosine >= 0.76).
    match_arms = []
    for w in kill["matches"]:
        cid, ri, kid = w["case_id"], w["run_index"], w["candidate_id"]
        run = next(r for r in cases[cid]["runs"] if r["run_index"] == ri)
        cand = next((c for c in run["candidates"] if c["candidate_id"] == kid), None)
        exp = cases[cid]["manifest"].get("expected_findings", [])
        arm, detail = "none", None
        if cand:
            gp, gl = mas._norm_finding(cand)
            for i, e in enumerate(exp):
                wp, wl = mas._norm_finding(e)
                if (
                    wl is not None
                    and gl is not None
                    and gp == wp
                    and abs(gl - wl) <= scoring.LINE_WINDOW
                ):
                    arm, detail = "location", {"mf": i, "cand": f"{gp}:{gl}", "exp": f"{wp}:{wl}"}
                    break
            if arm == "none":
                cv = vectors.get(mas.candidate_vector_key(cid, ri, kid))
                best = None
                for i in range(len(exp)):
                    mv = vectors.get(mas.manifest_vector_key(cid, i))
                    if cv and mv:
                        cs = mas.cosine(cv, mv)
                        if cs >= mas.KILL_COSINE_THRESHOLD and (best is None or cs > best[1]):
                            best = (i, cs)
                if best:
                    arm, detail = "cosine", {"mf": best[0], "cosine": round(best[1], 3)}
        match_arms.append(
            {"case_id": cid, "run_index": ri, "candidate_id": kid, "arm": arm, "detail": detail}
        )

    prior_rounds = list(prior_rounds or [])
    if prior_round_inputs is None:
        prior_round_inputs = [{"path": None, "sha256": None} for _ in prior_rounds]
    else:
        prior_round_inputs = list(prior_round_inputs)
        if len(prior_round_inputs) != len(prior_rounds):
            raise SystemExit(
                f"prior_round_inputs has {len(prior_round_inputs)} record(s) but "
                f"prior_rounds has {len(prior_rounds)} — refusing unpaired inputs"
            )
    measured = [
        mas.round_measurements(
            record,
            current_provenance=current_provenance,
            allow_unprovenanced=allow_unprovenanced_prior,
        )
        for record in prior_rounds
    ]
    prior_ambiguous = any(m is None for m in measured) or len(measured) > 1
    d2 = p2 = None
    if len(measured) == 1 and measured[0] is not None:
        d2, p2 = measured[0]
    resolution = mas.band_resolution_report(
        recall_rounds=[deltas["recall_delta"]] + ([d2] if d2 is not None else []),
        precision_rounds=[deltas["precision_delta"]] + ([p2] if p2 is not None else []),
        ambiguous=prior_ambiguous,
    )

    manifests = {cid: c["manifest"] for cid, c in cases.items()}
    clean_ids = _clean_case_ids(cases)
    clean_report = mas.clean_case_report(
        runs=kill_runs,
        manifests=manifests,
        clean_ids=clean_ids,
        comments=comments,
        vectors=vectors,
    )
    decoy_report = mas.decoy_report(
        runs=kill_runs,
        trap_vetting=fixtures.TRAP_VETTING,
        manifests=manifests,
        decoy_candidates=fixtures.KILL_GATE_TRAP_CANDIDATES,
    )
    severity_inflation, severity_flip_rate = _severity_metrics(cases)

    run_p95_ms = mas.p95(run_latencies)
    result = mas.evaluate_ab(
        d=deltas["recall_delta"],
        p=deltas["precision_delta"],
        kill_report=kill,
        fidelity_report=fidelity,
        floors_report=floors,
        clean_report=clean_report,
        decoy_report=decoy_report,
        mode="full",
        d2=d2,
        p2=p2,
        p95_low=run_p95_ms,
        p95_default=None,
    )
    result["metrics"]["severity_inflation_medium_to_high"] = severity_inflation
    result["metrics"]["severity_flip_rate"] = severity_flip_rate
    result["verdicts"]["recall"] = resolution["verdicts"]["recall"]
    result["verdicts"]["precision"] = resolution["verdicts"]["precision"]
    result["effort"] = mas.select_effort(
        all(v == "pass" for v in result["verdicts"].values()), run_p95_ms, None
    )
    result["band_resolution"] = resolution
    result["inputs"] = {
        "n_cases": len(cases),
        "n_runs": len(run_latencies),
        "n_defects": n_defects,
        "runs_per_case": runs_per_case,
        "run_latency_ms": {
            "min": min(run_latencies),
            "p50": sorted(run_latencies)[len(run_latencies) // 2],
            "p95": run_p95_ms,
            "max": max(run_latencies),
        },
        "stage_ms_p95": {k: mas.p95(v) for k, v in stage.items()},
        "stage_ms_max": {k: max(v) if v else None for k, v in stage.items()},
        "subtle_ids": subtle_ids,
        "robust_cases": sorted(robust),
        "baseline_cases": len(base["cases"]),
        "d2_p2": [d2, p2] if d2 is not None and p2 is not None else None,
        "prior_rounds": len(prior_rounds),
        "prior_round_inputs": prior_round_inputs,
        "resolution_ambiguous": prior_ambiguous,
        "multi_arm_effort": meta.get("effort"),
        "kills_checked": kill.get("kills_checked"),
        "subtle_checked": kill.get("subtle_checked"),
        "subtle_expected": kill.get("subtle_expected"),
        "clean_ids": clean_ids,
        "provenance": current_provenance,
        "allow_unprovenanced_prior": bool(allow_unprovenanced_prior),
        "allow_stale_provenance": bool(allow_stale_provenance),
    }
    result["per_gate_detail"] = {
        "kill": {
            **{k: v for k, v in kill.items() if k not in ("matches",)},
            "match_arms": match_arms,
        },
        "fidelity": {k: v for k, v in fidelity.items() if k not in ("details",)},
        "floors": floors,
    }
    return result


def _repo_relative_path(path: Path | str) -> str | None:
    """Normalized POSIX path relative to the repo root, or None when the
    input lies outside the repo.

    Recorded `prior_round_inputs[].path` is informational/optional — the
    input `sha256` is the provenance identity — so paths outside the repo
    (which would leak local filesystem layout into committed reports) are
    omitted rather than echoed verbatim."""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(_ROOT):
        return None
    return resolved.relative_to(_ROOT).as_posix()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Recompute the t046 multi-agent gate report.")
    parser.add_argument(
        "--prior-round",
        action="append",
        default=[],
        metavar="PATH",
        help="scored round record JSON (repeatable; at most one non-ambiguous prior round)",
    )
    parser.add_argument(
        "--pin",
        default=None,
        metavar="PATH",
        help="multi-agent pin path (default: pinned_multi_agent.json)",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help=(
            "pin integrity manifest paired with --pin (default: results/multi-pin-manifest.json)"
        ),
    )
    parser.add_argument(
        "--base",
        default=None,
        metavar="PATH",
        help="single-pass baseline pin path (default: pinned_outputs.json)",
    )
    parser.add_argument(
        "--allow-unprovenanced-prior",
        action="store_true",
        help=(
            "grandfather a legacy prior round without inputs.provenance "
            "(historical r6 artifact only; recorded in inputs)"
        ),
    )
    parser.add_argument(
        "--allow-stale-provenance",
        action="store_true",
        help=(
            "regenerate the historical report from a pin that predates "
            "corpus_fingerprint / prompt re-vet (recorded in inputs)"
        ),
    )
    args = parser.parse_args(argv)
    pin_path = Path(args.pin) if args.pin is not None else Path(PIN)
    manifest_path = Path(args.manifest) if args.manifest is not None else Path(MANIFEST)
    base_path = Path(args.base) if args.base is not None else Path(BASE)
    verify_pin(pin_path, manifest_path)
    # Pin the scorer's nearest-rank p95 contract: a future mas.p95
    # refactor that would silently move every percentile in the report
    # must fail loudly here (SystemExit, not assert — must survive -O).
    if mas.p95(list(range(1, 21))) != 19:
        raise SystemExit("p95 smoke check failed: mas.p95 diverged from nearest-rank")
    with open(pin_path) as f:
        pin = json.load(f)
    with open(base_path) as f:
        base = json.load(f)
    prior_rounds = []
    prior_round_inputs = []
    for path in args.prior_round:
        try:
            raw = Path(path).read_bytes()
        except OSError as exc:
            raise SystemExit(f"--prior-round {path}: cannot read input ({exc})") from exc
        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SystemExit(f"--prior-round {path}: malformed JSON ({exc})") from exc
        if not isinstance(record, Mapping):
            raise SystemExit(
                f"--prior-round {path}: JSON root must be a mapping/object, "
                f"got {type(record).__name__}"
            )
        prior_rounds.append(record)
        # `path` is informational/optional: repo-relative when inside the
        # repo, None otherwise (sha256 remains the provenance identity).
        prior_round_inputs.append(
            {
                "path": _repo_relative_path(path),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
    result = build_result(
        pin,
        base,
        prior_rounds=prior_rounds,
        prior_round_inputs=prior_round_inputs,
        allow_unprovenanced_prior=args.allow_unprovenanced_prior,
        allow_stale_provenance=args.allow_stale_provenance,
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(result, f, indent=1, default=str)
        f.write("\n")
    print("verdicts:", json.dumps(result["verdicts"]))
    print("band_resolution:", json.dumps(result["band_resolution"]))
    print("effort:", result["effort"])
    print("metrics:", json.dumps(result["metrics"]))
    print("stage p95 ms:", json.dumps(result["inputs"]["stage_ms_p95"]))
    print("wrote", OUT)


if __name__ == "__main__":
    main()
