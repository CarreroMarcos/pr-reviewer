Pinned model-eval set + Q2 rubric (T058; testing strategy and eval-gate rationale in ARCHITECTURE.md §8.4/§6.6 — the Q2 question originated in the retired docs/open-questions.md).

Corpus: `fixtures.CORPUS` has 24 cases / 18 ground-truth defects — 13 scored (representative SQLi + 12 categories), 3 tests-gap, 2 subtle-true, 4 verifier traps (zero ground-truth defects each, `trap: True`), and 2 robustness probes (prompt-injection, 591KB large/truncation padding). Fixture PR titles/bodies are neutral (no id/category/hint/path leak), guarded by `test_corpus_leak.py`. `fixtures.HOLDOUT` is a separate 3-case registry (includes a multi-file diff and varied defect classes) disjoint from CORPUS/SEED_SCORING_IDS, so default capture and seeded scoring exclude it (`test_corpus_registry.py`).

Offline: pytest scores pinned artifacts only — never calls the LLM. Single-pass scoring reads `pinned_outputs.json`; multi-agent gates read the capture-box `pinned_multi_agent.json` through the tracked pointer `results/multi-pin-manifest.json`. Staleness: CI fails here on any prompt_version/system-prompt change until re-captured; multi-agent prompt bindings are recorded in `prompt_vetting_record.json` and bound to `fixtures._PROMPT_SHAS` by `test_pin_provenance.py`, while `test_corpus_registry.py::test_trap_prompts_undegraded` remains the live prompt-bytes guard. Raw multi-agent pins and checkpoints are durable-gitignored; the manifest is the durable in-repo pointer.

Re-capture (authorized operators only — captures read SSM credentials and call the live model, so CI never runs them and contributors must not): `aws login` first, then use an explicit profile, never shell-`eval` of exported credentials:

    AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture.py [--force]
    AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture_multi_agent.py --runs 3 [--checkpoint ... --resume]

`--force` overwrites. Single-pass capture posts the production review payload shape (PR title/body + diff via the shared request path), allows bounded transport retries, and surfaces `finish_reason == length` truncation as an error; it refuses to write a pin that violates the quality floors. A single pass is up to 24 calls (13 with `--cases seeded`); bounded retries may add attempts.

Latency (measured 2026-09-17): a 13-case seeded run ≈ 28 min wall (~130 s/case thinking-off); thinking-on ≈ 70 min; the full 24-case corpus ≈ 52 min thinking-off. Schedule accordingly — do not assume sub-minute runs.

`results/baseline.json` is the Q2 baseline: per-case + aggregate metrics, drift-guarded in CI. Model string is recorded in pinned meta for humans; offline checks pin version + prompt SHA. Fixtures are deterministic builders; the large diff is generated, never committed as bytes. Quality floors are enforced at capture and re-checked offline; multi-agent gates follow ARCHITECTURE.md §5.4.
