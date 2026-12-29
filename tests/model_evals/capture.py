"""Out-of-band pinned-output capture (ARCHITECTURE.md §5.4).

Human-run tool that calls the live model once per corpus case through the
production transport (`common.llm.review_diff` — same payload, headers,
GLM thinking gate, and `finish_reason == "length"` error semantics the
worker uses) and pins the raw outputs to `pinned_outputs.json` plus the
scored Q2 baseline to `results/baseline.json` for the offline rubric
harness (`test_model_evals.py`). The offline harness imports this module
only for its floor/rescore helpers; it never calls the live capture path,
so CI makes zero external calls.

Usage (after `aws login` + exported creds)::

    python tests/model_evals/capture.py [--force]
    python tests/model_evals/capture.py --tag NAME --cases seeded [--force]
    python tests/model_evals/capture.py --cases holdout --eval-arm
    python tests/model_evals/capture.py --rescore [--force]

`--cases` selects `all` (default corpus), `seeded`, a named registry
(`corpus`, `holdout`), or one explicit case id; ids resolve through
`fixtures.resolve` so holdout cases are reachable and unknown ids are
refused clearly. Default-scoring selectors (`_DEFAULT_SCORING_SELECTORS`:
omitted, `all`, `seeded`, `corpus`) all score the frozen
`SEED_SCORING_IDS` vocabulary.

Refuses to overwrite existing outputs unless `--force`. One mint of AWS
creds (SSM read ONCE per process via `harness_creds.read_ssm`); no retry
loop in this tool — transport failures surface as typed `LlmError`s and
are recorded per case. Per-case errors are recorded as
`{"output": "", "error": ...}` and the batch continues — a transient
timeout must not void a 72-call run (record-and-continue). The empty
output scores 0 through the standard functions, so errored defect cases
fail the quality floors mechanically (no silent partial pin); total
failures (SSM/creds) still raise before the loop with nothing written —
and a run where EVERY case fails writes nothing at all (vacuous-pin
guard). A capture that finishes with any errored case still writes the
pin for diagnostics with `meta.floors_passed=false` and no baseline
(even when quality floors also failed) and exits non-zero.
`--timeout-s` defaults to the production `llm._read_timeout_s()`
resolution (explicit override kept). Quality-only floor failures refuse
the pin by default; `--eval-arm` still writes the pin with
`meta.floors_passed=false` (baseline skipped) and exits non-zero so an
eval arm that misses a defect leaves raw evidence.
Variant (`--tag`) runs write raw per-case evidence (`output`/`error`,
`payload_sha256`) to `results/NAME-pin.json` and share the same
`_scorable_case_ids` selection as baseline captures (default `all`/
`seeded`/`corpus` score the frozen seeded vocabulary; explicit non-default
selectors such as holdout score their captured scorable cases); variant
errors are recorded without an `output` key in the results file (its
aggregate counts errors separately). Per-case `latency_ms` and run
latency stats land in the results file.
`--rescore` deterministically rebuilds the baseline from an existing pin
with no network/model calls, refusing pins with `error` entries, vacuous
seed coverage, or quality-floor violations.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
EVAL_DIR = Path(__file__).resolve().parent
LAMBDA_DIR = REPO_ROOT / "lambda"
PROMPT_PATH = REPO_ROOT / "prompts" / "system_prompt.md"
PINNED_PATH = EVAL_DIR / "pinned_outputs.json"

sys.path.insert(0, str(LAMBDA_DIR))
sys.path.insert(0, str(EVAL_DIR))

import fixtures  # noqa: E402
import scoring  # noqa: E402
from harness_creds import read_ssm as _read_ssm  # noqa: E402

from common import llm  # noqa: E402
from common.assemble import render_review_payload  # noqa: E402
from common.validate import PROMPT_VERSION  # noqa: E402

TEMPERATURE = llm.TEMPERATURE
RESULTS_PATH = EVAL_DIR / "results" / "baseline.json"


def request_shape_fingerprint(*, model: str, thinking: str, timeout_s: int) -> str:
    """Informational fingerprint of the production request shape a pin used.

    Derived only from production constants in `common.llm` plus the
    capture options — never from the SSM endpoint (N1: the allow-list is
    the production default, passed as `allowed_hosts=None`). Records which
    transport/payload shape produced a pin for human provenance; no gate
    depends on it (B2).
    """
    shape = {
        "transport": "common.llm.review_diff",
        "model": model,
        "temperature": llm.TEMPERATURE,
        "max_tokens": llm.MAX_TOKENS,
        "thinking_requested": thinking,
        "allowed_hosts": sorted(llm.GLM_ALLOWED_HOSTS),
        "user_agent": llm.USER_AGENT,
        "read_timeout_s": timeout_s,
    }
    canonical = json.dumps(shape, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Quality floors for the pinned baseline: a pin must be publishable evidence,
# not merely reproducible bytes — recall complete, zero fabricated findings,
# bounded unparsable prose. capture refuses to write a violating pin; the
# offline suite re-checks the checked-in pin against the same floors.
# unparsable_max=5: all three live v2 runs pinned exactly 5 unparsable prose
# lines, so the floor trips at double the observed count. Tightening needs a
# "Findings: bullets only" output-contract line + re-pin.
QUALITY_FLOORS = {"recall_min": 1.0, "fabricated_max": 0, "unparsable_max": 5}


def _resolve_case(case_id: str):
    """Resolve one case builder through `fixtures.resolve`.

    Resolves across the corpus and holdout registries (holdout ids are
    reachable). Unregistered ids that exist only on a monkeypatched
    `fixtures.CORPUS` attribute (the offline suite's stub-corpus seam) fall
    back to that live mapping; everything else raises `UnknownCaseError`.
    """
    try:
        return fixtures.resolve(case_id)
    except fixtures.UnknownCaseError:
        builder = fixtures.CORPUS.get(case_id)
        if builder is None:
            raise
        return builder


def _select_cases(selector: str) -> list[str]:
    """Resolve a `--cases` selector to case ids.

    Accepts `all` (live corpus), `seeded`, a named registry (`corpus`,
    `holdout`), or one explicit case id resolved via `fixtures.resolve`.
    """
    if selector == "all":
        return list(fixtures.CORPUS)
    if selector == "seeded":
        return list(fixtures.SEED_SCORING_IDS)
    if selector in fixtures.REGISTRIES:
        return list(fixtures.REGISTRIES[selector])
    try:
        _resolve_case(selector)
    except fixtures.UnknownCaseError as exc:
        raise SystemExit(f"unknown case id: {exc}") from None
    return [selector]


# Selector spellings that select the default live corpus and therefore share
# the default scoring contract (frozen SEED_SCORING_IDS). `corpus` names the
# same registry as `all`/omitted, so scoring must not depend on its spelling.
_DEFAULT_SCORING_SELECTORS = (None, "all", "seeded", "corpus")


def _scorable_case_ids(case_ids: Iterable[str], selector: str | None) -> list[str]:
    """Case ids scored for a capture/baseline under a `--cases` selector.

    Default `all`/`seeded`/`corpus` captures keep the frozen seeded
    vocabulary (`SEED_SCORING_IDS`), preserving the historical baseline
    contract regardless of which spelling names the corpus. Explicit
    non-default selections (e.g. `holdout` or one case id) score the
    selected captured cases that carry ground-truth expectations, so a
    holdout capture is gated on its own recall instead of passing vacuously
    with zero scored cases.
    """
    if selector in _DEFAULT_SCORING_SELECTORS:
        return list(fixtures.SEED_SCORING_IDS)
    scored: list[str] = []
    for case_id in case_ids:
        if case_id in fixtures.SEED_SCORING_IDS:
            scored.append(case_id)
            continue
        _diff, manifest, _meta = _resolve_case(case_id)()
        if manifest.get("expected_findings"):
            scored.append(case_id)
    return scored


def _corpus_fingerprint(case_ids: Iterable[str]) -> str:
    """`fixtures.corpus_fingerprint`, with the stub-corpus seam fallback.

    Registered ids use the shared fixture implementation verbatim. The
    fallback is valid ONLY for stub-only id sets exposed through a
    monkeypatched `fixtures.CORPUS` attribute (offline test seam): it hashes
    those ids with the identical per-case payload-sha256 recipe. A mixed
    registered + stub-only set refuses with a clear ValueError rather than
    producing a fingerprint that silently mixes two provenance sources.
    Unknown ids not present in either registry/stub corpus raise the
    canonical `UnknownCaseError`.
    """
    ids = list(case_ids)
    try:
        return fixtures.corpus_fingerprint(ids)
    except fixtures.UnknownCaseError:
        pass
    ordered = sorted(set(ids))
    registered: list[str] = []
    stub_only: list[str] = []
    for case_id in ordered:
        try:
            fixtures.resolve(case_id)
            registered.append(case_id)
        except fixtures.UnknownCaseError:
            if case_id in fixtures.CORPUS:
                stub_only.append(case_id)
            else:
                # Re-raise canonical UnknownCaseError (known ids listed).
                fixtures.corpus_fingerprint([case_id])
                raise  # pragma: no cover — corpus_fingerprint always raises here
    if registered and stub_only:
        raise ValueError(
            "corpus_fingerprint stub fallback cannot mix registered and stub-only ids "
            f"(registered={registered}, stub_only={stub_only})"
        )
    digest = hashlib.sha256()
    for case_id in stub_only:
        diff_text, _manifest, meta = _resolve_case(case_id)()
        payload = render_review_payload(
            title=meta["title"],
            body=meta["body"],
            diff_text=diff_text,
            prior_comment=meta.get("prior_comment", ""),
        )
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        digest.update(f"{case_id}:{sha}\n".encode())
    return digest.hexdigest()


def floor_violations(aggregate: dict) -> list[str]:
    """Return human-readable violations of QUALITY_FLOORS for an aggregate.

    Fails closed on a non-mapping/empty aggregate: an empty aggregate is a
    violation, never an AttributeError/TypeError or a vacuous pass.
    """
    if not isinstance(aggregate, Mapping) or not aggregate:
        return ["empty aggregate"]
    bad: list[str] = []
    if aggregate.get("recall", 0.0) < QUALITY_FLOORS["recall_min"]:
        bad.append(f"recall {aggregate.get('recall')} < {QUALITY_FLOORS['recall_min']}")
    if aggregate.get("fabricated", 0) > QUALITY_FLOORS["fabricated_max"]:
        bad.append(f"fabricated {aggregate.get('fabricated')} > {QUALITY_FLOORS['fabricated_max']}")
    if aggregate.get("unparsable", 0) > QUALITY_FLOORS["unparsable_max"]:
        bad.append(f"unparsable {aggregate.get('unparsable')} > {QUALITY_FLOORS['unparsable_max']}")
    return bad


def build_baseline_from_pin(pin: dict) -> tuple[dict | None, list[str]]:
    """Deterministically rebuild the scored baseline from an existing pin.

    No network/model access: pure `scoring.score_output`/`aggregate` over
    the pin's outputs plus fixture manifests, meta copied verbatim so the
    offline drift guard (`baseline["meta"] == pinned["meta"]`) still
    holds. Returns `(baseline, [])` or `(None, problems)` — refuses
    non-object pin roots, pins with any `error` entry, malformed entries,
    vacuous coverage of the selected scoring cases (the frozen seeded set
    for default pins; the scorable selected cases for explicit non-default
    selections such as holdout), or recomputed metrics that violate
    `QUALITY_FLOORS` (rescore must never launder a bad pin).
    """
    if not isinstance(pin, Mapping):
        return None, ["pin root is not a JSON object"]
    cases = pin.get("cases")
    if not isinstance(cases, dict):
        return None, ["pin has no 'cases' mapping"]
    problems: list[str] = []
    if "meta" not in pin:
        problems.append("pin has no 'meta'")
    pin_meta = pin.get("meta")
    payload = pin_meta.get("payload") if isinstance(pin_meta, Mapping) else None
    selector = payload.get("cases") if isinstance(payload, Mapping) else None
    if selector is not None and not isinstance(selector, str):
        return None, [f"pin meta payload.cases is not a string selector: {selector!r}"]
    default_selection = selector in _DEFAULT_SCORING_SELECTORS
    if default_selection:
        scored_ids = list(fixtures.SEED_SCORING_IDS)
    else:
        try:
            selected_ids = _select_cases(selector)
        except SystemExit:
            return None, [f"pin meta payload.cases is not a resolvable selector: {selector!r}"]
        scored_ids = _scorable_case_ids(selected_ids, selector)
    errored = sorted(
        name for name, entry in cases.items() if isinstance(entry, dict) and "error" in entry
    )
    if errored:
        problems.append(f"pin has errored cases: {errored}")
    malformed = sorted(
        name
        for name, entry in cases.items()
        if not isinstance(entry, dict) or not isinstance(entry.get("output"), str)
    )
    if malformed:
        problems.append(f"pin entries lack a string output: {malformed}")
    missing_ids = [cid for cid in scored_ids if cid not in cases]
    if default_selection:
        if missing_ids:
            problems.append(f"pin is missing seeded cases: {missing_ids} (vacuous seed coverage)")
    elif not scored_ids:
        problems.append(f"pin selection {selector!r} has no scorable cases (vacuous selection)")
    elif missing_ids:
        problems.append(f"pin is missing selected cases: {missing_ids}")
    if problems:
        return None, problems
    scored_metrics = [
        scoring.score_output(cid, cases[cid]["output"], _resolve_case(cid)()[1])
        for cid in scored_ids
    ]
    aggregate = scoring.aggregate(scored_metrics)
    violations = floor_violations(aggregate)
    if isinstance(pin_meta, Mapping) and pin_meta.get("floors_passed") is False:
        violations.append("pin records floors_passed=false")
    if violations:
        return None, [f"quality floors failed ({'; '.join(violations)})"]
    baseline = {
        "meta": pin["meta"],
        "per_case": {metrics.case_id: metrics.to_dict() for metrics in scored_metrics},
        "aggregate": aggregate,
    }
    return baseline, []


def _rescore_main(parser: argparse.ArgumentParser, args) -> int:
    """`--rescore` path: rebuild results/baseline.json from a local pin."""
    if args.tag is not None:
        parser.error("--rescore cannot be combined with --tag")
    pin_path = Path(args.output)
    results_path = Path(args.results)
    if not pin_path.exists():
        print(f"rescore refused: pin file {pin_path} not found", file=sys.stderr)
        return 1
    if results_path.exists() and not args.force:
        print(f"refusing to overwrite {results_path} (use --force)", file=sys.stderr)
        return 1
    try:
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"rescore refused: unreadable pin {pin_path}: {exc}", file=sys.stderr)
        return 1
    baseline, problems = build_baseline_from_pin(pin)
    if baseline is None:
        print("rescore refused: " + "; ".join(problems), file=sys.stderr)
        return 1
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    print(f"rescored {len(baseline['per_case'])} cases -> {results_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Capture one live output per selected case; pin outputs + score file."""
    parser = argparse.ArgumentParser(description="Pin live model outputs for evals.")
    parser.add_argument("--force", action="store_true", help="overwrite pinned outputs")
    parser.add_argument("--output", default=str(PINNED_PATH), help="pinned output path")
    parser.add_argument("--results", default=str(RESULTS_PATH), help="baseline path")
    parser.add_argument("--model", default=None, help="override payload model (SSM default)")
    parser.add_argument("--temperature", type=float, default=TEMPERATURE, help="payload temp")
    parser.add_argument("--thinking", choices=("disabled", "enabled"), default="disabled")
    parser.add_argument(
        "--cases",
        default=None,
        help="case selection: all | seeded | holdout | corpus | <case-id> "
        "(default: all; corpus behaves as all)",
    )
    parser.add_argument(
        "--timeout-s",
        type=int,
        default=None,
        help="HTTPS socket timeout (default: production _read_timeout_s() resolution)",
    )
    parser.add_argument(
        "--eval-arm",
        action="store_true",
        help="on floor failure still write the pin with meta.floors_passed=false (exits non-zero)",
    )
    parser.add_argument(
        "--tag", default=None, help="write results/NAME.json + NAME-pin.json, skip pinned file"
    )
    parser.add_argument(
        "--rescore",
        action="store_true",
        help="rebuild --results from the existing --output pin (no network)",
    )
    args = parser.parse_args(argv)
    if args.rescore:
        return _rescore_main(parser, args)
    if args.temperature != llm.TEMPERATURE:
        parser.error(
            f"--temperature {args.temperature} unsupported: production "
            f"common.llm.review_diff pins temperature {llm.TEMPERATURE}"
        )
    variant = args.tag is not None
    output_path = Path(args.output)
    results_path = EVAL_DIR / "results" / f"{args.tag}.json" if variant else Path(args.results)
    variant_pin_path = results_path.with_name(f"{args.tag}-pin.json") if variant else None
    if variant:
        if (results_path.exists() or variant_pin_path.exists()) and not args.force:
            print(
                f"refusing to overwrite {results_path} / {variant_pin_path} (use --force)",
                file=sys.stderr,
            )
            return 1
    elif (output_path.exists() or results_path.exists()) and not args.force:
        print(
            f"refusing to overwrite {output_path} / {results_path} (use --force)", file=sys.stderr
        )
        return 1
    # Default (omitted --cases) is the live corpus; explicit selectors go
    # through `_select_cases` (which also accepts `all`). The conditional
    # keeps the default corpus selection visible to test_corpus_registry's
    # AST guard while `selector` is the normalized label used below.
    selector = args.cases if args.cases else "all"
    wanted = _select_cases(args.cases) if args.cases else list(fixtures.CORPUS)
    timeout_s = args.timeout_s if args.timeout_s is not None else llm._read_timeout_s()
    endpoint, api_key, ssm_model = _read_ssm()
    model = args.model or ssm_model
    system_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    host = (urlsplit(endpoint).hostname or "").lower()
    # Informational only: the production gate (review_diff with
    # allowed_hosts=None) owns the real decision; GLM_ALLOWED_HOSTS is the
    # production default, never derived from the SSM endpoint.
    thinking_effective = (
        args.thinking
        if (model.startswith("glm") and host in llm.GLM_ALLOWED_HOSTS)
        else "provider-default"
    )
    cases: dict[str, dict[str, str]] = {}
    manifests: dict[str, dict] = {}
    latencies: dict[str, int] = {}
    payload_shas: dict[str, str] = {}
    run_start = time.perf_counter()
    for name in wanted:
        diff_text, manifest, meta = _resolve_case(name)()
        manifests[name] = manifest
        # Post the production payload shape (same builder the worker uses),
        # not bare diff text — the pin must score what production sends.
        payload_text = render_review_payload(
            title=meta["title"],
            body=meta["body"],
            diff_text=diff_text,
            prior_comment=meta["prior_comment"],
        )
        payload_shas[name] = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
        print(f"capturing {name} ({len(payload_text)} input bytes) ...", flush=True)
        start = time.perf_counter()
        try:
            result = llm.review_diff(
                api_key=api_key,
                model=model,
                endpoint=endpoint,
                system_prompt=system_prompt,
                diff_text=payload_text,
                thinking_enabled=args.thinking == "enabled",
                read_timeout_s=timeout_s,
                allowed_hosts=None,
            )
            cases[name] = {"output": result.content}
        except Exception as exc:  # noqa: BLE001 (out-of-band tool: record, don't raise)
            # Record-and-continue: a failed case is recorded and the batch
            # never aborts mid-loop — one transient timeout must not void
            # the whole run. Typed `LlmError` classes (including `length`
            # from `finish_reason == "length"`) land here and never read as
            # success. Legacy records use the multi harness's
            # FanoutDegraded convention (empty output + error): the empty
            # output scores 0, so a defect case counts its miss in the
            # floors below. Variant keeps its error-only record (its
            # aggregate counts errors separately).
            if variant:
                cases[name] = {"error": f"{type(exc).__name__}: {exc}"}
            else:
                cases[name] = {"output": "", "error": f"{type(exc).__name__}: {exc}"}
            print(f"capture FAILED for {name}: {exc} — recorded, continuing", file=sys.stderr)
        finally:
            latencies[name] = int((time.perf_counter() - start) * 1000)
    n_err = sum(1 for name in wanted if "error" in cases.get(name, {}))
    if not variant and n_err == len(wanted):
        # Vacuous-pin guard: record-and-continue keeps per-case diagnostics,
        # but a run where every case failed must write nothing — an all-empty
        # aggregate must never pass floors by vacuity.
        print(
            "capture FAILED for every case — refusing to write a vacuous pin"
            " (per-case diagnostics above); nothing written",
            file=sys.stderr,
        )
        return 1
    if not variant and n_err:
        # A mostly-failed re-baseline must not slide in quietly;
        # floors still arbitrate, and the exit code stays non-zero.
        print(
            f"WARNING: {n_err}/{len(wanted)} cases errored in this"
            " re-baseline — floors must refuse the pin if the misses matter",
            file=sys.stderr,
        )
    wall_s = time.perf_counter() - run_start
    # Shared with non-variant baseline captures: selectors in
    # `_DEFAULT_SCORING_SELECTORS` (omitted, `all`, `seeded`, `corpus`) score
    # the frozen SEED_SCORING_IDS (historical aggregate semantics), so
    # spelling-equivalent corpus selection cannot change scoring; explicit
    # non-default selectors (e.g. holdout) score their captured scorable
    # cases. Variant error entries omit `output` (counted separately in
    # `errors`), so they are excluded here by the same filter that skips
    # non-errored empty-output cases where applicable.
    scored = [
        name for name in _scorable_case_ids(wanted, selector) if "output" in cases.get(name, {})
    ]
    scored_metrics = [
        scoring.score_output(name, cases[name]["output"], manifests[name]) for name in scored
    ]
    # Baseline stays exactly offline-reproducible (drift-guard contract):
    # pure score_output().to_dict() / aggregate() — no run-local latency or
    # error bookkeeping (a legacy re-pin otherwise drifts). Run diagnostics
    # enrich only the variant results file.
    per_case = {m.case_id: m.to_dict() for m in scored_metrics}
    run_per_case = {
        cid: dict(fields, latency_ms=latencies[cid]) for cid, fields in per_case.items()
    }
    for name, entry in cases.items():
        if "error" in entry:
            run_per_case[name] = {"error": entry["error"], "latency_ms": latencies[name]}
    aggregate = scoring.aggregate(scored_metrics)
    run_aggregate = {
        **aggregate,
        "scored": len(scored_metrics),
        "errors": sum(1 for entry in cases.values() if "error" in entry),
    }
    lat_values = [latencies[name] for name in wanted]
    quality_violations = floor_violations(aggregate)
    if selector not in _DEFAULT_SCORING_SELECTORS and not scored:
        quality_violations.append("no scorable captured cases")
    errored_names = sorted(name for name in wanted if "error" in cases.get(name, {}))
    completeness_violations = [f"errored cases: {errored_names}"] if errored_names else []
    violations = quality_violations + completeness_violations
    meta = {
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
        "model": model,
        "corpus_fingerprint": _corpus_fingerprint(wanted),
        "temperature": llm.TEMPERATURE,
        "max_tokens": llm.MAX_TOKENS,
        "read_timeout_s": timeout_s,
        "payload": {
            "temperature": llm.TEMPERATURE,
            "thinking": thinking_effective,
            "cases": selector,
            "timeout_s": timeout_s,
        },
        "request_shape_fingerprint": request_shape_fingerprint(
            model=model, thinking=args.thinking, timeout_s=timeout_s
        ),
        "floors_passed": not violations,
        "latency_mean_ms": round(sum(lat_values) / len(lat_values), 1),
        "latency_max_ms": max(lat_values),
        "wall_s": round(wall_s, 1),
        "captured_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    if variant:
        results = {"meta": meta, "per_case": run_per_case, "aggregate": run_aggregate}
        results_path.parent.mkdir(parents=True, exist_ok=True)
        results_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        variant_cases: dict[str, dict] = {}
        for name in wanted:
            entry = cases[name]
            record: dict = {"payload_sha256": payload_shas[name]}
            record["output"] = entry.get("output", "")
            if "error" in entry:
                record["error"] = entry["error"]
            variant_cases[name] = record
        variant_pin = {"meta": meta, "cases": variant_cases}
        variant_pin_path.write_text(json.dumps(variant_pin, indent=2) + "\n", encoding="utf-8")
        done = len(scored)
        print(
            f"pinned {done}/{len(wanted)} cases, {n_err} errored"
            f" -> {results_path} + {variant_pin_path}"
        )
        if violations:
            print(
                "WARNING: variant floors failed ("
                + "; ".join(violations)
                + "); wrote evidence with floors_passed=false",
                file=sys.stderr,
            )
        # Variant arms mirror --eval-arm exit semantics: evidence is always
        # written, but any quality/completeness violation exits non-zero.
        return 1 if violations else 0
    if completeness_violations:
        # Incomplete capture (with or without additional quality failure):
        # keep record-and-continue diagnostics pin (no baseline promotion),
        # mark floors_passed false, and exit non-zero even without --eval-arm.
        pinned = {"meta": meta, "cases": cases}
        output_path.write_text(json.dumps(pinned, indent=2) + "\n", encoding="utf-8")
        print(
            "WARNING: capture incomplete ("
            + "; ".join(violations)
            + "); wrote pin with floors_passed=false -> "
            + f"{output_path} (baseline not written)",
            file=sys.stderr,
        )
        total = len(cases)
        print(
            f"pinned {total}/{total} cases, {len(errored_names)} errored"
            f" (floors_passed=false; baseline not written) -> {output_path}"
        )
        return 1
    if quality_violations:
        if not args.eval_arm:
            print(
                "pin refused: quality floors failed ("
                + "; ".join(violations)
                + f"); floors: {QUALITY_FLOORS} — fix the prompt, or lower floors deliberately",
                file=sys.stderr,
            )
            return 1
        pinned = {"meta": meta, "cases": cases}
        output_path.write_text(json.dumps(pinned, indent=2) + "\n", encoding="utf-8")
        print(
            "WARNING: quality floors failed ("
            + "; ".join(violations)
            + "); wrote pin with floors_passed=false -> "
            + f"{output_path} (baseline not written)",
            file=sys.stderr,
        )
        return 1
    pinned = {"meta": meta, "cases": cases}
    baseline = {"meta": meta, "per_case": per_case, "aggregate": aggregate}
    output_path.write_text(json.dumps(pinned, indent=2) + "\n", encoding="utf-8")
    results_path.parent.mkdir(parents=True, exist_ok=True)
    results_path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    total = len(cases)
    print(f"pinned {total}/{total} cases, {n_err} errored -> {output_path} + {results_path}")
    return 1 if n_err else 0


if __name__ == "__main__":
    raise SystemExit(main())
