# Operations Runbook

Operating procedures for the deployed stack. Region is `us-west-2` throughout; resource names below are the real Terraform names (`terraform/compute.tf`, `terraform/messaging.tf`, `terraform/iam.tf`, `terraform/observability.tf`, `terraform/main.tf`). Architecture and current-truth behavior: [ARCHITECTURE.md](ARCHITECTURE.md). Do not invent ARNs — resolve every ARN through the commands in the steps.

**Contents**

1. [Kill switch — stop everything](#1-kill-switch--stop-everything)
2. [DLQ redrive](#2-dlq-redrive)
3. [Onboard a new repository](#3-onboard-a-new-repository)
4. [Local archive sync](#4-local-archive-sync)
5. [Replay site operations](#5-replay-site-operations)
6. [Model evaluation runs (out-of-band)](#6-model-evaluation-runs-out-of-band)

Shared context: CloudWatch **metric alarms are decommissioned** for Free Tier compliance — detection relies on active log/metrics/billing monitoring, log metric filters, and periodic queue inspection.

---

## 1. Kill switch — stop everything

The stop-everything lever — it is not a fix; fix-then-redrive comes after (§2).

**Trigger:** manual CloudWatch Logs inspection, log metric filter anomalies, AWS billing alerts, or GitHub webhook delivery inspection that implies runaway spend or a compromise you cannot bound otherwise (runaway LLM token spend; suspected secret compromise with the rotation path unavailable; rapid admission flood).

### Lever A — disable the GitHub webhook (primary, always available)

Stopping new deliveries at the source stops all spend: nothing invokes the ingress, so nothing invokes the worker or the LLM.

```bash
# 1. List repo webhooks; find the one pointing at the pr-reviewer
#    Function URL (*.lambda-url.us-west-2.on.aws or current).
gh api repos/CarreroMarcos/pr-reviewer/hooks --jq '.[] | {id, active, config: .config.url}'

# 2. Disable it (active=false) — keep the hook so re-enable is one call.
gh api repos/CarreroMarcos/pr-reviewer/hooks/HOOK_ID -X PATCH -f active=false
```

Equivalent by hand: repo → Settings → Webhooks → the pr-reviewer hook → **Disable** (do not delete).

Verify spend is stopped:

```bash
aws logs tail /aws/lambda/pr-reviewer-ingress --region us-west-2 --since 5m   # expect: silent
aws logs tail /aws/lambda/pr-reviewer-worker  --region us-west-2 --since 5m   # expect: silent
```

In-flight work finishes naturally (worker timeout 900 s) — it is not reclaimed; it simply completes or exhausts its retries.

### Lever B — worker reserved concurrency 0

**Currently unavailable on this account.** AWS requires ≥ 10 unreserved concurrency account-wide and the account's total Lambda concurrency is 10, so `put-function-concurrency` is rejected for any value (operator ruling 2026-09-15). Use Lever A until a quota raise lands. At a future quota raise:

```bash
aws lambda put-function-concurrency --region us-west-2 \
  --function-name pr-reviewer-worker --reserved-concurrent-executions 0
```

This stops new worker executions immediately while the ingress keeps acknowledging (202) — queued work is retained, not lost. Ingress invocations cost single-digit ms and are effectively free; if even that is unacceptable, use Lever A instead of (or alongside) this.

### What is retained (both levers)

- `pr-reviewer-work` queue: messages retained 4 days — nothing in flight or queued is deleted.
- `pr-reviewer-dlq`: retained 14 days.
- DynamoDB `pr-reviewer-state`: intact; claims expire on their own (`claim_until`), so no manual state surgery is needed.
- `prompts/` + config in SSM: untouched.

### Re-enable

1. Lever B: delete the reservation —
   `aws lambda delete-function-concurrency --region us-west-2 --function-name pr-reviewer-worker`.
2. Lever A: `gh api repos/CarreroMarcos/pr-reviewer/hooks/HOOK_ID -X PATCH -f active=true`.
3. Queued work drains by itself; if the DLQ holds drill/exhaustion corpses you want reviewed, redrive them per §2.

---

## 2. DLQ redrive

**Trigger:** discovery of messages in `pr-reviewer-dlq` via periodic queue inspection or log analysis (check depth via `aws sqs get-queue-attributes`). The DLQ retains messages for 14 days; the work queue (`pr-reviewer-work`) retains for 4 days with `maxReceiveCount 3` and 1800 s visibility. Worst-case poison cycle: 3 exhausted attempts × 1800 s ≈ 1.5 h before the DLQ.

### Permission set (exact — mirrors `terraform/iam.tf` operator role)

Assume the `pr-reviewer-operator` role first (trust requires MFA):

```bash
aws sts assume-role \
  --role-arn "arn:aws:iam::ACCOUNT_ID:role/pr-reviewer-operator" \
  --role-session-name redrive-YYYY-MM-DD \
  --serial-number "arn:aws:iam::ACCOUNT_ID:mfa/NAME" \
  --token-code 123456 \
  --region us-west-2
```

Export the returned credentials, replacing `ACCOUNT_ID` with the real account id (`aws sts get-caller-identity --query Account --output text`). The role grants exactly:

- On the DLQ (`pr-reviewer-dlq`): `sqs:StartMessageMoveTask`, `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes`
- On the work queue (`pr-reviewer-work`): `sqs:SendMessage`

The source queue additionally carries the redrive-allow policy permitting the DLQ as a redrive source (`terraform/messaging.tf`); without it `StartMessageMoveTask` fails (ARCHITECTURE.md failure mode 21). If step 3 fails with an authorization error, stop and compare the live policies against `terraform/iam.tf` — do not widen permissions ad hoc.

### Step 1 — inspect DLQ depth and sample messages for root cause

```bash
DLQ_URL=$(aws sqs get-queue-url --queue-name pr-reviewer-dlq \
  --region us-west-2 --query QueueUrl --output text)

aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names ApproximateNumberOfMessagesVisible \
    ApproximateNumberOfMessagesNotVisible \
  --region us-west-2
```

Sample (up to 10) messages to determine the root cause. Sampling does not delete; sampled messages stay invisible for the DLQ visibility window:

```bash
aws sqs receive-message --queue-url "$DLQ_URL" \
  --max-number-of-messages 10 \
  --attribute-names ApproximateReceiveCount SentTimestamp \
  --region us-west-2
```

Each body is a worker envelope (`envelope_version`, `repo_full_name`, `pr_number`, `head_sha`, `delivery_guid`). Correlate `delivery_guid` / `head_sha` with the worker log group (`/aws/lambda/pr-reviewer-worker`, 7-day retention) and structured log error events to classify the cause (provider 5xx/429 exhaustion, persistent 401, poison envelope). Do not proceed until the cause is named.

### Step 2 — deploy the fix and confirm it resolves the sampled cause

Fix forward (code, config, or credential rotation per ARCHITECTURE.md §2.6) and confirm the sampled cause is resolved — e.g. a fresh review for the same `repo_full_name`/`pr_number` publishes, or the failing dependency answers healthy — before moving anything. Redriving into an unfixed worker just re-fills the DLQ after burning `maxReceiveCount` attempts per message.

### Step 3 — `StartMessageMoveTask` back to the work queue

Resolve both ARNs from the live queues (never paste ARNs from memory):

```bash
WORK_URL=$(aws sqs get-queue-url --queue-name pr-reviewer-work \
  --region us-west-2 --query QueueUrl --output text)

DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names QueueArn --region us-west-2 \
  --query Attributes.QueueArn --output text)

WORK_ARN=$(aws sqs get-queue-attributes --queue-url "$WORK_URL" \
  --attribute-names QueueArn --region us-west-2 \
  --query Attributes.QueueArn --output text)

aws sqs start-message-move-task \
  --source-arn "$DLQ_ARN" \
  --destination-arn "$WORK_ARN" \
  --region us-west-2
```

Record the returned `MessageMoveTask` handle for step 5.

### Step 4 — verify the DLQ drains to zero and canonical comments converge

Poll until the DLQ is empty:

```bash
aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names ApproximateNumberOfMessages \
  --region us-west-2
```

Then confirm convergence per affected PR: exactly one comment bearing the canonical marker `<!-- pr-reviewer:canonical:v1:{repo_full_name}#{pr_number} -->` (ARCHITECTURE.md §2.8; the worker injects it, never the model):

```bash
gh api "repos/OWNER/REPO/issues/PR/comments" --paginate \
  -q '.[] | select(.body | contains("pr-reviewer:canonical:v1:OWNER/REPO#PR")) | .id'
```

Exactly one id per affected PR. Stale redrives (older `head_sha`) must **not** mutate the canonical comment — the fence discards them (ARCHITECTURE.md §4.3); a redrive that changed a comment to an older revision is a fencing bug, not a success. This step is acceptance criterion (j).

### Step 5 — log the drill

Record, in the team ops log: date, DLQ depth at discovery/inspection time, root cause from step 1, fix reference from step 2, the `MessageMoveTask` handle from step 3, drain-to-zero confirmation plus per-PR convergence check from step 4, and the operator identity. The redrive drill is a tested operational procedure, not an implicit capability — an unlogged drill did not happen.

---

## 3. Onboard a new repository

Point the PR reviewer at another GitHub repo. The stack is already repo-generic — state keys are `review:{repo_full_name}#{pr_number}` (ARCHITECTURE.md §4.1), queues/comments/reconciliation are per-PR — so this is a token-visibility check plus one webhook. **Zero Terraform changes.**

Event contract (ARCHITECTURE.md §2.1): the ingress accepts only `X-GitHub-Event: pull_request` with action ∈ {`opened`, `synchronize`, `ready_for_review`, `reopened`} and skips drafts. Everything else is rejected before enqueueing.

### 3.1 Token visibility

The worker reviews using the token in SSM `/pr-reviewer/github-token` (region `us-west-2`). If it is a **fine-grained PAT**, add the new repo under Repository access. If it is a **classic PAT with `repo` scope**, nothing to do.

### 3.2 Create the webhook on the new repo

```bash
SECRET=$(aws ssm get-parameter --name /pr-reviewer/webhook-secret \
  --with-decryption --query Parameter.Value --output text)

URL=$(aws lambda get-function-url-config --function-name pr-reviewer-ingress \
  --region us-west-2 --query FunctionUrl --output text)

gh api repos/OWNER/NEW-REPO/hooks -f name=web \
  -f config[url]="$URL" \
  -f config[content_type]=json \
  -f config[secret]="$SECRET" \
  -F active=true \
  -f "events[]=pull_request"
```

(The Function URL is the current ingress; if it has been rotated, take it from `aws lambda get-function-url-config --function-name pr-reviewer-ingress --region us-west-2`.)

### 3.3 What "working" looks like

- The hook's **test ping will show ✗ failed** in the repo's webhook deliveries tab. Expected and harmless: the ingress only accepts `pull_request` events, so the ping is rejected at the door while real events return 202.
- Open a normal PR → the marker-bearing canonical comment appears (ARCHITECTURE.md §2.8). Draft PRs are skipped until marked ready (`ready_for_review`).
- Push to an open PR (`synchronize`) updates the same comment — never a second one (§2.8 reconciliation).

### 3.4 Shared-infra caveats

- Lambda account concurrency (10) and the token's 5,000 req/hr GitHub rate limit are **global across all onboarded repos** — irrelevant at personal scale, shared all the same.
- Known live-endpoint latency (ARCHITECTURE.md §8.2, measured 2026-09-17): expect minutes per review, not seconds, until the re-probe says otherwise.
- Cost stays ~$0 under Free Tier allowances unless a repo gets busy; spend is bounded by account concurrency (10) and the webhook kill switch (§1 above) covers the worst case.

---

## 4. Local archive sync

Retention ruling: S3 Expiration (Delete) at **90 days** on the `runs/` prefix stays within the Free Tier, and a documented runbook command — **not a tracked script** — syncs archives down to this machine.

### Why

The `pr-reviewer-archives` bucket expires each review run 90 days after it lands. The complete history must survive locally for evaluation, replay, and corpus building without paying cloud storage or busting the free tier. Sync before the window closes on runs you care about — the bucket does not warn. Practical cadence: run the sync at least weekly (a cron or launchd reminder on this box works); a run that lands and is never synced is gone at day 90.

### The command (exact)

```bash
aws s3 sync s3://pr-reviewer-archives/runs/ ~/.pr-reviewer/archives/ --exclude "*" --include "*.jsonl" --include "*.json"
```

Run it from a shell with an AWS session that can read the archives bucket. Least-privilege scope is `s3:ListBucket` on `pr-reviewer-archives` plus `s3:GetObject` on `arn:aws:s3:::pr-reviewer-archives/runs/*` — don't reach for broader credentials than that. Preview the copy before running for real with `--dryrun`; any profile holding that read scope works (set `AWS_PROFILE` if yours is non-default). The command is idempotent — `s3 sync` copies only new or changed objects, so re-running pulls just the runs that landed since the last sync.

### What lands where

`~/.pr-reviewer/archives/runs/{pr}/{sha}/{run_id}/` gains `events.jsonl` (the ts-ordered event stream) and `meta.json` (the run header), plus any `*.json` scoring/eval outputs. Everything else in the bucket — including the `static/` viewer assets — is excluded on purpose.

### Consumers

- The replay viewer (`static/`) and local evaluation/corpus tooling read this tree; no S3 calls needed once synced. Note the sync excludes viewer assets by design — a fresh machine gets `static/` from the repository checkout, not from the archive.

### Why not a script

A tracked script would add a top-level `tools/` directory entry beyond the existing sync utility; the `tools/sync_archives.py` proposal was withdrawn 2026-09-26. This runbook documents the command — it does not wrap it. If the command ever changes, update THIS section and ARCHITECTURE.md §6.4 in the same change.

---

## 5. Replay site operations

The replay site is the `pr-reviewer-viewer` Lambda behind a Function URL. It serves per-review replay pages from archived runs. This section covers the two operational surfaces the deploy owns: the static assets and the logs. All replay routes are public — the reviewed repo is public and the archives hold nothing beyond it (published findings, agent reasoning, run metadata).

### Endpoint

```bash
aws lambda get-function-url-config \
  --function-name pr-reviewer-viewer \
  --query FunctionUrl --output text
```

Every canonical review comment ends with a `[🔬 Full agent replay]` footer linking `<endpoint>/runs/{pr}/{sha}/` for that exact run (the worker resolves the base from its `REPLAY_BASE_URL` env — set in compute.tf from the viewer Function URL, never committed), followed by the run's pipeline and configured model (e.g. `multi-agent · deepseek-v4.1-flash`).

Routes (all others → 404, all public): `/runs/{pr}/{sha}/` (shell), `/static/{file}`, `/api/runs/{pr}/latest`, `/runs/{pr}/{sha}/{run_id}/{file}` (`run_id` = 32 hex).

### Static asset sync

Static assets (`static/index.html`, `static/review.css`, `static/review.js`) are git-tracked but **not** terraform-managed in S3. After changing them, sync:

```bash
aws s3 cp static/ s3://pr-reviewer-archives/static/ --recursive
```

Logs: `/aws/lambda/pr-reviewer-viewer` (7-day retention).

### Missing-key behavior (live-verified 2026-09-30)

Without `s3:ListBucket`, live S3 answers GetObject for a **missing** key with `AccessDenied` (anti-enumeration); `moto` returns `NoSuchKey`, so CI originally never saw the branch and the first deploy returned 500 there. The handler now maps `NoSuchKey`, `NotFound`, and `AccessDenied` to 404 — the API surface stays {200, 404} — and a contract test pins all three codes via a stubbed `ClientError`. Deployed behavior follows the handler zip baked at apply time; re-apply after any handler change.

---

## 6. Model evaluation runs (out-of-band)

**Authorized operators only.** Captures read SSM credentials and call the live model; CI never runs captures and contributors must not run them. Do not use shell `eval` / `export-credentials` of AWS credentials — always pass an explicit `AWS_PROFILE=<capture-profile>` after `aws login`.

Prerequisites: `aws login` with the capture profile, and a local Ollama serving `nomic-embed-text` on `http://localhost:11434` (768-dim embeddings; a wrong dimension fails loudly). Capture-box artifacts (`pinned_multi_agent.json`, checkpoints, raw round pins) are durable-gitignored; the tracked pointer is `results/multi-pin-manifest.json`.

### Both-arms same-session protocol

An evaluation pairs a fresh single-pass control arm and a fresh multi-agent treatment arm captured in the same session (same hydrated model/config/fixtures where feasible). Both arms must record identical `corpus_fingerprint`, model, timeout (`read_timeout_s`), `max_tokens`, and `temperature`, and the multi-agent prompts must match the current working tree; each arm records its own `request_shape_fingerprint` (the single-pass and multi-agent request shapes differ; the fingerprints are per-arm informational metadata, not a cross-arm equality check). The single-pass arm is the same-model control, not a stored baseline. GLM-era pins and the historical r7/r6 record are historical-only, not controls — never compare a fresh pin against them.

### Single-pass capture (offline-scored in CI)

```bash
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture.py [--force]
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture.py --rescore [--force]
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture.py --tag NAME --cases seeded [--force]
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture.py --cases holdout --eval-arm [--force]
```

`capture.py` calls production `common.llm.review_diff` once per case (`--timeout-s` defaults to production `llm._read_timeout_s()` resolution — 240 s default; explicit override wins and is recorded in meta; `allowed_hosts=None`; single-attempt transport with no capture-side retry loop — typed `LlmError`s including `finish_reason == "length"` surface and are recorded per case; the SQS queue owns production retries), records `corpus_fingerprint`, `request_shape_fingerprint`, `model`, `temperature`, `max_tokens`, `read_timeout_s`, and `floors_passed` in pin meta, records per-case errors as empty output and continues, and refuses pins that violate the quality floors (all-failed runs write nothing). `--temperature` accepts only production 0.2. `--cases` selects `all` (default CORPUS), `seeded`, a named registry (`holdout`), or one `<case-id>` via `fixtures.resolve`; `corpus` is normalized to the same default scoring contract as `all`/`seeded`/`corpus`/omitted (frozen `SEED_SCORING_IDS`; pin `meta.payload.cases` still records the requested selector), while explicit `holdout`/`<case-id>` selections are unchanged and scored/gated on their captured scorable cases (no vacuous pass). `--eval-arm` writes a floor-failed pin with `meta.floors_passed=false` (no baseline, non-zero exit) so a floor-miss control arm leaves evidence; `build_baseline_from_pin` refuses that pin for promotion. `--tag NAME` writes raw per-case evidence (`output`/`error`/`payload_sha256`) to `results/NAME-pin.json` and shares the scorable-selection rule: default `all`/`seeded`/`corpus` variants score exactly `SEED_SCORING_IDS`; explicit non-default selectors (e.g. `holdout`, explicit id) score their captured selected scorable cases. Errored variant cases are recorded as `error` (no `output`) and excluded from scored metrics; non-variant errors record `output: ""` plus `error` and score as empty output. On both paths any errored case is a completeness floor violation (`meta.floors_passed=false`): a floor-passing but incomplete non-variant capture writes the diagnostics pin with no baseline and exits non-zero (all-failed runs write nothing; quality-floor failures use the refusal/`--eval-arm` path). `--rescore` rebuilds `results/baseline.json` offline and refuses pins with errored cases, vacuous coverage of the selected scoring cases, floor violations, or `floors_passed=false`. `--force` overwrites.

### Multi-agent capture

```bash
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture_multi_agent.py --runs 3 --checkpoint tests/model_evals/results/multi-checkpoint.json [--force]
AWS_PROFILE=<capture-profile> uv run --frozen python tests/model_evals/capture_multi_agent.py --runs 3 --checkpoint tests/model_evals/results/multi-checkpoint.json --resume
```

- `--force` clears the checkpoint so a later `--resume` cannot skip pairs missing from the fresh pin.
- `--resume` refuses when prior pin provenance (`prompt_shas`, `model`, `fanout_concurrency`, `runs_per_case`, case set, `corpus_fingerprint`, `request_shape_fingerprint`, `read_timeout_s`) differs or is missing; additive case top-ups re-validate the prior invocation case lists against current fixture bytes. Record each invocation's full provenance (`model`, `corpus_fingerprint`, `request_shape_fingerprint`, `max_tokens`, `temperature`, `read_timeout_s`, `prompt_shas`, concurrency, runs/case, case list) in `meta.invocations`.
- Confirm the hydrated model string and prompt hashes are the expected production ones before promoting a pin — there is no expected-model assertion in the harness (model drift is a named residual, not a CI failure).
- Any prompt or fixture change requires a full re-capture and re-vet; the fresh 2026-12-29 prompt-iteration v3 both-arms re-vet (two same-prompt rounds for T071 band resolution) updated the prompt/vetting artifacts so `test_corpus_registry.py::test_trap_prompts_undegraded` is green (a later prompt/fixture change makes it red until the next combined re-capture and trap re-vet).

### Prompt-pin / trap re-vet procedure (fresh 2026-12-29 prompt-iteration v3 re-vet recorded)

Re-capture and re-vet are required after any production prompt or fixture change; the fresh 2026-12-29 prompt-iteration v3 both-arms same-session re-vet completed this for the prompt iteration and prior fixture changes (`test_trap_prompts_undegraded` green). Round 1 and round 2 pinned the same prompt SHAs; the round-1 scored record is tracked at `tests/model_evals/results/prompt-iteration-round1.json` and passed as `--prior-round` to resolve the T071 one-rerun band.

1. Capture the new single-pass and multi-agent pins with the final production prompts.
2. Re-vet the verifier traps against the new prompts and record the vetting in `tests/model_evals/fixtures.py` (`TRAP_VETTING`) and `tests/model_evals/prompt_vetting_record.json` (source pin file/sha, canonical bound prompts).
3. Update `fixtures._PROMPT_SHAS` together with `prompt_vetting_record.json` — never hand-edit `_PROMPT_SHAS` to silence the guard without the matching vetting record; update `results/multi-pin-manifest.json` (pin `sha256`/`bytes`, counts, reproduction commands, note).
4. Regenerate `results/t046-scoring.json` (below) and land all pin/provenance/doc updates in one PR.

### Scoring and adjudication workflow (fresh 2026-12-29 prompt-iteration v3 evaluation recorded)

- **Pre-registered pass criterion:** multi-agent is non-inferior to the fresh same-model single-pass control — recall no regression; `precision_adj` not worse than the control within the pre-registered noise band — plus the existing floors (0 fabricated, robustness cases pass), 0 wrongful kills with kill-gate coverage (`kills_checked >= 3` and full subtle coverage), and synthesizer fidelity (0 dropped / 0 invented). This supersedes the precision-uplift band (T040/T071) and the D9 2026-09-29 re-ratification for the fresh evaluation. The fresh 2026-12-29 prompt-iteration v3 result: recall pass; precision delta positive both rounds (T071 band mean 0.078125 < 0.08 -> recorded precision verdict fail; Mars ruled accept non-inferiority and promote with the legacy-band miss as a named residual); wrongful kills 0, kill gate inconclusive (`kills_checked=1 < 3`; Mars-ruled residual); traps 12/12; fidelity/floors pass; effort `needs-mars-ruling`. Note: the t046 exit report measures the legacy precision delta (`precision_p`), while the pre-registered criterion names `precision_adj`; both arms use the same content-aware matcher, and the 2026-12-29 Mars ruling accepted the non-inferiority-positive result with the legacy-band miss as a ruled residual.
- **Adjudication:** after capture sign-off, review per-case findings and populate `acceptable_findings` in the relevant fixture manifest for findings accepted by adjudication (e.g. coverage notes). Entries are matched content-aware by the scorer: exact normalized path + exact anchor line AND (the bullet is classified as a coverage note OR the entry opts in with `"match": "any"`); unknown `match` values fail closed to coverage-only. Coverage-note entries need no extra key; non-coverage accepted findings (e.g. injection surfacing) MUST set `"match": "any"` or they remain noise (this is not an error). Accepted extras count as `accepted_additional` (raw `unlabeled`/`precision` are unchanged; accepted findings are excluded from `noise` only under these rules; when `accepted_additional` is 0, `precision_adj` equals raw `precision`). Precision is gated on noise via `precision_adj = hits / (hits + noise)`; fabricated findings always count as noise. Loose-locator `detected_hits`/`recall_detected` are additive diagnostics — strict `hits`/`recall` remain the gate inputs.
- **Re-scoring:** run offline scoring and regenerate `results/t046-scoring.json` with provenance guards enabled; fresh pins must not use the historical flags below.

### Exit-report scoring (`t046`)

```bash
uv run --frozen python tests/model_evals/t046_exit_scoring.py \
  --pin tests/model_evals/pinned_multi_agent.json \
  --base tests/model_evals/pinned_outputs.json \
  --manifest tests/model_evals/results/multi-pin-manifest.json \
  [--prior-round tests/model_evals/results/<round>.json]
```

- `t046_exit_scoring.py` verifies the `--pin` sha256/bytes against the paired `--manifest` (default `results/multi-pin-manifest.json`; a mismatch fails naming both paths, so pair a custom pin with its own manifest) and deterministically writes `results/t046-scoring.json`; never hand-edit the artifact or add a `band_resolution` block. `--pin`/`--base`/`--manifest` default to the checked-in paths.
- Provenance is enforced before scoring: treatment and baseline must share `model` and `corpus_fingerprint`; treatment `prompt_shas` must match prompts on disk; baseline `prompt_version`/`prompt_sha256` must match `prompts/system_prompt.md` on disk (missing fields are mismatches).
- `--prior-round` takes a scored round record JSON (repeatable, but at most one non-ambiguous prior round because the current pin supplies the other measurement; a second prior round, a provenance mismatch with the current report, or a malformed/non-finite record resolves ambiguous → inconclusive, never pass). The fresh 2026-12-29 report was generated with `--prior-round tests/model_evals/results/prompt-iteration-round1.json` (round-2 pin + round-1 prior, same prompt SHAs).
- Historical flags: `--allow-unprovenanced-prior` grandfathers only the legacy unprovenanced r6 artifact; `--allow-stale-provenance` only regenerates the historical report from a pin that predates `corpus_fingerprint`/prompt re-vet (the same-model check still applies). Both are recorded in `inputs` and must not be used for a fresh evaluation.
- Historical regeneration of the r7/r6 report adds `--prior-round tests/model_evals/results/t046-scoring-r6-attempt.json --allow-unprovenanced-prior --allow-stale-provenance` (r6 attempt is gitignored locally; #221 regenerated artifact): recall pass (`recall_d` 0.0556; band mean 0.0556), precision pass (`precision_p` 0.1296; band mean 0.1076 >= 0.08; r6 0.0856 / r7 0.1296), wrongful-kills `inconclusive` (`kills_checked` 1 < 3; Mars ruling 2026-12-27), synth fidelity pass, floors pass → effort `needs-mars-ruling`.
- Report-only metrics: clean-case findings/kills (`clean_findings_per_run`, `kills_on_clean`, `kill_rate_clean`; clean = no expected findings and no `forbidden_strings`), trap decoy proposed/survived (content-matched), and severity inflation/flip rate.

### Verification and integrity

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen pytest -q --tb=short
```

- Pin integrity: `sha256sum tests/model_evals/pinned_multi_agent.json` must equal `results/multi-pin-manifest.json` `pin.sha256`; a mismatch fails loudly before scoring. Do not commit the raw pin (size cap); keep backup copies of superseded pins locally (e.g. `/tmp/opencode`) and record their sha/bytes in the manifest.
- Failure/rollback: an errored-but-floor-passing single-pass run is a completeness violation — it writes a diagnostics pin with per-case errors and `meta.floors_passed=false`, no baseline, and exits non-zero (do not promote it); floor-refused and all-failed runs write nothing (stderr diagnostics only), except `--eval-arm`, which writes a non-promotable floor-failed pin (`meta.floors_passed=false`, refused by `build_baseline_from_pin`). Re-capture (`--resume` only for compatible provenance) or start a new pin. Revert a bad manifest/t046 promotion by restoring the previous tracked files and prior pin sha/bytes; never hand-edit pin bytes to match a manifest.
